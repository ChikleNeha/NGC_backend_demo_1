"""Staff duplicate cluster endpoints (Phase 7 Slice A, spec 14.1)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.idempotency import claim
from app.api.staff_complaints import get_db
from app.auth.permissions import Permission, department_scope
from app.auth.sessions import Principal
from app.domain.clusters import (
    ClusterInfo,
    ClusterNotFound,
    UnknownClusterAction,
    apply_cluster_action,
    get_cluster_detail,
    list_clusters,
)

router = APIRouter(prefix="/v1/staff/clusters", tags=["staff"])

ClusterReader = Annotated[Principal, Depends(require(Permission.READ_DEPARTMENT_COMPLAINTS))]
ClusterActor = Annotated[Principal, Depends(require(Permission.CLUSTER_ACTIONS))]
Db = Annotated[AsyncSession, Depends(get_db)]


class ClusterItem(BaseModel):
    cluster_id: str
    category_id: str | None
    category_label: str | None
    department_id: str | None
    status: str
    size: int
    sealed: bool
    first_seen_at: datetime
    last_seen_at: datetime
    age_hours: int
    risk_level: str | None = None
    risk_score: float | None = None
    root_cause_review_flagged: bool = False


class ClusterListOut(BaseModel):
    items: list[ClusterItem]
    next_cursor: str | None = None


class ClusterMemberOut(BaseModel):
    public_id: str
    status: str
    category_id: str | None
    filed_at: datetime
    sensitive: bool
    sealed: bool
    masked_snippet: str | None


class ClusterDetailOut(BaseModel):
    cluster_id: str
    category_id: str | None
    category_label: str | None
    department_id: str | None
    status: str
    size: int
    sealed: bool
    first_seen_at: datetime
    last_seen_at: datetime
    age_hours: int
    shared_summary: str | None
    risk_level: str | None = None
    risk_score: float | None = None
    root_cause_review_flagged: bool = False
    members: list[ClusterMemberOut]


class ClusterActionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str
    complaint_ids: list[str] = Field(default_factory=list, max_length=200)
    staff_id: str | None = None


class ClusterActionOut(BaseModel):
    cluster_id: str
    action: str
    status: str
    member_count: int
    outcome: str
    rule_id: str
    applied: bool
    review_id: str | None = None


def _age_hours(value: datetime) -> int:
    now = datetime.now(UTC)
    seen = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return max(0, int((now - seen).total_seconds() // 3600))


def _item(info: ClusterInfo) -> ClusterItem:
    return ClusterItem(
        cluster_id=info.cluster_id,
        category_id=info.category_id,
        category_label=info.category_label,
        department_id=info.department_id,
        status=info.status,
        size=info.size,
        sealed=info.sealed,
        first_seen_at=info.first_seen_at,
        last_seen_at=info.last_seen_at,
        age_hours=_age_hours(info.first_seen_at),
        risk_level=info.risk_level,
        risk_score=info.risk_score,
        root_cause_review_flagged=info.root_cause_review_flagged,
    )


@router.get("", response_model=ClusterListOut)
async def get_clusters(
    principal: ClusterReader,
    db: Db,
    status: Annotated[str, Query(max_length=32)] = "open",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> ClusterListOut:
    info = await list_clusters(
        db, department_scope=department_scope(principal), status=status, limit=limit
    )
    return ClusterListOut(items=[_item(cluster) for cluster in info])


@router.get("/{cluster_id}", response_model=ClusterDetailOut)
async def get_cluster(
    cluster_id: str,
    principal: ClusterReader,
    db: Db,
) -> ClusterDetailOut:
    try:
        detail = await get_cluster_detail(
            db, cluster_id=cluster_id, department_scope=department_scope(principal)
        )
    except ClusterNotFound:
        raise AppError(ErrorCode.NOT_FOUND) from None
    info = detail.cluster
    return ClusterDetailOut(
        cluster_id=info.cluster_id,
        category_id=info.category_id,
        category_label=info.category_label,
        department_id=info.department_id,
        status=info.status,
        size=info.size,
        sealed=info.sealed,
        first_seen_at=info.first_seen_at,
        last_seen_at=info.last_seen_at,
        age_hours=_age_hours(info.first_seen_at),
        shared_summary=info.shared_summary,
        risk_level=info.risk_level,
        risk_score=info.risk_score,
        root_cause_review_flagged=info.root_cause_review_flagged,
        members=[
            ClusterMemberOut(
                public_id=member.public_id,
                status=member.status,
                category_id=member.category_id,
                filed_at=member.filed_at,
                sensitive=member.sensitive,
                sealed=member.sensitive or member.identity_hidden,
                masked_snippet=member.masked_snippet,
            )
            for member in detail.members
        ],
    )


@router.post("/{cluster_id}/actions", response_model=ClusterActionOut)
async def post_cluster_action(
    cluster_id: str,
    body: ClusterActionIn,
    request: Request,
    auth: Auth,
    principal: ClusterActor,
    db: Db,
) -> Response:
    entry = await claim(db, request, auth.settings, principal, "staff.cluster_action", body)
    if entry.replay is not None:
        return entry.replay
    try:
        result = await apply_cluster_action(
            db,
            cluster_id=cluster_id,
            action=body.action,
            actor_type=principal.role,
            actor_id=principal.subject_id,
            department_scope=department_scope(principal),
            complaint_ids=body.complaint_ids,
            staff_id=body.staff_id,
            trace_id=getattr(request.state, "trace_id", None),
        )
    except UnknownClusterAction:
        raise AppError(ErrorCode.VALIDATION_ERROR, "Unknown cluster action.") from None
    except ClusterNotFound:
        raise AppError(ErrorCode.NOT_FOUND) from None
    except ValueError as error:
        raise AppError(ErrorCode.VALIDATION_ERROR, str(error)) from None
    out = ClusterActionOut(
        cluster_id=result.cluster_id,
        action=result.action,
        status=result.status,
        member_count=result.member_count,
        outcome=result.outcome,
        rule_id=result.rule_id,
        applied=result.applied,
        review_id=result.review_id,
    )
    return await entry.finish(200, out)
