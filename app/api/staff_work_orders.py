"""Staff work order and task management API (Extension E8 / addendum A6).

6 new endpoints:
1. GET   /v1/staff/complaints/{complaint_id}/tasks
2. POST  /v1/staff/complaints/{complaint_id}/tasks
3. POST  /v1/staff/tasks/{task_id}/progress
4. POST  /v1/staff/tasks/{task_id}/transfer
5. POST  /v1/staff/complaints/{complaint_id}/tasks  (create manual task)
6. POST  /v1/staff/tasks/{task_id}/progress
   POST  /v1/staff/tasks/{task_id}/transfer
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import TaskDependency
from app.db.session import create_session_factory
from app.domain.work_orders import (
    create_work_order,
    list_tasks_for_complaint,
    schedule_task_transfer,
    update_task_progress,
)

router = APIRouter(prefix="/v1/staff", tags=["staff-work-orders"])


async def get_db_request(request: Request) -> AsyncIterator[AsyncSession]:
    async with create_session_factory(request.app.state.engine)() as db:
        yield db


Db = Annotated[AsyncSession, Depends(get_db_request)]


@router.get("/complaints/{complaint_id}/tasks", response_model=list[dict[str, Any]])
async def list_complaint_tasks(
    complaint_id: str,
    db: Db,
) -> list[dict[str, Any]]:
    """List tasks with dependencies, status, owner, due date for a complaint."""
    return await list_tasks_for_complaint(db, complaint_id=complaint_id)


@router.post("/complaints/{complaint_id}/tasks", response_model=dict[str, Any])
async def create_manual_task(
    complaint_id: str,
    *,
    title: str,
    department_id: str,
    owner_staff_id: str | None = None,
    due_at: str | None = None,
    depends_on_task_ids: list[str] | None = None,
    db: Db,
) -> dict[str, Any]:
    """Create a manual task for a complaint."""
    # Parse due_at if provided
    due_at_dt = None
    if due_at:
        try:
            due_at_dt = datetime.fromisoformat(due_at)
            if due_at_dt.tzinfo is None:
                due_at_dt = due_at_dt.replace(tzinfo=UTC)
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=400,
                detail="Invalid due_at format, expected ISO 8601",
            ) from None

    wo = await create_work_order(
        db,
        title=title,
        task_key=f"task-{uuid4().hex[:12]}",
        due_at=due_at_dt,
        is_required=True,
        complaint_id=complaint_id,
        department_id=department_id,
        assignee_staff_id=owner_staff_id,
        status="open",
    )

    # Set up dependencies if provided
    if depends_on_task_ids:
        for dep_id in depends_on_task_ids:
            dep = TaskDependency(
                task_id=wo.task_key,
                depends_on_task_id=dep_id,
            )
            db.add(dep)

    await db.flush()
    return {
        "task_key": wo.task_key,
        "title": wo.title,
        "status": wo.status,
        "due_at": wo.due_at,
        "is_required": wo.is_required,
    }


@router.post("/tasks/{task_id}/progress", response_model=dict[str, Any])
async def task_progress(
    task_id: str,
    *,
    status: str | None = None,
    note: str | None = None,
    db: Db,
) -> dict[str, Any]:
    """Update a task's progress status and recompute dependants."""
    wo = await update_task_progress(db, task_key=task_id, status=status, note=note)
    return {
        "task_key": wo.task_key,
        "status": wo.status,
        "last_progress_at": wo.last_progress_at,
    }


@router.post("/tasks/{task_id}/transfer", response_model=dict[str, Any])
async def task_transfer(
    task_id: str,
    *,
    to_department_id: str,
    to_staff_id: str | None = None,
    reason: str | None = None,
    db: Db,
) -> dict[str, Any]:
    """Transfer a task to another department/staff.

    Returns 409 task_loop_blocked when loop rule fires.
    """
    transferred = await schedule_task_transfer(
        db,
        task_key=task_id,
        to_department_id=to_department_id,
        to_staff_id=to_staff_id,
        reason=reason,
    )
    if transferred is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="task_loop_blocked: transfer would create a seniority loop",
        )
    return {
        "transfer_id": transferred.transfer_id,
        "task_id": transferred.task_id,
        "from_dept": transferred.from_dept,
        "to_dept": transferred.to_department_id,
        "from_staff": transferred.from_staff,
        "to_staff": transferred.to_staff_id,
        "outcome": transferred.outcome,
        "reason_hash": transferred.reason_hash,
        "progress_since_last": transferred.progress_since_last,
        "created_at": transferred.created_at,
    }
