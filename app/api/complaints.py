"""Citizen complaint APIs: list, read, confirm resolution and add information (spec 9.2, 12.2).

A citizen only ever sees complaints where citizen_id matches their own id. Anything
else is NOT_FOUND, so complaint numbers cannot be probed.
"""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.idempotency import claim
from app.api.staff_complaints import get_db
from app.auth.crypto import keyed_hash, new_ulid
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.db.models import Complaint, ComplaintEvent, Feedback, Promise
from app.domain.audit import append_event
from app.domain.complaint_views import (
    CLOSED_STATUSES,
    complaint_detail_for_actor,
    list_own_complaints,
    preferred_language,
    resolve_language,
)
from app.domain.escalation import trigger_escalation
from app.domain.evidence import EvidenceError
from app.domain.evidence_service import record_single
from app.domain.masking import mask_text
from app.domain.promises import settle_promise
from app.domain.routing import change_status
from app.domain.state_machine import Actor, Status

router = APIRouter(prefix="/v1", tags=["complaints"])

REOPEN_WINDOW = timedelta(days=14)

Db = Annotated[AsyncSession, Depends(get_db)]
Reader = Annotated[Principal, Depends(require(Permission.READ_OWN_COMPLAINTS))]
Confirmer = Annotated[Principal, Depends(require(Permission.CONFIRM_RESOLUTION))]
Messenger = Annotated[Principal, Depends(require(Permission.READ_OWN_COMPLAINTS))]
AcceptLanguage = Annotated[str | None, Header(alias="Accept-Language")]

Comment = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]


class PromiseView(BaseModel):
    kind: str
    text: str
    due_at: datetime
    status: str


class TimelineItem(BaseModel):
    at: datetime
    label: str


class MyComplaintItem(BaseModel):
    public_id: str
    status: str
    status_label: str
    category_label: str | None
    filed_at: datetime
    last_update_at: datetime


class MyComplaintsOut(BaseModel):
    items: list[MyComplaintItem]
    next_cursor: str | None


class ComplaintDetail(BaseModel):
    public_id: str
    status: str
    status_label: str
    category_label: str | None
    department_name: str | None
    filed_at: datetime
    last_update_at: datetime
    sla_due_at: datetime | None
    assigned: bool
    promises: list[PromiseView]
    timeline: list[TimelineItem]
    sealed: bool
    escalation_level: int
    escalation_due_at: datetime | None
    human_intervention_required: bool


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fixed: StrictBool
    comment: Comment | None = None


class ConfirmOut(BaseModel):
    public_id: str
    new_status: str
    escalated: bool


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: Note = Field(description="Information for the department. No names or addresses.")


class MessageOut(BaseModel):
    public_id: str
    status: str
    event_id: int


@router.get("/me/complaints", response_model=MyComplaintsOut)
async def list_my_complaints(
    principal: Reader,
    db: Db,
    accept_language: AcceptLanguage = None,
    status_filter: Literal["open", "closed", "all"] = "all",
    limit: Annotated[int, Query(ge=1, le=20)] = 10,
    cursor: str | None = None,
) -> MyComplaintsOut:
    """The caller's own complaints, newest first, with a stable cursor."""
    language = resolve_language(accept_language, await preferred_language(db, principal.subject_id))
    views, next_cursor = await list_own_complaints(
        db,
        citizen_id=principal.subject_id,
        language=language,
        status_filter=status_filter,
        limit=limit,
        cursor=cursor,
    )
    items = [
        MyComplaintItem(
            public_id=view.public_id,
            status=view.status,
            status_label=view.status_label,
            category_label=view.category_label,
            filed_at=view.filed_at,
            last_update_at=view.last_update_at,
        )
        for view in views
    ]
    return MyComplaintsOut(items=items, next_cursor=next_cursor)


@router.get("/complaints/{public_id}", response_model=ComplaintDetail)
async def read_complaint(
    public_id: str,
    principal: Reader,
    db: Db,
    accept_language: AcceptLanguage = None,
) -> ComplaintDetail:
    """Status, timeline and promises of one of the caller's complaints."""
    language = resolve_language(accept_language, await preferred_language(db, principal.subject_id))
    view = await complaint_detail_for_actor(
        db,
        public_id=public_id,
        principal=principal,
        language=language,
        allow_staff=False,
    )
    if view is None:
        raise AppError(ErrorCode.NOT_FOUND)
    return ComplaintDetail(
        public_id=view.public_id,
        status=view.status,
        status_label=view.status_label,
        category_label=view.category_label,
        department_name=view.department_name,
        filed_at=view.filed_at,
        last_update_at=view.last_update_at,
        sla_due_at=view.sla_due_at,
        assigned=view.assigned,
        promises=[
            PromiseView(kind=p.kind, text=p.text, due_at=p.due_at, status=p.status)
            for p in view.promises
        ],
        timeline=[TimelineItem(at=at.at, label=at.label) for at in view.timeline],
        sealed=view.sealed,
        escalation_level=view.escalation_level,
        escalation_due_at=view.escalation_due_at,
        human_intervention_required=view.human_intervention_required,
    )


async def _own_complaint(
    db: AsyncSession, public_id: str, citizen_id: str, *, lock: bool = False
) -> Complaint:
    query = select(Complaint).where(
        Complaint.public_id == public_id, Complaint.citizen_id == citizen_id
    )
    if lock:
        query = query.with_for_update()
    complaint = await db.scalar(query.execution_options(populate_existing=True))
    if complaint is None:
        raise AppError(ErrorCode.NOT_FOUND)
    return complaint


@router.post("/complaints/{public_id}/confirm", response_model=ConfirmOut)
async def confirm_resolution(
    public_id: str,
    body: ConfirmIn,
    request: Request,
    principal: Confirmer,
    db: Db,
    auth: Auth,
) -> Response:
    """Tell us whether the problem was fixed. A dispute reopens and escalates."""
    entry = await claim(db, request, auth.settings, principal, "complaints.confirm", body)
    if entry.replay is not None:
        return entry.replay

    complaint = await _own_complaint(db, public_id, principal.subject_id, lock=True)
    now = datetime.now(UTC)
    detail: dict[str, str | int | bool | None] = {"fixed": body.fixed}
    masked_comment = mask_text(body.comment) if body.comment else None
    if masked_comment:
        detail["comment_hmac"] = keyed_hash(
            auth.settings.phone_pepper, "resolution_comment", masked_comment
        )
    trace_id = getattr(request.state, "trace_id", None)

    if body.fixed:
        if complaint.status != Status.RESOLVED_PENDING_CONFIRMATION.value:
            raise AppError(
                ErrorCode.CONFLICT,
                "This complaint is not waiting for your confirmation.",
            )
        await change_status(
            db,
            complaint,
            Status.CLOSED,
            Actor.CITIZEN,
            actor_id=principal.subject_id,
            detail=detail,
        )
        complaint.closed_at = now
        await _settle_resolution(db, complaint)
        await _append(db, complaint, "resolution_confirmed", principal, detail, trace_id)
        new_status, escalated = Status.CLOSED.value, False
    else:
        if complaint.status == Status.RESOLVED_PENDING_CONFIRMATION.value:
            pass
        elif complaint.status == Status.CLOSED.value:
            closed_at = complaint.closed_at or complaint.status_changed_at
            if now - closed_at > REOPEN_WINDOW:
                raise AppError(ErrorCode.CONFLICT, "The reopen window has closed.")
        else:
            raise AppError(
                ErrorCode.CONFLICT,
                "Only a resolved or recently closed complaint can be disputed.",
            )
        await change_status(
            db,
            complaint,
            Status.REOPENED,
            Actor.CITIZEN,
            actor_id=principal.subject_id,
            detail=detail,
        )
        complaint.reopened_count = (complaint.reopened_count or 0) + 1
        complaint.closed_at = None
        await _append(db, complaint, "resolution_disputed", principal, detail, trace_id)
        # A dispute is escalated at once for a person to look at (spec 14.5, C14).
        await change_status(
            db,
            complaint,
            Status.ESCALATED,
            Actor.SYSTEM,
            detail={"reason": "citizen_dispute"},
        )
        await trigger_escalation(
            db,
            complaint,
            "dispute",
            now_key=f"dispute:{complaint.complaint_id}:{complaint.reopened_count}",
        )
        new_status, escalated = Status.REOPENED.value, True

    if masked_comment:
        db.add(
            Feedback(
                feedback_id=new_ulid(),
                complaint_id=complaint.complaint_id,
                confirmed_resolved=int(body.fixed),
                comment=masked_comment,
            )
        )
    out = ConfirmOut(public_id=complaint.public_id, new_status=new_status, escalated=escalated)
    return await entry.finish(200, out)


@router.post("/complaints/{public_id}/messages", response_model=MessageOut)
async def add_message(
    public_id: str,
    body: MessageIn,
    request: Request,
    principal: Messenger,
    db: Db,
    auth: Auth,
) -> Response:
    """Add information to an open complaint. Moves awaiting_info back to in_progress."""
    entry = await claim(db, request, auth.settings, principal, "complaints.messages", body)
    if entry.replay is not None:
        return entry.replay

    complaint = await _own_complaint(db, public_id, principal.subject_id, lock=True)
    if complaint.status in CLOSED_STATUSES:
        raise AppError(ErrorCode.CONFLICT, "This complaint is closed.")

    trace_id = getattr(request.state, "trace_id", None)
    event = await _append(
        db,
        complaint,
        "citizen_message",
        principal,
        {"note_length": len(body.note)},
        trace_id,
        masked_text=mask_text(body.note),
    )
    if complaint.status == Status.AWAITING_INFO.value:
        await change_status(
            db,
            complaint,
            Status.IN_PROGRESS,
            Actor.CITIZEN,
            actor_id=principal.subject_id,
        )
    out = MessageOut(
        public_id=complaint.public_id, status=complaint.status, event_id=event.event_id
    )
    return await entry.finish(200, out)


async def _append(
    db: AsyncSession,
    complaint: Complaint,
    action: str,
    principal: Principal,
    detail: dict[str, str | int | bool | None],
    trace_id: str | None,
    *,
    masked_text: str | None = None,
) -> ComplaintEvent:
    return await append_event(
        db,
        complaint_id=complaint.complaint_id,
        actor_type=principal.role,
        actor_id=principal.subject_id,
        action=action,
        reason=masked_text,
        detail=detail,
        trace_id=trace_id,
    )


async def _settle_resolution(db: AsyncSession, complaint: Complaint) -> None:
    promise = await db.scalar(
        select(Promise).where(
            Promise.complaint_id == complaint.complaint_id,
            Promise.kind == "resolution",
            Promise.status == "pending",
        )
    )
    if promise:
        await settle_promise(db, promise.promise_id, kept=datetime.now(UTC) <= promise.due_at)


# ---- Ext 4 evidence upload --------------------------------------------------------
from fastapi import File, UploadFile  # noqa: E402  (imported at module level for clarity)


class EvidenceUploadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: UploadFile = Field(description="The complaint evidence image (JPEG/PNG/WebP)")


@router.post(
    "/complaints/{public_id}/evidence",
    summary="Upload evidence image and run quality checks",
)
async def upload_evidence(
    public_id: str,
    upload: Annotated[UploadFile, File(...)],
    principal: Reader,
    db: Db,
) -> dict[str, object]:
    """Validate one uploaded evidence photo.  Deterministic checks only.

    Returns the quality verdict, any flags, and the SHA-256 of the file.  The
    image bytes and EXIF are never logged or included in the response.
    """
    complaint = await _own_complaint(db, public_id, principal.subject_id)
    raw = await upload.read()
    if not raw:
        raise AppError(ErrorCode.VALIDATION_ERROR, "No image data supplied")
    try:
        item = await record_single(db, complaint, raw, actor_id=principal.subject_id)
    except EvidenceError as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"Image rejected: {exc}") from None
    await db.commit()
    return {
        "evidence_id": item.evidence_id,
        "verdict": item.verdict,
        "flags": item.flags_json or [],
        "sha256": item.sha256,
        "phash": item.phash,
        "width": item.width,
        "height": item.height,
        "captured_at": item.captured_at.isoformat() if item.captured_at else None,
    }
