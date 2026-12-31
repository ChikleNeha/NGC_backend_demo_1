"""Department and officer routing (spec 14.7). The caller commits."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import new_ulid
from app.db.models import (
    Category,
    Complaint,
    Department,
    Outbox,
    Promise,
    ReviewItem,
    StaffDepartment,
    StaffUser,
)
from app.domain.audit import append_event
from app.domain.policy import EffectivePolicy
from app.domain.promises import create_promises, settle_promise
from app.domain.sensitivity import CARRIED_KEY, Flags, Screening
from app.domain.state_machine import Actor, Status, validate_transition


async def change_status(
    db: AsyncSession,
    complaint: Complaint,
    target: Status,
    actor: Actor,
    *,
    actor_id: str | None = None,
    policy_rule: str | None = None,
    reason: str | None = None,
    detail: Mapping[str, str | int | bool | None] | None = None,
    actor_type: str | None = None,
) -> None:
    """Validate against the guard table, then update the row and append the event.

    `reason` is only checked against the guard table, never stored: callers pass a
    keyed hash in `detail` instead. `actor_type` records the real role in the audit log.
    """
    validate_transition(
        Status(complaint.status),
        target,
        actor,
        sensitive=bool(complaint.sensitive),
        reason=reason,
    )
    previous = complaint.status
    complaint.status = target.value
    complaint.status_changed_at = datetime.now(UTC)
    await append_event(
        db,
        complaint_id=complaint.complaint_id,
        actor_type=actor_type or actor.value,
        actor_id=actor_id,
        action="status_changed",
        from_status=previous,
        to_status=target.value,
        detail=detail,
        policy_rule=policy_rule,
    )
    from app.domain.risk import recompute_risk

    # Ext5: reply reminders live exactly while awaiting citizen confirmation.
    if target is Status.RESOLVED_PENDING_CONFIRMATION and previous != target.value:
        from app.domain.silent import schedule_reply_reminders

        await schedule_reply_reminders(db, complaint)
    elif (
        previous == Status.RESOLVED_PENDING_CONFIRMATION.value
        and target is not Status.RESOLVED_PENDING_CONFIRMATION
    ):
        from app.domain.silent import cancel_reply_reminders

        await cancel_reply_reminders(db, complaint.complaint_id)
    await recompute_risk(db, complaint)


async def pick_officer(
    db: AsyncSession, department_id: str, default_assignee: str | None
) -> str | None:
    """The category's duty officer if active, else whoever has the fewest open cases."""
    is_default = func.coalesce(StaffUser.name == (default_assignee or ""), False)
    query = (
        select(StaffUser.staff_id)
        .join(StaffDepartment, StaffDepartment.staff_id == StaffUser.staff_id)
        .outerjoin(
            Complaint,
            (Complaint.assigned_staff_id == StaffUser.staff_id)
            & Complaint.status.not_in(["closed", "rejected"]),
        )
        .where(
            StaffDepartment.department_id == department_id,
            StaffUser.role == "officer",
            StaffUser.active == 1,
        )
        .group_by(StaffUser.staff_id)
        .order_by(is_default.desc(), func.count(Complaint.complaint_id), StaffUser.staff_id)
        .limit(1)
    )
    return await db.scalar(query)


async def _has_triage_officer(db: AsyncSession) -> bool:
    query = select(StaffUser.staff_id).where(
        StaffUser.is_triage.is_(True), StaffUser.role == "officer", StaffUser.active == 1
    )
    return await db.scalar(query.limit(1)) is not None


async def _settle_assignment(db: AsyncSession, complaint_id: str) -> None:
    """Kept if assigned in time, broken if late."""
    promise = await db.scalar(
        select(Promise).where(
            Promise.complaint_id == complaint_id,
            Promise.kind == "assignment",
            Promise.status == "pending",
        )
    )
    if promise:
        kept = datetime.now(UTC) <= promise.due_at
        await settle_promise(db, promise.promise_id, kept=kept)


async def assign(
    db: AsyncSession,
    complaint: Complaint,
    category: Category | None,
    actor: Actor,
    *,
    actor_id: str | None = None,
    previous_department_id: str | None = None,
    policy: EffectivePolicy | None = None,
) -> None:
    """Spec 14.7. With no officer, the status stays and an admin is alerted."""
    if policy is not None:
        department_id = policy.department_id
        sla_days = policy.sla_days
        default_assignee = policy.assignee
    else:
        if category is None:
            raise LookupError("Category is required without an effective policy")
        department_id = category.responsible_department_id
        sla_days = category.sla_days
        default_assignee = category.default_assignee
    ids = {"complaint_id": complaint.complaint_id, "department_id": department_id}
    await create_promises(
        db,
        complaint_id=complaint.complaint_id,
        language=complaint.language,
        filed_at=complaint.filed_at,
        sla_days=sla_days,
    )
    if previous_department_id not in (None, department_id):
        await append_event(
            db,
            complaint_id=complaint.complaint_id,
            actor_type=actor.value,
            actor_id=actor_id,
            action="department_changed",
            detail={"from": previous_department_id, "to": department_id},
        )
        db.add(Outbox(id=new_ulid(), topic="department.reassigned", payload=ids))

    staff_id = await pick_officer(db, department_id, default_assignee)
    if staff_id is None:
        db.add(Outbox(id=new_ulid(), topic="admin_alert.no_officer", payload=ids))
        await db.flush()
        return

    complaint.department_id = department_id
    complaint.assigned_staff_id = staff_id
    await change_status(db, complaint, Status.ASSIGNED, actor, actor_id=actor_id)
    await _settle_assignment(db, complaint.complaint_id)
    from app.domain.work_orders import create_tasks_for_complaint

    await create_tasks_for_complaint(
        db,
        complaint,
        policy=policy,
        actor_type=actor.value,
        actor_id=actor_id,
    )
    department = await db.get(Department, department_id)
    payload = ids | {
        "status": complaint.status,
        "webhook_id": department.webhook_id if department is not None else None,
    }
    db.add(Outbox(id=new_ulid(), topic="webhook.department", payload=payload))
    await db.flush()


async def route(
    db: AsyncSession,
    complaint: Complaint,
    screening: Screening,
    carried: Flags,
    *,
    policy: EffectivePolicy | None = None,
) -> None:
    """Called once at submit: to review, or to an officer."""
    await db.flush()  # loads filed_at for a new complaint
    category = None
    if complaint.category_id:
        category = await db.get(Category, complaint.category_id)
    if policy is not None:
        complaint.department_id = policy.department_id
        complaint.sla_due_at = policy.due_date(complaint.filed_at)
        complaint.sensitive = int(
            bool(complaint.sensitive) or screening.flags.sensitive or policy.sensitive
        )
        complaint.identity_hidden = int(
            bool(complaint.identity_hidden)
            or screening.flags.identity_hiding
            or policy.identity_hiding
        )
    else:
        complaint.department_id = category.responsible_department_id if category else None
        if category is not None:
            complaint.sla_due_at = complaint.filed_at + timedelta(days=category.sla_days)
        complaint.sensitive = int(bool(complaint.sensitive) or screening.flags.sensitive)
        complaint.identity_hidden = int(
            bool(complaint.identity_hidden) or screening.flags.identity_hiding
        )
    has_category = category is not None or policy is not None
    policy_review = bool(policy is not None and policy.require_review)
    # Every complaint gets the assignment promise, review ones included.
    await create_promises(
        db,
        complaint_id=complaint.complaint_id,
        language=complaint.language,
        filed_at=complaint.filed_at,
    )

    if screening.review_rule or policy_review or not has_category:
        rule = (
            screening.review_rule
            or ("policy_require_review" if policy_review else None)
            or "no_category"
        )
        db.add(
            ReviewItem(
                review_id=new_ulid(),
                complaint_id=complaint.complaint_id,
                rule=rule,
                suggestion_json={CARRIED_KEY: carried.to_json()},
            )
        )
        await change_status(
            db, complaint, Status.FLAGGED_FOR_REVIEW, Actor.SYSTEM, policy_rule=rule
        )
        if not has_category and not await _has_triage_officer(db):
            db.add(
                Outbox(
                    id=new_ulid(),
                    topic="admin_alert.no_triage_officer",
                    payload={"complaint_id": complaint.complaint_id},
                )
            )
            # Reveal permission doesn't exist yet, so no triage officer can read a sealed item.
        if not has_category and screening.flags.sealed:
            db.add(
                Outbox(
                    id=new_ulid(),
                    topic="admin_alert.no_triage_reveal",
                    payload={"complaint_id": complaint.complaint_id},
                )
            )
        await db.flush()
        return

    await change_status(db, complaint, Status.TRIAGED, Actor.SYSTEM)
    await assign(db, complaint, category, Actor.SYSTEM, policy=policy)
