"""Admin autonomy dial endpoints (spec 14.3). Changes require step-up."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import no_store
from app.api.deps import require
from app.api.errors import AppError, ErrorCode
from app.api.staff_complaints import get_db
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.db.models import PolicyAutonomy, PolicyVersion
from app.domain.audit import append_event
from app.domain.autonomy import get_autonomy_row, rule_id_for

router = APIRouter(prefix="/v1/admin/autonomy", tags=["admin"], dependencies=[Depends(no_store)])

AdminReader = Annotated[Principal, Depends(require(Permission.READ_AUDIT))]
AdminWriter = Annotated[Principal, Depends(require(Permission.CHANGE_AUTONOMY))]
Db = Annotated[AsyncSession, Depends(get_db)]

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=500)]


class AutonomyOut(BaseModel):
    policy_version_id: str
    department_id: str
    category_id: str
    level: int
    ceiling: int
    rule_id: str
    updated_by: str | None
    updated_at: datetime


class AutonomyChangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    department_id: str = Field(min_length=1, max_length=64)
    category_id: str = Field(min_length=1, max_length=64)
    level: int = Field(ge=0, le=2)
    reason: Reason | None = None


def _out(row: PolicyAutonomy) -> AutonomyOut:
    return AutonomyOut(
        policy_version_id=row.policy_version_id,
        department_id=row.department_id,
        category_id=row.category_id,
        level=row.level,
        ceiling=row.ceiling,
        rule_id=row.rule_id,
        updated_by=row.updated_by,
        updated_at=row.updated_at,
    )


@router.get("", response_model=list[AutonomyOut])
async def list_autonomy(principal: AdminReader, db: Db) -> list[AutonomyOut]:
    active = await db.scalar(select(PolicyVersion).where(PolicyVersion.status == "active").limit(1))
    if active is None:
        return []
    rows = list(
        await db.scalars(
            select(PolicyAutonomy)
            .where(PolicyAutonomy.policy_version_id == active.policy_version_id)
            .order_by(PolicyAutonomy.department_id, PolicyAutonomy.category_id)
        )
    )
    return [_out(row) for row in rows]


@router.patch("", response_model=AutonomyOut)
async def change_autonomy(
    body: AutonomyChangeIn,
    request: Request,
    principal: AdminWriter,
    db: Db,
) -> AutonomyOut:
    row, category, version = await get_autonomy_row(
        db, category_id=body.category_id, department_id=body.department_id
    )
    if version is None or category is None or row is None:
        raise AppError(ErrorCode.NOT_FOUND)
    if body.level > row.ceiling:
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            "The autonomy level cannot exceed the category ceiling.",
        )
    previous_level = int(row.level)
    new_rule_id = rule_id_for(
        policy_version_id=row.policy_version_id,
        department_id=row.department_id,
        category_id=row.category_id,
        level=body.level,
    )
    row.level = body.level
    row.rule_id = new_rule_id
    row.updated_by = principal.subject_id
    row.updated_at = datetime.now(UTC)
    detail: dict[str, Any] = {
        "category_id": row.category_id,
        "department_id": row.department_id,
        "previous_level": previous_level,
        "level": row.level,
        "ceiling": row.ceiling,
        "policy_version_id": row.policy_version_id,
        "rule_id": new_rule_id,
    }
    await append_event(
        db,
        complaint_id=None,
        actor_type="admin",
        actor_id=principal.subject_id,
        action="autonomy_changed",
        detail=detail,
        trace_id=getattr(request.state, "trace_id", None),
        policy_rule=new_rule_id,
    )
    await db.commit()
    await db.refresh(row)
    return _out(row)
