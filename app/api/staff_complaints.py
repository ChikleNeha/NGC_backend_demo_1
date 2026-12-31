"""Staff review queue and decisions (spec 12.2)."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.idempotency import claim
from app.auth.crypto import DecryptionError, FieldCipher, keyed_hash, new_ulid
from app.auth.permissions import STEP_UP_WINDOW, Permission, department_scope
from app.auth.sessions import Principal
from app.db.models import (
    Category,
    Complaint,
    EvidenceItem,
    Outbox,
    Promise,
    ReviewItem,
    SealedAccess,
    StaffUser,
)
from app.db.session import create_session_factory
from app.domain.audit import append_event
from app.domain.closure import linked_earlier_cases, store_resolution_note, verify_closure
from app.domain.complaint_views import CLOSED_STATUSES
from app.domain.evidence import EvidenceError, Verdict, summary_for
from app.domain.evidence_service import (
    decide_evidence,
    ensure_review_item,
    list_evidence,
    record_comparison,
)
from app.domain.masking import mask_text
from app.domain.notifications import TOPIC_STAFF_REPLY
from app.domain.promises import settle_promise
from app.domain.risk import current_risk, risk_for_complaints
from app.domain.routing import assign, change_status
from app.domain.sensitivity import CARRIED_KEY, Flags, clear_earlier_flags
from app.domain.state_machine import (
    ReasonRequired,
    SensitiveCloseForbidden,
    Status,
    TransitionNotAllowed,
    actor_for_role,
    validate_transition,
)
from app.domain.work_orders import open_required_tasks

router = APIRouter(prefix="/v1/staff", tags=["staff"])

Reason = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=5, max_length=500),
    Field(description="Why this was decided. Must not contain names or addresses."),
]
Reviewer = Annotated[Principal, Depends(require(Permission.REVIEW_DECISIONS))]
Transitioner = Annotated[Principal, Depends(require(Permission.TRANSITION_STATUS))]
Revealer = Annotated[Principal, Depends(require(Permission.REQUEST_REVEAL))]
Replier = Annotated[Principal, Depends(require(Permission.REPLY_TO_CITIZEN))]

REVEAL_TTL = timedelta(minutes=15)


class Changes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category_id: str | None = None
    # Only clearing is possible. Nothing here can set a flag.
    sensitive: Literal[False] | None = None
    identity_hiding: Literal[False] | None = None


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "override"]
    reason: Reason
    changes: Changes | None = None


class DecisionOut(BaseModel):
    review_id: str
    status: str
    graph_resumed: bool


class QueueItem(BaseModel):
    review_id: str
    public_id: str
    rule: str
    status: str  # not "open" means decided, still waiting for an officer
    category_id: str | None
    department_id: str | None
    sealed: bool
    created_at: datetime
    text_masked: str | None  # only in the unclassified queue


class SealedItem(BaseModel):
    review_id: str
    public_id: str
    created_at: datetime
    language: str
    sensitive: bool
    identity_hiding: bool
    status: str


class QueueOut(BaseModel):
    items: list[QueueItem | SealedItem]
    next_cursor: str | None


class StaffComplaintItem(BaseModel):
    complaint_id: str
    public_id: str
    status: str
    category_id: str | None
    department_id: str | None
    filed_at: datetime
    sla_due_at: datetime | None
    sensitive: bool
    identity_hidden: bool
    sealed: bool
    masked_snippet: str | None
    risk_level: str | None = None
    risk_score: float | None = None


class StaffComplaintListOut(BaseModel):
    items: list[StaffComplaintItem]
    limit: int
    offset: int


class LinkedEarlierCaseOut(BaseModel):
    link_id: str
    complaint_id: str
    public_id: str
    status: str
    closed_at: datetime | None


class StaffComplaintDetailOut(BaseModel):
    complaint_id: str
    public_id: str
    status: str
    category_id: str | None
    department_id: str | None
    filed_at: datetime
    sla_due_at: datetime | None
    sensitive: bool
    identity_hidden: bool
    sealed: bool
    text_masked: str | None
    risk_level: str | None = None
    risk_score: float | None = None
    linked_earlier_cases: list[LinkedEarlierCaseOut] = Field(default_factory=list)


ResolutionNote = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=2000),
    Field(description="What was fixed, in masked form. Stored encrypted, never in logs."),
]


class TransitionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to_status: Status
    reason: Reason | None = None
    resolution_note: ResolutionNote | None = None


class TransitionOut(BaseModel):
    public_id: str
    status: str
    status_changed_at: datetime


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    async with create_session_factory(request.app.state.engine)() as db:
        yield db


Db = Annotated[AsyncSession, Depends(get_db)]


def invalid(detail: str) -> AppError:
    return AppError(ErrorCode.VALIDATION_ERROR, detail)


async def is_triage_officer(db: AsyncSession, principal: Principal) -> bool:
    if principal.role != "officer":
        return False
    query = select(StaffUser.is_triage).where(
        StaffUser.staff_id == principal.subject_id, StaffUser.active == 1
    )
    return bool(await db.scalar(query))


def require_step_up(principal: Principal) -> None:
    if principal.step_up_at is None or datetime.now(UTC) - principal.step_up_at > STEP_UP_WINDOW:
        raise AppError(ErrorCode.FORBIDDEN, "Confirm with a fresh code first.")


def in_department(principal: Principal) -> ColumnElement[bool]:
    """Classified complaints this person may see. Admins see all of them."""
    scope = department_scope(principal)
    if scope is None:
        return Complaint.department_id.is_not(None)
    return Complaint.department_id.in_(scope)


@router.get("/review_queue", response_model=QueueOut)
async def list_reviews(
    principal: Reviewer,
    db: Db,
    unclassified: bool = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: str | None = None,
) -> QueueOut:
    """Everything still flagged for review, decided or not, until it is assigned."""
    visible: ColumnElement[bool]
    if unclassified:
        if not await is_triage_officer(db, principal):
            raise AppError(ErrorCode.FORBIDDEN)
        require_step_up(principal)
        visible = Complaint.department_id.is_(None)
    else:
        visible = in_department(principal)
    query = (
        select(ReviewItem, Complaint)
        .join(Complaint, Complaint.complaint_id == ReviewItem.complaint_id)
        .where(visible, Complaint.status == Status.FLAGGED_FOR_REVIEW.value)
        .order_by(ReviewItem.review_id)
        .limit(limit + 1)
    )
    if cursor:
        query = query.where(ReviewItem.review_id > cursor)
    rows = (await db.execute(query)).all()

    items: list[QueueItem | SealedItem] = []
    for item, complaint in rows[:limit]:
        sealed = bool(complaint.sensitive or complaint.identity_hidden)
        if unclassified and sealed:
            items.append(
                SealedItem(
                    review_id=item.review_id,
                    public_id=complaint.public_id,
                    created_at=item.created_at,
                    language=complaint.language,
                    sensitive=bool(complaint.sensitive),
                    identity_hiding=bool(complaint.identity_hidden),
                    status=item.status,
                )
            )
            continue
        items.append(
            QueueItem(
                review_id=item.review_id,
                public_id=complaint.public_id,
                rule=item.rule,
                status=item.status,
                category_id=complaint.category_id,
                department_id=complaint.department_id,
                sealed=sealed,
                created_at=item.created_at,
                text_masked=complaint.text_masked if unclassified else None,
            )
        )
    next_cursor = items[-1].review_id if len(rows) > limit else None
    return QueueOut(items=items, next_cursor=next_cursor)


def _staff_scope_filter(principal: Principal) -> ColumnElement[bool] | None:
    scope = department_scope(principal)
    if scope is None:
        return None
    return Complaint.department_id.in_(scope)


@router.get("/complaints", response_model=StaffComplaintListOut)
async def list_staff_complaints(
    principal: Reviewer,
    db: Db,
    status: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> StaffComplaintListOut:
    """Department-scoped staff complaint list with masked text and current risk only."""
    query = select(Complaint).order_by(Complaint.filed_at.desc(), Complaint.complaint_id.desc())
    scope_filter = _staff_scope_filter(principal)
    if scope_filter is not None:
        query = query.where(scope_filter)
    if status:
        query = query.where(Complaint.status == status)
    rows = list(await db.scalars(query.offset(offset).limit(limit)))
    risks = await risk_for_complaints(db, [row.complaint_id for row in rows])
    items: list[StaffComplaintItem] = []
    for row in rows:
        sealed = bool(row.sensitive or row.identity_hidden)
        risk = risks.get(row.complaint_id)
        items.append(
            StaffComplaintItem(
                complaint_id=row.complaint_id,
                public_id=row.public_id,
                status=row.status,
                category_id=row.category_id,
                department_id=row.department_id,
                filed_at=row.filed_at,
                sla_due_at=row.sla_due_at,
                sensitive=bool(row.sensitive),
                identity_hidden=bool(row.identity_hidden),
                sealed=sealed,
                masked_snippet=None if sealed else mask_text(row.text_masked or "")[:200],
                risk_level=risk.level if risk is not None else None,
                risk_score=risk.score if risk is not None else None,
            )
        )
    return StaffComplaintListOut(items=items, limit=limit, offset=offset)


@router.get("/complaints/{complaint_id}", response_model=StaffComplaintDetailOut)
async def get_staff_complaint(
    complaint_id: str,
    principal: Reviewer,
    db: Db,
) -> StaffComplaintDetailOut:
    """Department-scoped staff detail. Sealed text is never returned."""
    query = select(Complaint).where(
        or_(Complaint.complaint_id == complaint_id, Complaint.public_id == complaint_id)
    )
    scope_filter = _staff_scope_filter(principal)
    if scope_filter is not None:
        query = query.where(scope_filter)
    row = await db.scalar(query)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND)
    sealed = bool(row.sensitive or row.identity_hidden)
    risk = await current_risk(db, row.complaint_id)
    earlier = await linked_earlier_cases(db, row.complaint_id, department_id=row.department_id)
    return StaffComplaintDetailOut(
        complaint_id=row.complaint_id,
        public_id=row.public_id,
        status=row.status,
        category_id=row.category_id,
        department_id=row.department_id,
        filed_at=row.filed_at,
        sla_due_at=row.sla_due_at,
        sensitive=bool(row.sensitive),
        identity_hidden=bool(row.identity_hidden),
        sealed=sealed,
        text_masked=None if sealed else mask_text(row.text_masked or ""),
        risk_level=risk.level if risk is not None else None,
        risk_score=risk.score if risk is not None else None,
        linked_earlier_cases=[
            LinkedEarlierCaseOut(
                link_id=link.link_id,
                complaint_id=link.complaint_id,
                public_id=link.public_id,
                status=link.status,
                closed_at=link.closed_at,
            )
            for link in earlier
        ],
    )


class RevealIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Reason
    identity: bool = Field(
        default=False,
        validation_alias=AliasChoices("identity", "reveal_identity"),
        description="Ask to reveal the private handle. Needs a second admin approval.",
    )


class RevealOut(BaseModel):
    access_id: str
    text: str | None = None
    handle: str | None = None
    identity: str | None = None
    status: str | None = None
    expires_at: datetime


class ApproveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Reason | None = None


class ReplyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ReplyOut(BaseModel):
    public_id: str
    status: str
    event_id: int
    notification_queued: bool


async def _has_reveal_flag(db: AsyncSession, principal: Principal) -> bool:
    flag = await db.scalar(
        select(StaffUser.can_reveal_sealed).where(
            StaffUser.staff_id == principal.subject_id,
            StaffUser.active == 1,
        )
    )
    return bool(flag)


@router.post(
    "/complaints/{complaint_id}/reveal",
    response_model=RevealOut,
    response_model_exclude_none=True,
)
async def reveal_complaint(
    complaint_id: str,
    body: RevealIn,
    auth: Auth,
    principal: Revealer,
    db: Db,
) -> RevealOut:
    """Open sealed text for 15 minutes after a written reason. Identity needs approval."""
    query = select(Complaint).where(
        or_(Complaint.complaint_id == complaint_id, Complaint.public_id == complaint_id)
    )
    scope_filter = _staff_scope_filter(principal)
    if scope_filter is not None:
        query = query.where(scope_filter)
    complaint = await db.scalar(query)
    if complaint is None:
        raise AppError(ErrorCode.NOT_FOUND)
    if not await _has_reveal_flag(db, principal):
        raise AppError(ErrorCode.FORBIDDEN, "Sealed reveal is not enabled for this account.")
    require_step_up(principal)
    if not (complaint.sensitive or complaint.identity_hidden):
        raise AppError(ErrorCode.CONFLICT, "This complaint is not sealed.")

    now = datetime.now(UTC)
    expires_at = now + REVEAL_TTL
    masked_reason = mask_text(body.reason)
    access_id = new_ulid()
    reason_hmac = keyed_hash(auth.settings.phone_pepper, "reveal_reason", masked_reason)

    if body.identity:
        db.add(
            SealedAccess(
                access_id=access_id,
                complaint_id=complaint.complaint_id,
                staff_id=principal.subject_id,
                reason=masked_reason,
                scope="identity",
                status="pending_approval",
                expires_at=expires_at,
                created_at=now,
            )
        )
        await db.flush()
        await append_event(
            db,
            complaint_id=complaint.complaint_id,
            actor_type=principal.role,
            actor_id=principal.subject_id,
            action="sealed_reveal",
            detail={
                "access_id": access_id,
                "complaint_id": complaint.complaint_id,
                "staff_id": principal.subject_id,
                "scope": "identity",
                "status": "pending_approval",
                "reason_hmac": reason_hmac,
            },
        )
        await db.commit()
        return RevealOut(access_id=access_id, status="pending_approval", expires_at=expires_at)

    try:
        plaintext = FieldCipher.from_settings(auth.settings).decrypt(
            complaint.text_key_id,
            complaint.text_original_enc,
            f"complaints.text_original:{complaint.complaint_id}",
        )
    except DecryptionError:
        raise AppError(ErrorCode.INTERNAL_ERROR, "Sealed text could not be opened.") from None

    db.add(
        SealedAccess(
            access_id=access_id,
            complaint_id=complaint.complaint_id,
            staff_id=principal.subject_id,
            reason=masked_reason,
            scope="text",
            status="active",
            expires_at=expires_at,
            created_at=now,
        )
    )
    await db.flush()
    await append_event(
        db,
        complaint_id=complaint.complaint_id,
        actor_type=principal.role,
        actor_id=principal.subject_id,
        action="sealed_reveal",
        detail={
            "access_id": access_id,
            "complaint_id": complaint.complaint_id,
            "staff_id": principal.subject_id,
            "scope": "text",
            "status": "active",
            "reason_hmac": reason_hmac,
        },
    )
    await db.commit()
    return RevealOut(access_id=access_id, text=plaintext, expires_at=expires_at)


@router.post(
    "/sealed-access/{access_id}/approve",
    response_model=RevealOut,
    response_model_exclude_none=True,
)
async def approve_identity_reveal(
    access_id: str,
    auth: Auth,
    principal: Revealer,
    db: Db,
    body: ApproveIn | None = None,
) -> RevealOut:
    """Second-admin approval for an identity reveal request (step up required)."""
    if principal.role != "admin":
        raise AppError(ErrorCode.FORBIDDEN, "A second admin must approve identity reveal.")
    if not await _has_reveal_flag(db, principal):
        raise AppError(ErrorCode.FORBIDDEN, "Sealed reveal is not enabled for this account.")
    require_step_up(principal)
    access = await db.scalar(
        select(SealedAccess).where(SealedAccess.access_id == access_id).with_for_update()
    )
    if access is None:
        raise AppError(ErrorCode.NOT_FOUND)
    if access.staff_id == principal.subject_id:
        raise AppError(ErrorCode.FORBIDDEN, "A different admin must approve identity reveal.")
    if access.scope != "identity":
        raise AppError(ErrorCode.CONFLICT, "This request is not an identity reveal.")
    now = datetime.now(UTC)
    if access.status != "pending_approval":
        raise AppError(ErrorCode.CONFLICT, "This reveal request is no longer pending.")
    if access.expires_at <= now:
        access.status = "expired"
        await db.commit()
        raise AppError(ErrorCode.CONFLICT, "This reveal request has expired.")

    complaint = await db.get(Complaint, access.complaint_id)
    if complaint is None:
        raise AppError(ErrorCode.NOT_FOUND)
    access.status = "active"
    access.second_approver_id = principal.subject_id
    access.approved_at = now
    access.expires_at = now + REVEAL_TTL
    detail: dict[str, str | int | bool | None] = {
        "access_id": access.access_id,
        "complaint_id": access.complaint_id,
        "staff_id": access.staff_id,
        "second_approver_id": principal.subject_id,
        "reason_hmac": keyed_hash(auth.settings.phone_pepper, "reveal_reason", access.reason),
    }
    if body is not None and body.reason is not None:
        detail["approval_reason_hmac"] = keyed_hash(
            auth.settings.phone_pepper, "reveal_approval_reason", mask_text(body.reason)
        )
    await append_event(
        db,
        complaint_id=complaint.complaint_id,
        actor_type=principal.role,
        actor_id=principal.subject_id,
        action="sealed_identity_approved",
        detail=detail,
    )
    await db.commit()
    return RevealOut(
        access_id=access.access_id,
        handle=complaint.handle,
        identity=complaint.handle,
        status="active",
        expires_at=access.expires_at,
    )


@router.post("/complaints/{complaint_id}/reply", response_model=ReplyOut)
async def reply_to_citizen(
    complaint_id: str,
    body: ReplyIn,
    request: Request,
    auth: Auth,
    principal: Replier,
    db: Db,
) -> Response:
    """Send a masked reply to the citizen and queue one discreet/localized notice."""
    entry = await claim(db, request, auth.settings, principal, "staff.reply", body)
    if entry.replay is not None:
        return entry.replay

    query = select(Complaint).where(
        or_(Complaint.complaint_id == complaint_id, Complaint.public_id == complaint_id)
    )
    scope_filter = _staff_scope_filter(principal)
    if scope_filter is not None:
        query = query.where(scope_filter)
    complaint = await db.scalar(query.with_for_update().execution_options(populate_existing=True))
    if complaint is None:
        raise AppError(ErrorCode.NOT_FOUND)
    if complaint.status in CLOSED_STATUSES:
        raise AppError(ErrorCode.CONFLICT, "This complaint is closed.")

    masked = mask_text(body.message)
    event = await append_event(
        db,
        complaint_id=complaint.complaint_id,
        actor_type=principal.role,
        actor_id=principal.subject_id,
        action="staff_reply",
        reason=masked,
        detail={
            "message_hmac": keyed_hash(auth.settings.phone_pepper, "staff_reply", masked),
        },
        trace_id=getattr(request.state, "trace_id", None),
    )
    db.add(
        Outbox(
            id=new_ulid(),
            topic=TOPIC_STAFF_REPLY,
            payload={"complaint_id": complaint.complaint_id, "event_id": event.event_id},
        )
    )
    await db.flush()
    out = ReplyOut(
        public_id=complaint.public_id,
        status=complaint.status,
        event_id=event.event_id,
        notification_queued=True,
    )
    return await entry.finish(200, out)


@router.post("/review_queue/{review_id}/decision", response_model=DecisionOut)
async def decide_review(
    review_id: str,
    body: DecisionIn,
    request: Request,
    auth: Auth,
    principal: Reviewer,
    db: Db,
) -> DecisionOut:
    """Decide a review item, then assign. Everything commits together or not at all."""
    visible = in_department(principal)
    if await is_triage_officer(db, principal):
        visible = or_(visible, Complaint.department_id.is_(None))
    query = (
        select(ReviewItem, Complaint)
        .join(Complaint, Complaint.complaint_id == ReviewItem.complaint_id)
        .where(ReviewItem.review_id == review_id, visible)
        .with_for_update(key_share=True)
    )
    row = (await db.execute(query)).first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND)
    item, complaint = row
    if complaint.department_id is None:
        require_step_up(principal)
        if complaint.sensitive or complaint.identity_hidden:
            raise AppError(
                ErrorCode.FORBIDDEN, "Sealed items can't be decided until reveal is built."
            )
    if item.status != "open" or complaint.status != Status.FLAGGED_FOR_REVIEW:
        raise AppError(ErrorCode.CONFLICT, "This item has already been decided.")

    wanted = body.changes or Changes()
    previous_category = complaint.category_id
    previous_department = complaint.department_id
    category_id = wanted.category_id or previous_category
    category = await db.get(Category, category_id) if category_id else None
    if category is None:
        raise invalid("A category from the Category Master is required.")

    clear_sensitive = wanted.sensitive is False
    clear_identity = wanted.identity_hiding is False
    changed = category_id != previous_category or clear_sensitive or clear_identity
    if (body.decision == "override") != changed:
        raise invalid("Only an override takes changes, and needs one.")

    own = Flags(bool(category.sensitive), bool(category.identity_hiding))
    # A new category can add flags. It never removes one.
    flags = own | Flags(bool(complaint.sensitive), bool(complaint.identity_hidden))
    if clear_sensitive or clear_identity:
        floor = clear_earlier_flags(own, body.reason)
        carried = Flags.from_json(item.suggestion_json.get(CARRIED_KEY))
        if (clear_sensitive and (floor.sensitive or not carried.sensitive)) or (
            clear_identity and (floor.identity_hiding or not carried.identity_hiding)
        ):
            raise invalid("This flag cannot be cleared.")

    complaint.category_id = category.category_id
    complaint.department_id = category.responsible_department_id
    complaint.sensitive = int(flags.sensitive and not clear_sensitive)
    complaint.identity_hidden = int(flags.identity_hiding and not clear_identity)
    complaint.sla_due_at = complaint.filed_at + timedelta(days=category.sla_days)

    item.status = "overridden" if body.decision == "override" else "approved"
    item.decided_by = principal.subject_id
    item.decided_at = datetime.now(UTC)
    item.decision_reason = mask_text(body.reason)
    await append_event(
        db,
        complaint_id=complaint.complaint_id,
        actor_type=principal.role,
        actor_id=principal.subject_id,
        action="review_decision",
        detail={
            "review_id": item.review_id,
            "decision": body.decision,
            "previous_category_id": previous_category,
            "category_id": category.category_id,
            "cleared_sensitive": clear_sensitive,
            "cleared_identity_hiding": clear_identity,
            "reason_hmac": keyed_hash(
                auth.settings.phone_pepper, "review_reason", item.decision_reason
            ),
        },
        trace_id=getattr(request.state, "trace_id", None),
    )
    await assign(
        db,
        complaint,
        category,
        actor_for_role(principal.role),
        actor_id=principal.subject_id,
        previous_department_id=previous_department,
    )
    result = DecisionOut(review_id=item.review_id, status=item.status, graph_resumed=False)
    await db.commit()
    return result


async def _settle_pending(db: AsyncSession, complaint_id: str, kind: str) -> None:
    """Mark a pending promise kept if it is on time, else broken."""
    promise = await db.scalar(
        select(Promise).where(
            Promise.complaint_id == complaint_id,
            Promise.kind == kind,
            Promise.status == "pending",
        )
    )
    if promise:
        await settle_promise(db, promise.promise_id, kept=datetime.now(UTC) <= promise.due_at)


@router.post("/complaints/{complaint_id}/transition", response_model=TransitionOut)
async def transition_complaint(
    complaint_id: str,
    body: TransitionIn,
    request: Request,
    auth: Auth,
    principal: Transitioner,
    db: Db,
) -> Response:
    """Change status through the guard table. Officers are limited to their departments."""
    entry = await claim(db, request, auth.settings, principal, "staff.transition", body)
    if entry.replay is not None:
        return entry.replay

    complaint = await db.scalar(
        select(Complaint)
        .where(
            or_(Complaint.complaint_id == complaint_id, Complaint.public_id == complaint_id),
            in_department(principal),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if complaint is None:
        raise AppError(ErrorCode.NOT_FOUND)

    target = body.to_status
    actor = actor_for_role(principal.role)
    previous = Status(complaint.status)
    if target is Status.RESOLVED_PENDING_CONFIRMATION:
        open_tasks = await open_required_tasks(db, complaint.complaint_id)
        if open_tasks:
            ids = [task.id for task in open_tasks]
            raise AppError(
                ErrorCode.CONFLICT,
                "open_required_tasks: complete or cancel required tasks first",
                extra={
                    "subcode": "open_required_tasks",
                    "open_task_ids": ids,
                    "task_ids": ids,
                    "blocking_tasks": [
                        {
                            "task_id": task.id,
                            "task_key": task.task_key,
                            "status": task.status,
                        }
                        for task in open_tasks
                    ],
                },
            )
    note = body.resolution_note or body.reason
    detail: dict[str, str | int | bool | None] | None = None
    if body.reason:
        detail = {
            "reason_hmac": keyed_hash(auth.settings.phone_pepper, "transition_reason", body.reason)
        }
    if target is Status.RESOLVED_PENDING_CONFIRMATION and note:
        detail = dict(detail or {})
        detail["resolution_note_present"] = True
        detail["resolution_note_hmac"] = keyed_hash(
            auth.settings.phone_pepper, "resolution_note", note
        )

    try:
        if target is Status.ASSIGNED:
            # Assigning picks an officer, writes the work order and settles the promise.
            category = (
                await db.get(Category, complaint.category_id) if complaint.category_id else None
            )
            if category is None:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR, "A category from the Category Master is required."
                )
            validate_transition(
                previous,
                target,
                actor,
                sensitive=bool(complaint.sensitive),
                reason=body.reason,
            )
            await assign(db, complaint, category, actor, actor_id=principal.subject_id)
        else:
            await change_status(
                db,
                complaint,
                target,
                actor,
                actor_id=principal.subject_id,
                reason=body.reason,
                detail=detail,
                actor_type=principal.role,
            )
    except ReasonRequired:
        raise AppError(
            ErrorCode.VALIDATION_ERROR, "A reason is required for this status change."
        ) from None
    except (TransitionNotAllowed, SensitiveCloseForbidden):
        raise AppError(ErrorCode.CONFLICT, "This status change is not allowed.") from None
    except IntegrityError as exc:
        if "open_required_tasks" in str(exc.orig):
            raise AppError(
                ErrorCode.CONFLICT,
                "open_required_tasks: complete or cancel required tasks first",
                extra={"subcode": "open_required_tasks"},
            ) from None
        raise

    if target is Status.CLOSED:
        complaint.closed_at = datetime.now(UTC)
        await _settle_pending(db, complaint.complaint_id, "resolution")
    elif target is Status.RESOLVED_PENDING_CONFIRMATION:
        complaint.resolved_at = datetime.now(UTC)
        await _settle_pending(db, complaint.complaint_id, "resolution")
        cipher = FieldCipher.from_settings(auth.settings)
        masked_note = store_resolution_note(complaint, note, cipher)
        await verify_closure(
            db,
            complaint,
            resolution_note=masked_note,
            cipher=cipher,
            settings=auth.settings,
            actor_id=principal.subject_id,
            actor_role="staff",
            trace_id=getattr(request.state, "trace_id", None),
            now=complaint.resolved_at,
        )
    elif target is Status.IN_PROGRESS and previous in (
        Status.ASSIGNED,
        Status.REOPENED,
        Status.ESCALATED,
    ):
        await _settle_pending(db, complaint.complaint_id, "first_update")

    out = TransitionOut(
        public_id=complaint.public_id,
        status=complaint.status,
        status_changed_at=complaint.status_changed_at,
    )
    return await entry.finish(200, out)


@router.post(
    "/complaints/{complaint_id}/evidence/compare",
    summary="Compare before/after evidence images",
)
async def compare_evidence_endpoint(
    complaint_id: str,
    before: Annotated[UploadFile, File(..., description="Before evidence image")],
    after: Annotated[UploadFile, File(..., description="After evidence image")],
    principal: Reviewer,
    db: Db,
) -> dict[str, object]:
    """Compare two evidence photos with the deterministic checks and store them.

    A NEEDS_REVIEW verdict opens one review item; complaint status is never
    changed here.  No model is called.
    """
    complaint = await db.scalar(
        select(Complaint).where(
            or_(Complaint.complaint_id == complaint_id, Complaint.public_id == complaint_id)
        )
    )
    if complaint is None:
        raise AppError(ErrorCode.NOT_FOUND, "Complaint not found")

    before_raw = await before.read()
    after_raw = await after.read()
    try:
        assessment, verdict, before_item, after_item = await record_comparison(
            db, complaint, before_raw, after_raw, actor_id=principal.subject_id
        )
    except EvidenceError as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, f"Image rejected: {exc}") from None

    review_id = None
    if verdict is Verdict.NEEDS_REVIEW:
        detail = "; ".join(f.detail for f in assessment.flags) or "evidence needs review"
        review_id = await ensure_review_item(
            db, complaint.complaint_id, after_item.evidence_id, verdict, detail
        )
    await db.commit()

    return {
        "verdict": verdict.value,
        "summary": summary_for(verdict, assessment.flags),
        "sealed": bool(complaint.sensitive or complaint.identity_hidden),
        "evidence_ids": [before_item.evidence_id, after_item.evidence_id],
        "review_id": review_id,
        "flags": [
            {"code": f.code, "severity": f.severity, "detail": f.detail} for f in assessment.flags
        ],
        "before": {
            "sha256": before_item.sha256,
            "phash": before_item.phash,
            "captured_at": before_item.captured_at.isoformat() if before_item.captured_at else None,
        },
        "after": {
            "sha256": after_item.sha256,
            "phash": after_item.phash,
            "captured_at": after_item.captured_at.isoformat() if after_item.captured_at else None,
        },
        "same_scene_ratio": assessment.same_scene_ratio,
    }


class EvidenceDecisionIn(BaseModel):
    decision: Literal["accepted", "rejected"]


@router.get(
    "/complaints/{complaint_id}/evidence",
    summary="Officer evidence lists: matched, suspicious, uncertain",
)
async def get_evidence_lists(
    complaint_id: str,
    principal: Reviewer,
    db: Db,
) -> dict[str, object]:
    """Read-only view for an officer.  Nothing is closed or reopened."""
    complaint = await db.scalar(
        select(Complaint).where(
            or_(Complaint.complaint_id == complaint_id, Complaint.public_id == complaint_id)
        )
    )
    if complaint is None:
        raise AppError(ErrorCode.NOT_FOUND, "Complaint not found")
    lists = await list_evidence(db, complaint.complaint_id)
    return {"complaint_id": complaint.public_id, **lists}


@router.post(
    "/evidence/{evidence_id}/decision",
    summary="Officer accepts or rejects one evidence item",
)
async def decide_evidence_endpoint(
    evidence_id: str,
    body: EvidenceDecisionIn,
    principal: Reviewer,
    db: Db,
) -> dict[str, object]:
    """A person decides.  The verdict itself is never rewritten."""
    item = await db.scalar(select(EvidenceItem).where(EvidenceItem.evidence_id == evidence_id))
    if item is None:
        raise AppError(ErrorCode.NOT_FOUND, "Evidence not found")
    await decide_evidence(db, item, decision=body.decision, actor_id=principal.subject_id)
    await db.commit()
    return {
        "evidence_id": item.evidence_id,
        "verdict": item.verdict,
        "decision": item.decision,
        "decided_by": item.decided_by,
    }
