"""Admin escalation assignment endpoints (Extensions E7 / addendum A5)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import Body, no_store
from app.api.deps import require
from app.api.errors import AppError, ErrorCode
from app.api.staff_complaints import get_db
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.db.models import Department, EscalationAssignment, StaffUser
from app.domain.audit import append_event

router = APIRouter(
    prefix="/v1/admin/escalation_assignments",
    tags=["admin"],
    dependencies=[Depends(no_store)],
)

AdminReader = Annotated[Principal, Depends(require(Permission.READ_AUDIT))]
AdminWriter = Annotated[Principal, Depends(require(Permission.MANAGE_STAFF))]
Db = Annotated[AsyncSession, Depends(get_db)]
Level = Annotated[int, Path(ge=0, le=2)]


class AssignmentIn(Body):
    staff_id: str = Field(min_length=1, max_length=128)


class AssignmentOut(BaseModel):
    department_id: str
    level: int
    staff_id: str


@router.get("", response_model=list[AssignmentOut])
async def list_escalation_assignments(
    principal: AdminReader,
    db: Db,
    department_id: str | None = None,
    level: Annotated[int | None, Query(ge=0, le=2)] = None,
) -> list[AssignmentOut]:
    query = select(EscalationAssignment).order_by(
        EscalationAssignment.department_id, EscalationAssignment.level
    )
    if department_id is not None:
        query = query.where(EscalationAssignment.department_id == department_id)
    if level is not None:
        query = query.where(EscalationAssignment.level == level)
    rows = list(await db.scalars(query))
    return [
        AssignmentOut(department_id=row.department_id, level=row.level, staff_id=row.staff_id)
        for row in rows
    ]


@router.put("/{department_id}/{level}", response_model=AssignmentOut)
async def set_escalation_assignment(
    department_id: str,
    level: Level,
    body: AssignmentIn,
    request: Request,
    principal: AdminWriter,
    db: Db,
) -> AssignmentOut:
    if await db.get(Department, department_id) is None:
        raise AppError(ErrorCode.CONFLICT, "Department not found.")
    staff = await db.get(StaffUser, body.staff_id)
    if staff is None:
        raise AppError(ErrorCode.CONFLICT, "Staff member not found.")
    if staff.active != 1:
        raise AppError(ErrorCode.VALIDATION_ERROR, "An active staff member is required.")

    row = await db.scalar(
        select(EscalationAssignment)
        .where(
            EscalationAssignment.department_id == department_id,
            EscalationAssignment.level == level,
        )
        .with_for_update()
    )
    if row is None:
        row = EscalationAssignment(department_id=department_id, level=level, staff_id=body.staff_id)
        db.add(row)
        changed = True
        previous_staff_id: str | None = None
    else:
        changed = row.staff_id != body.staff_id
        previous_staff_id = row.staff_id
        row.staff_id = body.staff_id

    if changed:
        await append_event(
            db,
            complaint_id=None,
            actor_type="admin",
            actor_id=principal.subject_id,
            action="escalation_assignment_changed",
            detail={
                "department_id": department_id,
                "level": level,
                "staff_id": body.staff_id,
                "previous_staff_id": previous_staff_id,
            },
            trace_id=getattr(request.state, "trace_id", None),
        )
    await db.commit()
    return AssignmentOut(department_id=department_id, level=level, staff_id=body.staff_id)
