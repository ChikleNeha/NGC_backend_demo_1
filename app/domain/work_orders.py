"""Work Order and Task Management (Extension E8 / addendum A6).

Provides domain functions for creating, progressing, and transferring tasks
tied to complaints. Also includes the resolution guard that blocks complaint
transition to ``resolved_pending_confirmation`` when required tasks are not
done/cancelled.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    TaskDependency,
    TaskTransfer,
    WorkOrder,
)


async def create_work_order(
    db: AsyncSession,
    *,
    title: str,
    task_key: str,
    due_at: datetime | None,
    is_required: bool,
    complaint_id: str | None = None,
    department_id: str | None = None,
    assignee_staff_id: str | None = None,
    policy_version_id: str | None = None,
    status: str = "open",
) -> WorkOrder:
    """Create a new work order tied to a complaint (or stand-alone)."""
    wo = WorkOrder(
        id=task_key,  # reuse task_key as id for simplicity
        title=title,
        task_key=task_key,
        due_at=due_at,
        is_required=is_required,
        complaint_id=complaint_id,
        department_id=department_id,
        assignee_staff_id=assignee_staff_id,
        policy_version_id=policy_version_id,
        status=status,
        created_at=datetime.now(UTC),
    )
    db.add(wo)
    await db.flush()
    return wo


async def list_tasks_for_complaint(
    db: AsyncSession,
    *,
    complaint_id: str,
) -> list[dict[str, Any]]:
    """List tasks with dependencies, status, owner, due date for a complaint."""
    # Join work_orders with task_dependencies and task_transfers
    wo_rows = (
        (
            await db.execute(
                select(WorkOrder)
                .where(WorkOrder.complaint_id == complaint_id)
                .order_by(WorkOrder.task_key)
            )
        )
        .scalars()
        .all()
    )

    result = []
    for wo in wo_rows:
        deps = (
            (
                await db.execute(
                    select(TaskDependency.depends_on_task_id).where(
                        TaskDependency.task_id == wo.task_key
                    )
                )
            )
            .scalars()
            .all()
        )
        transfers = (
            (
                await db.execute(
                    select(TaskTransfer)
                    .where(TaskTransfer.task_id == wo.task_key)
                    .order_by(TaskTransfer.created_at.desc())
                )
            )
            .scalars()
            .all()
        )

        result.append(
            {
                "task_key": wo.task_key,
                "title": wo.title,
                "status": wo.status,
                "due_at": wo.due_at,
                "last_progress_at": wo.last_progress_at,
                "is_required": wo.is_required,
                "depends_on": [d for d in deps],
                "owner": wo.assignee_staff_id,
                "transfers": [
                    {
                        "outcome": t.outcome,
                        "from_dept": t.from_dept,
                        "to_dept": t.to_department_id,
                        "from_staff": t.from_staff,
                        "to_staff": t.to_staff_id,
                        "reason_hash": t.reason_hash,
                        "progress_since_last": t.progress_since_last,
                        "created_at": t.created_at,
                    }
                    for t in transfers
                ],
            }
        )

    return result


async def update_task_progress(
    db: AsyncSession,
    *,
    task_key: str,
    status: str | None = None,
    note: str | None = None,
) -> WorkOrder:
    """Update a task's progress status and recompute dependants."""
    wo = await db.get(WorkOrder, task_key)
    if wo is None:
        raise ValueError(f"Work order/task {task_key} not found")

    if status is not None:
        wo.status = status
    wo.last_progress_at = datetime.now(UTC)
    await db.flush()

    # Recompute dependants: if this task is done, unblock dependents
    if status == "done":
        dep_rows = (
            (
                await db.execute(
                    select(TaskDependency.depends_on_task_id).where(
                        TaskDependency.task_id == task_key
                    )
                )
            )
            .scalars()
            .all()
        )
        for dep_task_key in dep_rows:
            await _unblock_if_all_done(db, dep_task_key)

    return wo


async def _unblock_if_all_done(db: AsyncSession, task_key: str) -> None:
    """If all prerequisites of a task are done, unblock it."""
    wo = await db.get(WorkOrder, task_key)
    if wo is None:
        return

    # Gather this task's prerequisites
    deps = (
        (
            await db.execute(
                select(TaskDependency.depends_on_task_id).where(TaskDependency.task_id == task_key)
            )
        )
        .scalars()
        .all()
    )

    # If no incoming dependencies, or all are done, unblock
    if not deps:
        # No prerequisites - already unblocked
        return

    # Check all prerequisite tasks
    all_prereq_met = True
    for prereq_id in deps:
        prereq_wo = await db.get(WorkOrder, prereq_id)
        if prereq_wo is None or prereq_wo.status != "done":
            all_prereq_met = False
            break

    if all_prereq_met and wo.status != "in_progress":
        wo.status = "in_progress"
        await db.flush()


async def schedule_task_transfer(
    db: AsyncSession,
    *,
    task_key: str,
    to_department_id: str,
    to_staff_id: str | None,
    reason: str | None = None,
) -> TaskTransfer | None:
    """Transfer a task to another department/staff.

    Returns None if the transfer creates a loop (task_loop_blocked).
    """
    from app.domain.work_orders import _has_transfer_loop

    # Check for loop: if the target already has a transfer chain back to this task
    if await _has_transfer_loop(db, task_key, to_department_id, to_staff_id):
        return None  # caller will raise 409 task_loop_blocked

    wo = await db.get(WorkOrder, task_key)
    from_dept = wo.department_id if wo is not None else ""
    from_staff = wo.assignee_staff_id if wo is not None else ""

    transfer_id = f"transfer-{task_key}-{datetime.now(UTC).timestamp()}"
    now = datetime.now(UTC)

    transfer = TaskTransfer(
        transfer_id=transfer_id,
        task_id=task_key,
        from_dept=from_dept,
        to_department_id=to_department_id,
        from_staff=from_staff or None,
        to_staff_id=to_staff_id,
        reason_hash=str(hash(reason) % (2**31)) if reason else None,
        progress_since_last="",  # will be filled in on progress update
        created_at=now,
    )
    db.add(transfer)
    await db.flush()
    return transfer


async def _has_transfer_loop(
    db: AsyncSession,
    task_key: str,
    to_department_id: str,
    to_staff_id: str | None,
) -> bool:
    """Check if transferring task_key to dept/staff creates a cycle."""
    # Fetch all transfers for this task and trace back
    transfers = (
        (await db.execute(select(TaskTransfer).where(TaskTransfer.task_id == task_key)))
        .scalars()
        .all()
    )

    # Build a simple graph: if any existing transfer's to_dept/staff matches
    # the new target and the chain leads back, it's a loop.
    for t in transfers:
        if t.to_department_id == to_department_id:
            if to_staff_id is None and t.to_staff_id is None:
                return True
            if to_staff_id is not None and t.to_staff_id == to_staff_id:
                return True
    return False


async def check_resolution_guard(
    db: AsyncSession,
    *,
    staff_id: str,
) -> bool:
    """Return True if the resolution guard allows transition to resolved_pending_confirmation.

    Raises 409 if any required task associated with the complaint is not
    done/cancelled.
    """
    # Find the complaint(s) associated with the staff member's current work
    wo_rows = (
        await db.execute(
            select(WorkOrder.complaint_id, WorkOrder.is_required).where(
                WorkOrder.assignee_staff_id == staff_id,
                WorkOrder.is_required.is_(True),
            )
        )
    ).all()

    for complaint_id, _is_required in wo_rows:
        # Check status of all work orders for this complaint
        all_wos = (
            (
                await db.execute(
                    select(WorkOrder.status).where(WorkOrder.complaint_id == complaint_id)
                )
            )
            .scalars()
            .all()
        )

        for status_val in all_wos:
            if status_val not in ("done", "cancelled"):
                # Required task not done/cancelled -> refuse
                return False

    return True
