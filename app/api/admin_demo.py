"""Demo clock administration (Extensions E0 / addendum A2).

GET is admin only. POST advance/reset also need a recent step up and are refused in
production. Every change writes a system/admin audit event with no sensitive data.
"""

from datetime import datetime
from typing import Annotated, Self

from fastapi import APIRouter, Depends, Request
from pydantic import Field, StrictInt, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import Body, no_store
from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.staff_complaints import get_db
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.config import Environment
from app.domain import clock
from app.domain.audit import append_event

router = APIRouter(prefix="/v1/admin/demo/clock", tags=["admin"], dependencies=[Depends(no_store)])

AdminReader = Annotated[Principal, Depends(require(Permission.READ_AUDIT))]
AdminWriter = Annotated[Principal, Depends(require(Permission.CHANGE_AUTONOMY))]
Db = Annotated[AsyncSession, Depends(get_db)]

MAX_DAYS = clock.MAX_ADVANCE_DAYS


class ClockOut(Body):
    now: datetime
    offset_seconds: int


class AdvanceIn(Body):
    days: StrictInt = Field(default=0, ge=0, le=MAX_DAYS)
    hours: StrictInt = Field(default=0, ge=0, le=clock.MAX_ADVANCE_HOURS)

    @model_validator(mode="after")
    def positive_within_limit(self) -> Self:
        total_hours = self.days * 24 + self.hours
        if total_hours <= 0:
            raise ValueError("Advance must move the clock forward.")
        if total_hours > clock.MAX_ADVANCE_HOURS:
            raise ValueError("Advance cannot exceed 365 days.")
        return self


def _refuse_production(auth: Auth) -> None:
    if auth.settings.env == Environment.PRODUCTION:
        raise AppError(ErrorCode.FORBIDDEN)


@router.get("", response_model=ClockOut)
async def get_clock(principal: AdminReader, auth: Auth, db: Db) -> ClockOut:
    _refuse_production(auth)
    now = await clock.business_now(db)
    offset = await clock.current_offset(db)
    return ClockOut(now=now, offset_seconds=offset)


@router.post("/advance", response_model=ClockOut)
async def advance_clock(
    body: AdvanceIn, request: Request, principal: AdminWriter, auth: Auth, db: Db
) -> ClockOut:
    _refuse_production(auth)
    try:
        now = await clock.advance(
            db, days=body.days, hours=body.hours, updated_by=principal.subject_id
        )
    except ValueError as exc:
        raise AppError(ErrorCode.VALIDATION_ERROR, str(exc)) from None
    offset = await clock.current_offset(db)
    await append_event(
        db,
        complaint_id=None,
        actor_type="admin",
        actor_id=principal.subject_id,
        action="demo_clock_changed",
        detail={
            "op": "advance",
            "days": body.days,
            "hours": body.hours,
            "offset_seconds": offset,
        },
        trace_id=getattr(request.state, "trace_id", None),
    )
    await db.commit()
    return ClockOut(now=now, offset_seconds=offset)


@router.post("/reset", response_model=ClockOut)
async def reset_clock(request: Request, principal: AdminWriter, auth: Auth, db: Db) -> ClockOut:
    _refuse_production(auth)
    now = await clock.reset(db, updated_by=principal.subject_id)
    await append_event(
        db,
        complaint_id=None,
        actor_type="admin",
        actor_id=principal.subject_id,
        action="demo_clock_changed",
        detail={"op": "reset", "offset_seconds": 0},
        trace_id=getattr(request.state, "trace_id", None),
    )
    await db.commit()
    return ClockOut(now=now, offset_seconds=0)
