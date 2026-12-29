"""Department and officer routing (spec 14.7). The caller commits."""

from collections.abc import Mapping
from datetime import UTC, datetime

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
    WorkOrder,
)
from app.domain.audit import append_event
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
    category: Category,
    actor: Actor,
    *,
    actor_id: str | None = None,
    previous_department_id: str | None = None,
) -> None:
    """Spec 14.7. With no officer, the status stays and an admin is alerted."""
    department_id = category.responsible_department_id
    ids = {"complaint_id": complaint.complaint_id, "department_id": department_id}
    await create_promises(
        db,
        complaint_id=complaint.complaint_id,
        language=complaint.language,
        filed_at=complaint.filed_at,
        sla_days=category.sla_days,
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

    staff_id = await pick_officer(db, department_id, category.default_assignee)
    if staff_id is None:
        db.add(Outbox(id=new_ulid(), topic="admin_alert.no_officer", payload=ids))
        await db.flush()
        return

    complaint.assigned_staff_id = staff_id
    await change_status(db, complaint, Status.ASSIGNED, actor, actor_id=actor_id)
    await _settle_assignment(db, complaint.complaint_id)
    db.add(
        WorkOrder(
            id=new_ulid(),
            complaint_id=complaint.complaint_id,
            department_id=department_id,
            assignee_staff_id=staff_id,
        )
    )
    department = await db.get_one(Department, department_id)
    payload = ids | {"status": complaint.status, "webhook_id": department.webhook_id}
    db.add(Outbox(id=new_ulid(), topic="webhook.department", payload=payload))
    await db.flush()


async def route(
    db: AsyncSession, complaint: Complaint, screening: Screening, carried: Flags
) -> None:
    """Called once at submit: to review, or to an officer."""
    await db.flush()  # loads filed_at for a new complaint
    category = None
    if complaint.category_id:
        category = await db.get(Category, complaint.category_id)
    complaint.department_id = category.responsible_department_id if category else None
    complaint.sensitive = int(screening.flags.sensitive)
    complaint.identity_hidden = int(screening.flags.identity_hiding)
    # Every complaint gets the assignment promise, review ones included.
    await create_promises(
        db,
        complaint_id=complaint.complaint_id,
        language=complaint.language,
        filed_at=complaint.filed_at,
    )

    if screening.review_rule or category is None:
        rule = screening.review_rule or "no_category"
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
        if category is None and not await _has_triage_officer(db):
            db.add(
                Outbox(
                    id=new_ulid(),
                    topic="admin_alert.no_triage_officer",
                    payload={"complaint_id": complaint.complaint_id},
                )
            )
            # Reveal permission doesn't exist yet, so no triage officer can read a sealed item.
        if category is None and screening.flags.sealed:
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
    await assign(db, complaint, category, Actor.SYSTEM)
