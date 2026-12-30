"""Citizen complaint APIs: list, read, confirm resolution and add information (spec 9.2, 12.2).

A citizen only ever sees complaints where citizen_id matches their own id. Anything
else is NOT_FOUND, so complaint numbers cannot be probed.
"""

import base64
import binascii
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints
from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.idempotency import claim
from app.api.staff_complaints import get_db
from app.auth.crypto import keyed_hash, new_ulid
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.db.models import (
    Category,
    Citizen,
    Complaint,
    ComplaintEvent,
    Department,
    EscalationEvent,
    Feedback,
    Promise,
)
from app.domain.audit import append_event
from app.domain.escalation import trigger_escalation
from app.domain.masking import mask_text
from app.domain.promises import settle_promise
from app.domain.routing import change_status
from app.domain.state_machine import Actor, Status

router = APIRouter(prefix="/v1", tags=["complaints"])

TIMELINE_LIMIT = 10
REOPEN_WINDOW = timedelta(days=14)
CLOSED_STATUSES = (Status.CLOSED.value, Status.REJECTED.value)
SKIPPED_ACTIONS = ("promises_created", "escalation_triggered")

Db = Annotated[AsyncSession, Depends(get_db)]
Reader = Annotated[Principal, Depends(require(Permission.READ_OWN_COMPLAINTS))]
Confirmer = Annotated[Principal, Depends(require(Permission.CONFIRM_RESOLUTION))]
Messenger = Annotated[Principal, Depends(require(Permission.READ_OWN_COMPLAINTS))]
AcceptLanguage = Annotated[str | None, Header(alias="Accept-Language")]

Comment = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]

STATUS_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "draft": "Draft",
        "submitted": "Submitted",
        "triaged": "Triaged",
        "assigned": "Assigned",
        "in_progress": "In progress",
        "awaiting_info": "Waiting for your information",
        "resolved_pending_confirmation": "Resolved, awaiting your confirmation",
        "closed": "Closed",
        "escalated": "Escalated",
        "reopened": "Reopened",
        "rejected": "Rejected",
        "flagged_for_review": "Under review",
    },
    "hi": {
        "draft": "मसौदा",
        "submitted": "जमा किया गया",
        "triaged": "प्रारंभिक जाँच",
        "assigned": "अधिकारी को सौंपा गया",
        "in_progress": "कार्रवाई में",
        "awaiting_info": "आपकी जानकारी की प्रतीक्षा है",
        "resolved_pending_confirmation": "समाधान हुआ, आपकी पुष्टि बाकी",
        "closed": "बंद",
        "escalated": "उच्च स्तर पर",
        "reopened": "फिर से खोला गया",
        "rejected": "अस्वीकृत",
        "flagged_for_review": "समीक्षा में",
    },
    "mr": {
        "draft": "मसुदा",
        "submitted": "सादर केली",
        "triaged": "प्राथमिक तपासणी",
        "assigned": "अधिकाऱ्याकडे सोपवली",
        "in_progress": "कार्यवाहीत",
        "awaiting_info": "तुमच्या माहितीची प्रतीक्षा आहे",
        "resolved_pending_confirmation": "निराकरण झाले, तुमच्या पुष्टीची प्रतीक्षा",
        "closed": "बंद",
        "escalated": "वरिष्ठ स्तरावर",
        "reopened": "पुन्हा उघडली",
        "rejected": "नाकारली",
        "flagged_for_review": "पुनरावलोकनात",
    },
}

GENERIC_CATEGORY = {
    "en": "Sensitive complaint",
    "hi": "संवेदनशील शिकायत",
    "mr": "संवेदनशील तक्रार",
}

ACTION_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "review_decision": "Review completed",
        "resolution_confirmed": "Resolution confirmed",
        "resolution_disputed": "Resolution disputed",
        "citizen_message": "Information added",
        "department_changed": "Department changed",
        "promise_kept": "Promise kept",
        "promise_broken": "Promise missed",
        "update": "Update",
    },
    "hi": {
        "review_decision": "समीक्षा पूरी हुई",
        "resolution_confirmed": "समाधान की पुष्टि हुई",
        "resolution_disputed": "समाधान पर सवाल उठाया गया",
        "citizen_message": "जानकारी जोड़ी गई",
        "department_changed": "विभाग बदला गया",
        "promise_kept": "वादा निभाया गया",
        "promise_broken": "वादा चूक गया",
        "update": "अपडेट",
    },
    "mr": {
        "review_decision": "पुनरावलोकन पूर्ण झाले",
        "resolution_confirmed": "निराकरणाची पुष्टी झाली",
        "resolution_disputed": "निराकरणावर आक्षेप घेतला",
        "citizen_message": "माहिती जोडली",
        "department_changed": "विभाग बदलला",
        "promise_kept": "वचन पाळले",
        "promise_broken": "वचन चुकले",
        "update": "अद्ययावत",
    },
}


ESCALATION_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "supervisor": "Escalated to supervisor",
        "senior": "Escalated to senior officer",
        "human": "Human intervention required",
    },
    "hi": {
        "supervisor": "पर्यवेक्षक के पास भेजा गया",
        "senior": "वरिष्ठ अधिकारी के पास भेजा गया",
        "human": "मानवीय हस्तक्षेप आवश्यक",
    },
    "mr": {
        "supervisor": "पर्यवेक्षकाकडे पाठवले",
        "senior": "वरिष्ठ अधिकाऱ्याकडे पाठवले",
        "human": "मानवी हस्तक्षेप आवश्यक",
    },
}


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


def _language(header: str | None, preferred: str | None) -> str:
    """First supported language in Accept-Language, else the citizen preference."""
    if header:
        for part in header.split(","):
            tag = part.split(";", 1)[0].strip().lower().split("-", 1)[0]
            if tag in STATUS_LABELS:
                return tag
    return preferred if preferred in STATUS_LABELS else "en"


async def _preferred_language(db: AsyncSession, citizen_id: str) -> str | None:
    value = await db.scalar(
        select(Citizen.preferred_language).where(Citizen.citizen_id == citizen_id)
    )
    return value or None


def _is_sealed(complaint: Complaint) -> bool:
    return bool(complaint.sensitive or complaint.identity_hidden)


def _category_label(category: Category | None, *, sealed: bool, language: str) -> str | None:
    if category is None:
        return None
    if sealed:
        return GENERIC_CATEGORY[language]
    if category.subcategory:
        return f"{category.category} - {category.subcategory}"
    return category.category


def _timeline_label(event: ComplaintEvent, language: str) -> str:
    if event.action == "status_changed" and event.to_status:
        label = STATUS_LABELS[language].get(event.to_status)
        if label:
            return label
    actions = ACTION_LABELS[language]
    return actions.get(event.action, actions["update"])


def _escalation_label(event: EscalationEvent, language: str) -> str:
    labels = ESCALATION_LABELS.get(language, ESCALATION_LABELS["en"])
    if event.level_to == 1:
        return labels["supervisor"]
    if event.level_to == 2:
        return labels["senior"]
    return labels["human"]


def _encode_cursor(complaint: Complaint) -> str:
    raw = f"{complaint.filed_at.astimezone(UTC).isoformat()}|{complaint.complaint_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
        stamp, separator, complaint_id = raw.partition("|")
        if not separator or not complaint_id:
            raise ValueError
        filed_at = datetime.fromisoformat(stamp)
        if filed_at.tzinfo is None:
            raise ValueError
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise AppError(ErrorCode.VALIDATION_ERROR, "Invalid cursor.") from None
    return filed_at.astimezone(UTC), complaint_id


async def _last_updates(db: AsyncSession, complaint_ids: list[str]) -> dict[str, datetime]:
    if not complaint_ids:
        return {}
    rows = await db.execute(
        select(ComplaintEvent.complaint_id, func.max(ComplaintEvent.created_at))
        .where(ComplaintEvent.complaint_id.in_(complaint_ids))
        .group_by(ComplaintEvent.complaint_id)
    )
    return {
        complaint_id: latest
        for complaint_id, latest in rows.all()
        if complaint_id is not None and latest is not None
    }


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
    language = _language(accept_language, await _preferred_language(db, principal.subject_id))
    query = (
        select(Complaint, Category, Department)
        .outerjoin(Category, Category.category_id == Complaint.category_id)
        .outerjoin(Department, Department.department_id == Complaint.department_id)
        .where(Complaint.citizen_id == principal.subject_id)
        .order_by(Complaint.filed_at.desc(), Complaint.complaint_id.desc())
        .limit(limit + 1)
    )
    if status_filter == "open":
        query = query.where(Complaint.status.not_in(CLOSED_STATUSES))
    elif status_filter == "closed":
        query = query.where(Complaint.status.in_(CLOSED_STATUSES))
    if cursor:
        filed_at, complaint_id = _decode_cursor(cursor)
        query = query.where(
            tuple_(Complaint.filed_at, Complaint.complaint_id) < (filed_at, complaint_id)
        )

    rows = (await db.execute(query)).all()
    page = rows[:limit]
    latest = await _last_updates(db, [complaint.complaint_id for complaint, _, _ in page])
    items = []
    for complaint, category, _department in page:
        sealed = _is_sealed(complaint)
        updated = max(
            complaint.status_changed_at,
            latest.get(complaint.complaint_id, complaint.status_changed_at),
        )
        items.append(
            MyComplaintItem(
                public_id=complaint.public_id,
                status=complaint.status,
                status_label=STATUS_LABELS[language].get(complaint.status, complaint.status),
                category_label=_category_label(category, sealed=sealed, language=language),
                filed_at=complaint.filed_at,
                last_update_at=updated,
            )
        )
    next_cursor = _encode_cursor(page[-1][0]) if len(rows) > limit else None
    return MyComplaintsOut(items=items, next_cursor=next_cursor)


@router.get("/complaints/{public_id}", response_model=ComplaintDetail)
async def read_complaint(
    public_id: str,
    principal: Reader,
    db: Db,
    accept_language: AcceptLanguage = None,
) -> ComplaintDetail:
    """Status, timeline and promises of one of the caller's complaints."""
    row = (
        await db.execute(
            select(Complaint, Category, Department)
            .outerjoin(Category, Category.category_id == Complaint.category_id)
            .outerjoin(Department, Department.department_id == Complaint.department_id)
            .where(
                Complaint.public_id == public_id,
                Complaint.citizen_id == principal.subject_id,
            )
        )
    ).first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND)
    complaint, category, department = row
    language = _language(accept_language, await _preferred_language(db, principal.subject_id))
    sealed = _is_sealed(complaint)

    promises = list(
        await db.scalars(
            select(Promise)
            .where(Promise.complaint_id == complaint.complaint_id)
            .order_by(Promise.seq)
        )
    )
    events = list(
        await db.scalars(
            select(ComplaintEvent)
            .where(
                ComplaintEvent.complaint_id == complaint.complaint_id,
                ComplaintEvent.action.not_in(SKIPPED_ACTIONS),
            )
            .order_by(ComplaintEvent.event_id.desc())
            .limit(TIMELINE_LIMIT)
        )
    )
    escalation_events = list(
        await db.scalars(
            select(EscalationEvent)
            .where(EscalationEvent.complaint_id == complaint.complaint_id)
            .order_by(EscalationEvent.created_at.desc())
            .limit(TIMELINE_LIMIT)
        )
    )
    latest_event = await db.scalar(
        select(func.max(ComplaintEvent.created_at)).where(
            ComplaintEvent.complaint_id == complaint.complaint_id
        )
    )
    latest_escalation = await db.scalar(
        select(func.max(EscalationEvent.created_at)).where(
            EscalationEvent.complaint_id == complaint.complaint_id
        )
    )
    last_update = max(
        complaint.status_changed_at,
        latest_event or complaint.status_changed_at,
        latest_escalation or complaint.status_changed_at,
    )
    timeline = [(event.created_at, _timeline_label(event, language)) for event in events] + [
        (event.created_at, _escalation_label(event, language)) for event in escalation_events
    ]
    timeline.sort(key=lambda item: item[0], reverse=True)
    return ComplaintDetail(
        public_id=complaint.public_id,
        status=complaint.status,
        status_label=STATUS_LABELS[language].get(complaint.status, complaint.status),
        category_label=_category_label(category, sealed=sealed, language=language),
        department_name=department.name if department else None,
        filed_at=complaint.filed_at,
        last_update_at=last_update,
        sla_due_at=complaint.sla_due_at,
        assigned=complaint.assigned_staff_id is not None,
        promises=[
            PromiseView(kind=p.kind, text=p.text, due_at=p.due_at, status=p.status)
            for p in promises
        ],
        timeline=[TimelineItem(at=at, label=label) for at, label in timeline[:TIMELINE_LIMIT]],
        sealed=sealed,
        escalation_level=int(complaint.escalation_level or 0),
        escalation_due_at=complaint.escalation_due_at,
        human_intervention_required=bool(complaint.human_intervention_required),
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
