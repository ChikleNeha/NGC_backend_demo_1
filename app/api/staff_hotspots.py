"""Staff hotspot proposal endpoints (Ext6 / A9)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.idempotency import claim
from app.api.staff_complaints import get_db
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.db.models import Complaint, Incident
from app.domain.hotspots import (
    ProposalInfo,
    ProposalNotFound,
    decide_proposal,
    list_proposals,
)

router = APIRouter(prefix="/v1/staff/hotspots", tags=["staff"])

HotspotReader = Annotated[Principal, Depends(require(Permission.READ_DEPARTMENT_COMPLAINTS))]
HotspotActor = Annotated[Principal, Depends(require(Permission.REVIEW_DECISIONS))]
Db = Annotated[AsyncSession, Depends(get_db)]


class HotspotProposalOut(BaseModel):
    proposal_id: str
    category_id: str
    related_category_ids: list[str]
    taluka: str
    locality_norm: str | None
    incident_ids: list[str]
    case_ids: list[str]
    incident_dates: list[datetime]
    case_dates: list[datetime]
    recurrence_count: int
    window_days: int
    suggestion: str
    uncertainty: str
    summary: str
    status: str
    data_origin: str
    created_at: datetime
    decided_by: str | None = None
    decided_at: datetime | None = None
    decision_reason: str | None = None


class HotspotListOut(BaseModel):
    items: list[HotspotProposalOut]


class HotspotDecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str
    reason: str | None = Field(default=None, max_length=500)


class HotspotDecisionOut(BaseModel):
    proposal_id: str
    status: str
    decided_by: str
    decided_at: datetime
    decision_reason: str | None = None


async def _with_dates(db: AsyncSession, info: ProposalInfo) -> HotspotProposalOut:
    incidents = (
        list(await db.scalars(select(Incident).where(Incident.incident_id.in_(info.incident_ids))))
        if info.incident_ids
        else []
    )
    cases = (
        list(await db.scalars(select(Complaint).where(Complaint.public_id.in_(info.case_ids))))
        if info.case_ids
        else []
    )
    incident_dates = sorted(incidents, key=lambda row: row.incident_id)
    case_dates = sorted(cases, key=lambda row: row.public_id)
    return HotspotProposalOut(
        **{
            "proposal_id": info.proposal_id,
            "category_id": info.category_id,
            "related_category_ids": info.related_category_ids,
            "taluka": info.taluka,
            "locality_norm": info.locality_norm,
            "incident_ids": info.incident_ids,
            "case_ids": info.case_ids,
            "incident_dates": [row.opened_at for row in incident_dates],
            "case_dates": [row.filed_at for row in case_dates],
            "recurrence_count": info.recurrence_count,
            "window_days": info.window_days,
            "suggestion": info.suggestion,
            "uncertainty": info.uncertainty,
            "summary": info.summary,
            "status": info.status,
            "data_origin": info.data_origin,
            "created_at": info.created_at,
            "decided_by": info.decided_by,
            "decided_at": info.decided_at,
            "decision_reason": info.decision_reason,
        }
    )


@router.get("/proposals", response_model=HotspotListOut)
async def get_hotspot_proposals(
    principal: HotspotReader,
    db: Db,
    status: Annotated[str | None, Query(max_length=32)] = None,
    taluka: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> HotspotListOut:
    infos = await list_proposals(db, status=status, taluka=taluka, limit=limit)
    return HotspotListOut(items=[await _with_dates(db, info) for info in infos])


@router.post("/proposals/{proposal_id}/decision", response_model=HotspotDecisionOut)
async def post_hotspot_decision(
    proposal_id: str,
    body: HotspotDecisionIn,
    request: Request,
    auth: Auth,
    principal: HotspotActor,
    db: Db,
) -> Response:
    entry = await claim(db, request, auth.settings, principal, "staff.hotspot_decision", body)
    if entry.replay is not None:
        return entry.replay
    try:
        result = await decide_proposal(
            db,
            proposal_id=proposal_id,
            decision=body.decision,
            actor_id=principal.subject_id,
            reason=body.reason,
        )
    except ProposalNotFound:
        raise AppError(ErrorCode.NOT_FOUND) from None
    except ValueError as error:
        raise AppError(ErrorCode.VALIDATION_ERROR, str(error)) from None
    out = HotspotDecisionOut(
        proposal_id=result.proposal_id,
        status=result.status,
        decided_by=result.decided_by,
        decided_at=result.decided_at,
        decision_reason=result.decision_reason,
    )
    return await entry.finish(200, out)
