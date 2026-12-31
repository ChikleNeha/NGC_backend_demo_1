"""Work Order and Task Management (Extension E8 / addendum A6).

Tasks belong to a complaint and a department, have an owner (``assignee_staff_id``),
optional dependencies (``task_dependencies``) and an append-only hand-off history
(``task_transfers``). The caller commits; every write shares one transaction with
the complaint audit chain.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import keyed_hash, new_ulid
from app.db.models import (
    Complaint,
    Department,
    EscalationAssignment,
    Outbox,
    StaffDepartment,
    StaffUser,
    TaskDependency,
    TaskTemplate,
    TaskTransfer,
    WorkOrder,
)
from app.domain.audit import append_event
from app.domain.clock import business_now
from app.domain.masking import mask_text
from app.domain.notifications import (
    TOPIC_ADMIN_TASK_LOOP_SENIOR,
    TOPIC_TASK_LOOP_OWNER,
)

TASK_STATUSES = frozenset({"blocked", "ready", "in_progress", "done", "cancelled", "superseded"})
TERMINAL_STATUSES = frozenset({"done", "cancelled", "superseded"})
# Tasks in these states no longer block dependants or resolution.
SATISFIED_STATUSES = frozenset({"done", "cancelled", "superseded"})
GUARD_SATISFIED = SATISFIED_STATUSES
PROGRESS_STATUSES = frozenset({"in_progress", "done", "cancelled"})


class TaskValidationError(ValueError):
    """Invalid task input (unknown department/owner, bad dependency)."""


class TaskNotFoundError(LookupError):
    """Task or dependency does not exist or is out of scope."""


class TaskStateError(Exception):
    """The task is not in a state that allows this operation."""


@dataclass
class TransferOutcome:
    transfer: TaskTransfer
    task: WorkOrder
    blocked: bool
    senior_owner_staff_id: str | None = None


async def _active_staff(db: AsyncSession, staff_id: str) -> bool:
    active = await db.scalar(select(StaffUser.active).where(StaffUser.staff_id == staff_id))
    return active == 1


async def _officer_for_department(
    db: AsyncSession, department_id: str, default_assignee: str | None = None
) -> str | None:
    """Duty assignment level 0 if active, else the department's least busy officer."""
    assignment = await db.get(EscalationAssignment, (department_id, 0))
    if assignment is not None and await _active_staff(db, assignment.staff_id):
        return assignment.staff_id
    from app.domain.routing import pick_officer

    return await pick_officer(db, department_id, default_assignee)


async def _senior_owner(db: AsyncSession, department_id: str) -> tuple[str | None, bool]:
    """E7 level 2 for the department; fallback active staff. bool means alert admin."""
    assignment = await db.get(EscalationAssignment, (department_id, 2))
    if assignment is not None and await _active_staff(db, assignment.staff_id):
        return assignment.staff_id, False
    fallback = await db.scalar(
        select(StaffUser.staff_id)
        .join(StaffDepartment, StaffDepartment.staff_id == StaffUser.staff_id)
        .where(
            StaffDepartment.department_id == department_id,
            StaffUser.role.in_(["officer", "admin"]),
            StaffUser.active == 1,
        )
        .order_by(StaffUser.staff_id)
        .limit(1)
    )
    if fallback is None:
        fallback = await db.scalar(
            select(StaffUser.staff_id)
            .where(StaffUser.role.in_(["officer", "admin"]), StaffUser.active == 1)
            .order_by(StaffUser.staff_id)
            .limit(1)
        )
    return fallback, True


async def _complaint_tasks(db: AsyncSession, complaint_id: str) -> list[WorkOrder]:
    return list(
        await db.scalars(
            select(WorkOrder)
            .where(WorkOrder.complaint_id == complaint_id)
            .order_by(WorkOrder.created_at, WorkOrder.id)
        )
    )


async def _matching_templates(
    db: AsyncSession, category_id: str | None, department_id: str | None
) -> list[TaskTemplate]:
    templates: list[TaskTemplate] = []
    if category_id is not None:
        templates = list(
            await db.scalars(
                select(TaskTemplate)
                .where(TaskTemplate.category_id == category_id)
                .order_by(TaskTemplate.template_id)
            )
        )
    if not templates and department_id is not None:
        templates = list(
            await db.scalars(
                select(TaskTemplate)
                .where(
                    TaskTemplate.category_id.is_(None),
                    TaskTemplate.department_id == department_id,
                )
                .order_by(TaskTemplate.template_id)
            )
        )
    return templates


async def _create_task_row(
    db: AsyncSession,
    *,
    complaint_id: str | None,
    title: str,
    task_key: str | None,
    department_id: str,
    assignee_staff_id: str | None,
    due_at: datetime | None,
    is_required: bool,
    policy_version_id: str | None,
    status: str,
    now: datetime,
    task_id: str | None = None,
) -> WorkOrder:
    wo = WorkOrder(
        id=task_id or new_ulid(),
        complaint_id=complaint_id,
        task_key=task_key,
        title=mask_text(title)[:500],
        due_at=due_at,
        is_required=is_required,
        loop_blocked=False,
        department_id=department_id,
        assignee_staff_id=assignee_staff_id,
        policy_version_id=policy_version_id,
        status=status,
        created_at=now,
    )
    db.add(wo)
    await db.flush()
    return wo


async def _audit_task(
    db: AsyncSession,
    wo: WorkOrder,
    *,
    action: str,
    actor_type: str,
    actor_id: str | None,
    detail: dict[str, Any] | None = None,
) -> None:
    if wo.complaint_id is None:
        return
    await append_event(
        db,
        complaint_id=wo.complaint_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        detail={
            "task_id": wo.id,
            "task_key": wo.task_key,
            "status": wo.status,
            **(detail or {}),
        },
    )


async def create_tasks_for_complaint(
    db: AsyncSession,
    complaint: Complaint,
    *,
    policy: Any | None = None,
    actor_type: str = "system",
    actor_id: str | None = None,
) -> list[WorkOrder]:
    """Create template tasks (or one default required task) for a complaint.

    Idempotent per complaint + template task_key. Dependencies are resolved within the
    same transaction and readiness (``blocked``/``ready``) is computed immediately.
    """
    if complaint.complaint_id is None:
        return []
    existing = await _complaint_tasks(db, complaint.complaint_id)
    by_key = {wo.task_key: wo for wo in existing if wo.task_key is not None}
    templates = await _matching_templates(db, complaint.category_id, complaint.department_id)
    now = await business_now(db)
    created: list[WorkOrder] = []

    if templates:
        default_assignee = policy.assignee if policy is not None else None
        for tpl in templates:
            if tpl.task_key in by_key:
                continue
            department_id = tpl.department_id
            if await db.get(Department, department_id) is None:
                if complaint.department_id is None:
                    continue
                department_id = complaint.department_id
            owner = await _officer_for_department(db, department_id, default_assignee)
            row = await _create_task_row(
                db,
                complaint_id=complaint.complaint_id,
                title=tpl.title,
                task_key=tpl.task_key,
                department_id=department_id,
                assignee_staff_id=owner,
                due_at=complaint.sla_due_at,
                is_required=bool(tpl.is_required),
                policy_version_id=complaint.policy_version_id,
                status="ready",
                now=now,
            )
            created.append(row)
            by_key[tpl.task_key] = row

        # Resolve template dependencies (task_key -> work_orders.id).
        for tpl in templates:
            task = by_key.get(tpl.task_key)
            if task is None:
                continue
            deps = tpl.depends_on if isinstance(tpl.depends_on, list) else []
            for dep_key in deps:
                dep = by_key.get(dep_key)
                if dep is None or dep.id == task.id:
                    continue
                if await db.get(TaskDependency, (task.id, dep.id)) is None:
                    db.add(TaskDependency(task_id=task.id, depends_on_task_id=dep.id))
        await db.flush()
        await recompute_readiness_for_complaint(db, complaint.complaint_id)
        for row in created:
            await _audit_task(
                db,
                row,
                action="task_created",
                actor_type=actor_type,
                actor_id=actor_id,
                detail={
                    "complaint_id": complaint.complaint_id,
                    "department_id": row.department_id,
                    "is_required": bool(row.is_required),
                },
            )
        return created

    # No template matched: one default required task for the routed department.
    if complaint.department_id is None:
        return []
    default_key = f"default:{complaint.department_id}"
    if default_key in by_key:
        return []
    owner = complaint.assigned_staff_id
    if owner is None or not await _active_staff(db, owner):
        owner = await _officer_for_department(
            db,
            complaint.department_id,
            policy.assignee if policy is not None else None,
        )
    row = await _create_task_row(
        db,
        complaint_id=complaint.complaint_id,
        title="Department task",
        task_key=default_key,
        department_id=complaint.department_id,
        assignee_staff_id=owner,
        due_at=complaint.sla_due_at,
        is_required=True,
        policy_version_id=complaint.policy_version_id,
        status="ready",
        now=now,
    )
    await _audit_task(
        db,
        row,
        action="task_created",
        actor_type=actor_type,
        actor_id=actor_id,
        detail={
            "complaint_id": complaint.complaint_id,
            "department_id": complaint.department_id,
            "default": True,
        },
    )
    return [row]


async def validate_dependencies(
    db: AsyncSession,
    *,
    complaint_id: str,
    task_id: str,
    depends_on_task_ids: list[str],
) -> list[str]:
    """Validate dependency tasks: same complaint, no self, no cycle (DFS)."""
    if len(set(depends_on_task_ids)) != len(depends_on_task_ids):
        raise TaskValidationError("Duplicate dependency task ids.")
    if task_id in depends_on_task_ids:
        raise TaskValidationError("A task cannot depend on itself.")
    for dep_id in depends_on_task_ids:
        dep = await db.get(WorkOrder, dep_id)
        if dep is None:
            raise TaskValidationError("Dependency task not found.")
        if dep.complaint_id != complaint_id:
            raise TaskValidationError("Dependency must belong to the same complaint.")

    tasks = await _complaint_tasks(db, complaint_id)
    task_ids = [wo.id for wo in tasks] + [task_id]
    graph: dict[str, set[str]] = {wo.id: set() for wo in tasks}
    graph.setdefault(task_id, set())
    if task_ids:
        rows = await db.execute(
            select(TaskDependency.task_id, TaskDependency.depends_on_task_id).where(
                TaskDependency.task_id.in_(task_ids)
            )
        )
        for child, parent in rows.all():
            graph.setdefault(child, set()).add(parent)
    graph[task_id] = set(depends_on_task_ids)

    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> None:
        if node in visiting:
            raise TaskValidationError("Dependency cycle.")
        if node in visited:
            return
        visiting.add(node)
        for parent in graph.get(node, ()):
            visit(parent)
        visiting.remove(node)
        visited.add(node)

    for node in list(graph):
        visit(node)
    return depends_on_task_ids


async def create_manual_task(
    db: AsyncSession,
    *,
    complaint: Complaint,
    title: str,
    department_id: str,
    owner_staff_id: str | None = None,
    due_at: datetime | None = None,
    depends_on_task_ids: list[str] | None = None,
    task_id: str | None = None,
    task_key: str | None = None,
    is_required: bool = True,
    actor_type: str = "officer",
    actor_id: str | None = None,
) -> WorkOrder:
    """Create one manual task with validated dependencies in the caller's transaction."""
    clean_title = title.strip()
    if not clean_title:
        raise TaskValidationError("A task title is required.")
    if await db.get(Department, department_id) is None:
        raise TaskValidationError("Unknown department.")
    if owner_staff_id is not None:
        owner = await db.get(StaffUser, owner_staff_id)
        if owner is None or owner.active != 1 or owner.role not in ("officer", "admin"):
            raise TaskValidationError("An active officer is required as owner.")
    new_id = task_id or new_ulid()
    if await db.get(WorkOrder, new_id) is not None:
        raise TaskValidationError("Task id already exists.")
    if complaint.complaint_id is None:
        raise TaskValidationError("A complaint is required for a manual task.")

    deps = list(depends_on_task_ids or [])
    await validate_dependencies(
        db, complaint_id=complaint.complaint_id, task_id=new_id, depends_on_task_ids=deps
    )
    status = "ready"
    for dep_id in deps:
        dep = await db.get(WorkOrder, dep_id)
        if dep is not None and dep.status not in SATISFIED_STATUSES:
            status = "blocked"
            break
    now = await business_now(db)
    if owner_staff_id is None:
        owner_staff_id = await _officer_for_department(db, department_id)
    wo = await _create_task_row(
        db,
        complaint_id=complaint.complaint_id,
        title=clean_title,
        task_key=task_key,
        department_id=department_id,
        assignee_staff_id=owner_staff_id,
        due_at=due_at if due_at is not None else complaint.sla_due_at,
        is_required=is_required,
        policy_version_id=complaint.policy_version_id,
        status=status,
        now=now,
        task_id=new_id,
    )
    for dep_id in deps:
        db.add(TaskDependency(task_id=new_id, depends_on_task_id=dep_id))
    await db.flush()
    await _audit_task(
        db,
        wo,
        action="task_created",
        actor_type=actor_type,
        actor_id=actor_id,
        detail={
            "complaint_id": complaint.complaint_id,
            "department_id": department_id,
            "is_required": is_required,
            "depends_on": deps,
        },
    )
    return wo


# Compatibility helper used by older call sites.
async def create_work_order(
    db: AsyncSession,
    *,
    title: str,
    task_key: str | None,
    due_at: datetime | None,
    is_required: bool,
    complaint_id: str | None = None,
    department_id: str,
    assignee_staff_id: str | None = None,
    policy_version_id: str | None = None,
    status: str = "ready",
) -> WorkOrder:
    now = await business_now(db)
    return await _create_task_row(
        db,
        complaint_id=complaint_id,
        title=title,
        task_key=task_key,
        department_id=department_id,
        assignee_staff_id=assignee_staff_id,
        due_at=due_at,
        is_required=is_required,
        policy_version_id=policy_version_id,
        status=status,
        now=now,
    )


async def _refresh_task_readiness(db: AsyncSession, task_id: str) -> None:
    wo = await db.get(WorkOrder, task_id)
    if wo is None or wo.status not in ("blocked", "ready"):
        return
    dep_ids = list(
        await db.scalars(
            select(TaskDependency.depends_on_task_id).where(TaskDependency.task_id == task_id)
        )
    )
    satisfied = True
    for dep_id in dep_ids:
        dep = await db.get(WorkOrder, dep_id)
        if dep is None or dep.status not in SATISFIED_STATUSES:
            satisfied = False
            break
    new_status = "ready" if satisfied else "blocked"
    if wo.status != new_status:
        wo.status = new_status


async def recompute_dependants(db: AsyncSession, task_id: str) -> None:
    dependants = list(
        await db.scalars(
            select(TaskDependency.task_id).where(TaskDependency.depends_on_task_id == task_id)
        )
    )
    for dependant_id in dependants:
        await _refresh_task_readiness(db, dependant_id)


async def recompute_readiness_for_complaint(db: AsyncSession, complaint_id: str) -> None:
    tasks = await _complaint_tasks(db, complaint_id)
    # Repeat to propagate through chains (A -> B -> C); task graphs are small.
    for _ in range(max(1, len(tasks))):
        for wo in tasks:
            if wo.status in ("blocked", "ready"):
                await _refresh_task_readiness(db, wo.id)
    await db.flush()


async def find_task(db: AsyncSession, identifier: str) -> WorkOrder | None:
    wo = await db.get(WorkOrder, identifier)
    if wo is not None:
        return wo
    return await db.scalar(
        select(WorkOrder)
        .where(WorkOrder.task_key == identifier)
        .order_by(WorkOrder.created_at, WorkOrder.id)
        .limit(1)
    )


async def update_task_progress(
    db: AsyncSession,
    *,
    task_id: str | None = None,
    task_key: str | None = None,
    status: str | None = None,
    note: str | None = None,
    actor_type: str = "officer",
    actor_id: str | None = None,
    phone_pepper: Any | None = None,
) -> WorkOrder:
    """Update progress/status and recompute dependants in the same transaction."""
    lookup = task_id or task_key
    if lookup is None:
        raise TaskNotFoundError("Task not found.")
    wo = await find_task(db, lookup)
    if wo is None:
        raise TaskNotFoundError("Task not found.")
    if status is not None and status not in PROGRESS_STATUSES:
        raise TaskValidationError("Status must be in_progress, done or cancelled.")
    clean_note = note.strip() if isinstance(note, str) and note.strip() else None
    if status is None and clean_note is None:
        raise TaskValidationError("Provide a status or a note.")

    current = wo.status
    if current in TERMINAL_STATUSES:
        raise TaskStateError("This task is already terminal.")
    if status == "in_progress" and current != "ready":
        raise TaskStateError("Only a ready task can be started.")
    if status == "done" and current not in ("ready", "in_progress"):
        raise TaskStateError("This task cannot be completed from its current state.")
    if status == "cancelled" and current not in ("blocked", "ready", "in_progress"):
        raise TaskStateError("This task cannot be cancelled from its current state.")

    now = await business_now(db)
    if status is not None:
        wo.status = status
    wo.last_progress_at = now

    detail: dict[str, Any] = {}
    if status is not None:
        detail["progress_status"] = status
    if clean_note is not None:
        masked = mask_text(clean_note)[:500]
        detail["note_masked"] = masked
        digest = (
            keyed_hash(phone_pepper, "task_progress_note", clean_note)
            if phone_pepper is not None
            else sha256(clean_note.encode()).hexdigest()
        )
        detail["note_hmac"] = digest
    await _audit_task(
        db,
        wo,
        action="task_progress",
        actor_type=actor_type,
        actor_id=actor_id,
        detail=detail,
    )
    if status in ("done", "cancelled"):
        if wo.complaint_id is not None:
            await recompute_readiness_for_complaint(db, wo.complaint_id)
        else:
            await recompute_dependants(db, wo.id)
    await db.flush()
    return wo


async def _previous_moved_transfer(
    db: AsyncSession, task_id: str, *, from_department_id: str | None = None
) -> TaskTransfer | None:
    query = select(TaskTransfer).where(
        TaskTransfer.task_id == task_id, TaskTransfer.outcome == "moved"
    )
    if from_department_id is not None:
        query = query.where(TaskTransfer.from_department_id == from_department_id)
    return await db.scalar(
        query.order_by(TaskTransfer.created_at.desc(), TaskTransfer.transfer_id.desc()).limit(1)
    )


def _reason_hash(reason: str | None, phone_pepper: Any | None) -> str | None:
    if not reason or not reason.strip():
        return None
    if phone_pepper is not None:
        return keyed_hash(phone_pepper, "task_transfer_reason", reason)
    return sha256(reason.encode()).hexdigest()


async def transfer_task(
    db: AsyncSession,
    *,
    task_id: str,
    to_department_id: str,
    to_staff_id: str | None = None,
    reason: str | None = None,
    reason_hash: str | None = None,
    actor_type: str = "officer",
    actor_id: str | None = None,
    phone_pepper: Any | None = None,
) -> TransferOutcome:
    """Move or block a task transfer using the A6 loop rule."""
    wo = await find_task(db, task_id)
    if wo is None:
        raise TaskNotFoundError("Task not found.")
    if await db.get(Department, to_department_id) is None:
        raise TaskValidationError("Unknown target department.")
    if to_staff_id is not None:
        target_staff = await db.get(StaffUser, to_staff_id)
        if (
            target_staff is None
            or target_staff.active != 1
            or target_staff.role not in ("officer", "admin")
        ):
            raise TaskValidationError("An active officer is required as target owner.")
    if wo.status in TERMINAL_STATUSES:
        raise TaskStateError("A terminal task cannot be transferred.")

    now = await business_now(db)
    digest = reason_hash if reason_hash is not None else _reason_hash(reason, phone_pepper)
    prior_from_target = await _previous_moved_transfer(
        db, wo.id, from_department_id=to_department_id
    )
    no_progress_since_leaving = prior_from_target is not None and (
        wo.last_progress_at is None or wo.last_progress_at <= prior_from_target.created_at
    )
    previous_transfer = await _previous_moved_transfer(db, wo.id)
    progress_baseline = (
        previous_transfer.created_at if previous_transfer is not None else wo.created_at
    )
    progress_since_last = bool(
        wo.last_progress_at is not None and wo.last_progress_at > progress_baseline
    )

    if no_progress_since_leaving:
        senior, missing_assignment = await _senior_owner(db, wo.department_id)
        old_owner = wo.assignee_staff_id
        wo.loop_blocked = True
        if senior is not None:
            wo.assignee_staff_id = senior
        transfer = TaskTransfer(
            transfer_id=new_ulid(),
            task_id=wo.id,
            from_department_id=wo.department_id,
            to_department_id=to_department_id,
            from_staff_id=old_owner,
            to_staff_id=senior or to_staff_id or old_owner,
            outcome="blocked",
            reason_hash=digest,
            progress_since_last=progress_since_last,
            created_at=now,
        )
        db.add(transfer)
        await db.flush()
        if missing_assignment:
            db.add(
                Outbox(
                    id=new_ulid(),
                    topic=TOPIC_ADMIN_TASK_LOOP_SENIOR,
                    payload={
                        "complaint_id": wo.complaint_id or "",
                        "task_id": wo.id,
                        "department_id": wo.department_id,
                    },
                )
            )
        if senior is not None:
            db.add(
                Outbox(
                    id=new_ulid(),
                    topic=TOPIC_TASK_LOOP_OWNER,
                    payload={
                        "complaint_id": wo.complaint_id or "",
                        "task_id": wo.id,
                        "owner_staff_id": senior,
                        "department_id": wo.department_id,
                    },
                )
            )
        await _audit_task(
            db,
            wo,
            action="task_transferred",
            actor_type=actor_type,
            actor_id=actor_id,
            detail={
                "outcome": "blocked",
                "loop_blocked": True,
                "from_department_id": transfer.from_department_id,
                "to_department_id": transfer.to_department_id,
                "from_staff_id": old_owner,
                "to_staff_id": wo.assignee_staff_id,
                "senior_owner_staff_id": senior,
                "assignment_missing": missing_assignment,
                "reason_hash": digest,
                "progress_since_last": progress_since_last,
            },
        )
        await db.flush()
        return TransferOutcome(
            transfer=transfer, task=wo, blocked=True, senior_owner_staff_id=senior
        )

    old_department = wo.department_id
    old_owner = wo.assignee_staff_id
    new_owner = to_staff_id or await _officer_for_department(db, to_department_id)
    wo.department_id = to_department_id
    wo.assignee_staff_id = new_owner
    wo.loop_blocked = False
    transfer = TaskTransfer(
        transfer_id=new_ulid(),
        task_id=wo.id,
        from_department_id=old_department,
        to_department_id=to_department_id,
        from_staff_id=old_owner,
        to_staff_id=new_owner,
        outcome="moved",
        reason_hash=digest,
        progress_since_last=progress_since_last,
        created_at=now,
    )
    db.add(transfer)
    await db.flush()
    await _audit_task(
        db,
        wo,
        action="task_transferred",
        actor_type=actor_type,
        actor_id=actor_id,
        detail={
            "outcome": "moved",
            "loop_blocked": False,
            "from_department_id": old_department,
            "to_department_id": to_department_id,
            "from_staff_id": old_owner,
            "to_staff_id": new_owner,
            "reason_hash": digest,
            "progress_since_last": progress_since_last,
        },
    )
    await db.flush()
    return TransferOutcome(transfer=transfer, task=wo, blocked=False)


# Older name kept for compatibility.
async def schedule_task_transfer(
    db: AsyncSession,
    *,
    task_key: str,
    to_department_id: str,
    to_staff_id: str | None,
    reason: str | None = None,
    actor_type: str = "officer",
    actor_id: str | None = None,
    phone_pepper: Any | None = None,
) -> TaskTransfer | None:
    outcome = await transfer_task(
        db,
        task_id=task_key,
        to_department_id=to_department_id,
        to_staff_id=to_staff_id,
        reason=reason,
        actor_type=actor_type,
        actor_id=actor_id,
        phone_pepper=phone_pepper,
    )
    return None if outcome.blocked else outcome.transfer


async def open_required_tasks(db: AsyncSession, complaint_id: str) -> list[WorkOrder]:
    return list(
        await db.scalars(
            select(WorkOrder)
            .where(
                WorkOrder.complaint_id == complaint_id,
                WorkOrder.is_required.is_(True),
                WorkOrder.status.not_in(list(GUARD_SATISFIED)),
            )
            .order_by(WorkOrder.id)
        )
    )


async def check_resolution_guard(
    db: AsyncSession,
    *,
    complaint_id: str | None = None,
    staff_id: str | None = None,
) -> bool:
    """True when no required task blocks resolution; False otherwise."""
    complaint_ids: list[str] = []
    if complaint_id is not None:
        complaint_ids = [complaint_id]
    elif staff_id is not None:
        rows = await db.scalars(
            select(WorkOrder.complaint_id)
            .where(
                WorkOrder.assignee_staff_id == staff_id,
                WorkOrder.complaint_id.is_not(None),
            )
            .distinct()
        )
        complaint_ids = [row for row in rows if row is not None]
    for cid in complaint_ids:
        if await open_required_tasks(db, cid):
            return False
    return True


def transfer_view(transfer: TaskTransfer) -> dict[str, Any]:
    return {
        "transfer_id": transfer.transfer_id,
        "task_id": transfer.task_id,
        "from_department_id": transfer.from_department_id,
        "from_dept": transfer.from_department_id,
        "to_department_id": transfer.to_department_id,
        "to_dept": transfer.to_department_id,
        "from_staff_id": transfer.from_staff_id,
        "from_staff": transfer.from_staff_id,
        "to_staff_id": transfer.to_staff_id,
        "to_staff": transfer.to_staff_id,
        "outcome": transfer.outcome,
        "reason_hash": transfer.reason_hash,
        "progress_since_last": bool(transfer.progress_since_last),
        "created_at": transfer.created_at,
    }


async def _task_views(db: AsyncSession, tasks: list[WorkOrder]) -> list[dict[str, Any]]:
    if not tasks:
        return []
    task_ids = [wo.id for wo in tasks]
    by_complaint = {wo.complaint_id for wo in tasks}
    all_tasks: dict[str, WorkOrder] = {wo.id: wo for wo in tasks}
    for cid in by_complaint:
        if cid is None:
            continue
        for wo in await _complaint_tasks(db, cid):
            all_tasks[wo.id] = wo
    dep_rows = await db.execute(
        select(TaskDependency.task_id, TaskDependency.depends_on_task_id).where(
            TaskDependency.task_id.in_(task_ids)
        )
    )
    deps: dict[str, list[str]] = {tid: [] for tid in task_ids}
    for child, parent in dep_rows.all():
        deps.setdefault(child, []).append(parent)
    transfer_rows = list(
        await db.scalars(
            select(TaskTransfer)
            .where(TaskTransfer.task_id.in_(task_ids))
            .order_by(TaskTransfer.created_at, TaskTransfer.transfer_id)
        )
    )
    transfers: dict[str, list[TaskTransfer]] = {tid: [] for tid in task_ids}
    for row in transfer_rows:
        transfers.setdefault(row.task_id, []).append(row)

    views: list[dict[str, Any]] = []
    for wo in tasks:
        dep_ids = sorted(deps.get(wo.id, []))
        blockers = [
            dep_id
            for dep_id in dep_ids
            if dep_id not in all_tasks or all_tasks[dep_id].status not in SATISFIED_STATUSES
        ]
        computed = wo.status
        if wo.status in ("blocked", "ready"):
            computed = "blocked" if blockers else "ready"
        views.append(
            {
                "task_id": wo.id,
                "id": wo.id,
                "complaint_id": wo.complaint_id,
                "task_key": wo.task_key,
                "title": mask_text(wo.title)[:500] if wo.title else None,
                "status": computed,
                "stored_status": wo.status,
                "department_id": wo.department_id,
                "owner_staff_id": wo.assignee_staff_id,
                "assignee_staff_id": wo.assignee_staff_id,
                "owner": wo.assignee_staff_id,
                "due_at": wo.due_at,
                "last_progress_at": wo.last_progress_at,
                "is_required": bool(wo.is_required),
                "loop_blocked": bool(wo.loop_blocked),
                "depends_on": dep_ids,
                "depends_on_task_ids": dep_ids,
                "blockers": blockers,
                "blocked_by": blockers,
                "transfers": [transfer_view(t) for t in transfers.get(wo.id, [])],
            }
        )
    return views


async def list_tasks_for_complaint(db: AsyncSession, *, complaint_id: str) -> list[dict[str, Any]]:
    tasks = await _complaint_tasks(db, complaint_id)
    return await _task_views(db, tasks)


async def task_view_for(db: AsyncSession, wo: WorkOrder) -> dict[str, Any]:
    views = await _task_views(db, [wo])
    return views[0]
