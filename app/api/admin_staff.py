"""Admin staff changes. So far: the triage officer flag."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require
from app.api.errors import AppError, ErrorCode
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.db.models import Complaint, Outbox, StaffUser
from app.domain.audit import append_event

router = APIRouter(prefix="/v1/admin/staff", tags=["admin"])


class StaffPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    is_triage: StrictBool


class StaffOut(BaseModel):
    staff_id: str
    is_triage: bool


async def _alert_if_unattended(db: AsyncSession) -> None:
    officer = select(StaffUser.staff_id).where(
        StaffUser.is_triage.is_(True), StaffUser.role == "officer", StaffUser.active == 1
    )
    if await db.scalar(officer.limit(1)) is not None:
        return
    waiting = select(Complaint.complaint_id).where(
        Complaint.status == "flagged_for_review", Complaint.department_id.is_(None)
    )
    if await db.scalar(waiting.limit(1)) is not None:
        db.add(Outbox(id=new_ulid(), topic="admin_alert.no_triage_officer", payload={}))


async def set_triage(
    db: AsyncSession,
    staff_id: str,
    value: bool,
    *,
    actor_type: str,
    actor_id: str | None = None,
) -> None:
    """Used by the API and the CLI. The caller commits."""
    staff = await db.scalar(
        select(StaffUser).where(StaffUser.staff_id == staff_id).with_for_update(key_share=True)
    )
    if staff is None:
        raise AppError(ErrorCode.NOT_FOUND)
    if value and (staff.role != "officer" or staff.active != 1):
        raise AppError(ErrorCode.VALIDATION_ERROR, "Only an active officer can do triage.")
    if staff.is_triage == value:
        return
    staff.is_triage = value
    await append_event(
        db,
        complaint_id=None,
        actor_type=actor_type,
        actor_id=actor_id,
        action="triage_changed",
        detail={"staff_id": staff_id, "is_triage": value},
    )
    if not value:
        await _alert_if_unattended(db)


@router.patch("/{staff_id}", response_model=StaffOut)
async def update_staff(
    staff_id: str,
    body: StaffPatch,
    request: Request,
    principal: Annotated[Principal, Depends(require(Permission.MANAGE_STAFF))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> StaffOut:
    await set_triage(
        db, staff_id, body.is_triage, actor_type="admin", actor_id=principal.subject_id
    )
    await db.commit()
    return StaffOut(staff_id=staff_id, is_triage=body.is_triage)
