"""Staff work order and task management API (Extension E8 / addendum A6).

Endpoints:
- GET  /v1/staff/complaints/{complaint_id}/tasks
- POST /v1/staff/complaints/{complaint_id}/tasks
- POST /v1/staff/tasks/{task_id}/progress
- POST /v1/staff/tasks/{task_id}/transfer

Only officers and admins may use these endpoints. Officers are limited to their own
departments and to tasks they own; unrelated departments get 404.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import ConfigDict, Field, StringConstraints
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import Body, no_store
from app.api.deps import Auth, CurrentPrincipal
from app.api.errors import AppError, ErrorCode
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.sessions import Principal
from app.db.models import Complaint, WorkOrder
from app.domain.work_orders import (
    TaskNotFoundError,
    TaskStateError,
    TaskValidationError,
    create_manual_task,
    find_task,
    list_tasks_for_complaint,
    task_view_for,
    transfer_task,
    transfer_view,
    update_task_progress,
)

router = APIRouter(prefix="/v1/staff", tags=["staff-work-orders"], dependencies=[Depends(no_store)])

Db = Annotated[AsyncSession, Depends(get_db)]


async def task_actor(principal: CurrentPrincipal) -> Principal:
    """Tasks are for officers and admins only; the service role is not a user."""
    if principal.role not in ("officer", "admin"):
        raise AppError(ErrorCode.FORBIDDEN)
    return principal


TaskActor = Annotated[Principal, Depends(task_actor)]


class TaskCreateIn(Body):
    model_config = ConfigDict(extra="forbid")
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    department_id: str = Field(min_length=1, max_length=128)
    owner_staff_id: str | None = Field(default=None, max_length=128)
    due_at: datetime | None = None
    depends_on_task_ids: list[str] | None = None


class TaskProgressIn(Body):
    model_config = ConfigDict(extra="forbid")
    status: Literal["in_progress", "done"] | None = None
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None


class TaskTransferIn(Body):
    model_config = ConfigDict(extra="forbid")
    to_department_id: str = Field(min_length=1, max_length=128)
    to_staff_id: str | None = Field(default=None, max_length=128)
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] | None = None


async def _load_complaint(db: AsyncSession, identifier: str) -> Complaint:
    complaint = await db.scalar(
        select(Complaint).where(
            or_(Complaint.complaint_id == identifier, Complaint.public_id == identifier)
        )
    )
    if complaint is None:
        raise AppError(ErrorCode.NOT_FOUND)
    return complaint


async def _can_access_complaint(
    db: AsyncSession, complaint: Complaint, principal: Principal
) -> bool:
    if principal.role == "admin":
        return True
    if complaint.department_id is not None and complaint.department_id in principal.department_ids:
        return True
    # A task-assigned officer may see the complaint and its tasks.
    owner_task = await db.scalar(
        select(WorkOrder.id)
        .where(
            WorkOrder.complaint_id == complaint.complaint_id,
            WorkOrder.assignee_staff_id == principal.subject_id,
        )
        .limit(1)
    )
    return owner_task is not None


async def _complaint_for_actor(
    db: AsyncSession, identifier: str, principal: Principal
) -> Complaint:
    complaint = await _load_complaint(db, identifier)
    if not await _can_access_complaint(db, complaint, principal):
        raise AppError(ErrorCode.NOT_FOUND)
    return complaint


async def _task_for_actor(db: AsyncSession, task_id: str, principal: Principal) -> WorkOrder:
    wo = await find_task(db, task_id)
    if wo is None:
        raise AppError(ErrorCode.NOT_FOUND)
    if principal.role == "admin":
        return wo
    if wo.assignee_staff_id == principal.subject_id:
        return wo
    if wo.department_id in principal.department_ids:
        return wo
    # Unrelated departments cannot probe task ids.
    raise AppError(ErrorCode.NOT_FOUND)


def _validation(exc: TaskValidationError) -> AppError:
    return AppError(ErrorCode.VALIDATION_ERROR, str(exc))


@router.get("/complaints/{complaint_id}/tasks", response_model=list[dict[str, Any]])
async def list_complaint_tasks(
    complaint_id: str,
    principal: TaskActor,
    db: Db,
) -> list[dict[str, Any]]:
    """List tasks with dependencies, status, owner, due date and blockers."""
    complaint = await _complaint_for_actor(db, complaint_id, principal)
    if complaint.complaint_id is None:
        raise AppError(ErrorCode.NOT_FOUND)
    return await list_tasks_for_complaint(db, complaint_id=complaint.complaint_id)


@router.post("/complaints/{complaint_id}/tasks", response_model=dict[str, Any])
async def create_complaint_task(
    complaint_id: str,
    body: TaskCreateIn,
    principal: TaskActor,
    db: Db,
) -> dict[str, Any]:
    """Create one manual task for a complaint with validated dependencies."""
    complaint = await _complaint_for_actor(db, complaint_id, principal)
    if principal.role == "officer" and body.department_id not in principal.department_ids:
        raise AppError(ErrorCode.FORBIDDEN)
    due_at = body.due_at
    if due_at is not None and due_at.tzinfo is None:
        due_at = due_at.replace(tzinfo=UTC)
    try:
        wo = await create_manual_task(
            db,
            complaint=complaint,
            title=body.title,
            department_id=body.department_id,
            owner_staff_id=body.owner_staff_id,
            due_at=due_at,
            depends_on_task_ids=body.depends_on_task_ids,
            task_key=f"manual-{new_ulid()}",
            is_required=True,
            actor_type=principal.role,
            actor_id=principal.subject_id,
        )
    except TaskValidationError as exc:
        raise _validation(exc) from None
    await db.commit()
    return await task_view_for(db, wo)


@router.post("/tasks/{task_id}/progress", response_model=dict[str, Any])
async def update_progress(
    task_id: str,
    body: TaskProgressIn,
    auth: Auth,
    principal: TaskActor,
    db: Db,
) -> dict[str, Any]:
    """Update status/note; the note is masked and hashed, never stored raw."""
    wo = await _task_for_actor(db, task_id, principal)
    try:
        updated = await update_task_progress(
            db,
            task_id=wo.id,
            status=body.status,
            note=body.note,
            actor_type=principal.role,
            actor_id=principal.subject_id,
            phone_pepper=auth.settings.phone_pepper,
        )
    except TaskValidationError as exc:
        raise _validation(exc) from None
    except TaskNotFoundError:
        raise AppError(ErrorCode.NOT_FOUND) from None
    except TaskStateError as exc:
        raise AppError(ErrorCode.CONFLICT, str(exc)) from None
    await db.commit()
    return await task_view_for(db, updated)


@router.post("/tasks/{task_id}/transfer", response_model=dict[str, Any])
async def transfer(
    task_id: str,
    body: TaskTransferIn,
    auth: Auth,
    principal: TaskActor,
    db: Db,
) -> dict[str, Any]:
    """Transfer a task; the A6 loop rule blocks A->B->A without progress."""
    wo = await _task_for_actor(db, task_id, principal)
    try:
        outcome = await transfer_task(
            db,
            task_id=wo.id,
            to_department_id=body.to_department_id,
            to_staff_id=body.to_staff_id,
            reason=body.reason,
            actor_type=principal.role,
            actor_id=principal.subject_id,
            phone_pepper=auth.settings.phone_pepper,
        )
    except TaskValidationError as exc:
        raise _validation(exc) from None
    except TaskNotFoundError:
        raise AppError(ErrorCode.NOT_FOUND) from None
    except TaskStateError as exc:
        raise AppError(ErrorCode.CONFLICT, str(exc)) from None

    if outcome.blocked:
        # The blocked attempt and the senior owner change must persist before the 409.
        await db.commit()
        owner = outcome.senior_owner_staff_id or outcome.task.assignee_staff_id
        detail = "task_loop_blocked"
        if owner:
            detail = f"task_loop_blocked: owner_staff_id={owner}"
        raise AppError(
            ErrorCode.CONFLICT,
            detail,
            extra={
                "subcode": "task_loop_blocked",
                "loop_blocked": True,
                "task_id": outcome.task.id,
                "owner_staff_id": owner,
                "senior_owner_staff_id": outcome.senior_owner_staff_id,
                "transfer_id": outcome.transfer.transfer_id,
                "outcome": outcome.transfer.outcome,
            },
        )

    await db.commit()
    view = await task_view_for(db, outcome.task)
    return {
        **view,
        "transfer_id": outcome.transfer.transfer_id,
        "outcome": outcome.transfer.outcome,
        "transfer": transfer_view(outcome.transfer),
    }
