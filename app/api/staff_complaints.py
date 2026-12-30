"""Staff review queue and decisions (spec 12.2)."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.idempotency import claim
from app.auth.crypto import keyed_hash
from app.auth.permissions import STEP_UP_WINDOW, Permission, department_scope
from app.auth.sessions import Principal
from app.db.models import Category, Complaint, EvidenceItem, Promise, ReviewItem, StaffUser
from app.db.session import create_session_factory
from app.domain.audit import append_event
from app.domain.evidence import EvidenceError, Verdict, summary_for
from app.domain.evidence_service import (
    decide_evidence,
    ensure_review_item,
    list_evidence,
    record_comparison,
)
from app.domain.masking import mask_text
from app.domain.promises import settle_promise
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


class TransitionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to_status: Status
    reason: Reason | None = None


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
    detail: dict[str, str | int | bool | None] | None = None
    if body.reason:
        detail = {
            "reason_hmac": keyed_hash(auth.settings.phone_pepper, "transition_reason", body.reason)
        }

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
