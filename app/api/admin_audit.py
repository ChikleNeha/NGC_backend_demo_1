"""Admin audit read and hash-chain verification (spec 5.6, 12.2, 16.3)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import no_store
from app.api.deps import require
from app.api.errors import AppError, ErrorCode
from app.api.staff_complaints import get_db
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.db.models import Complaint, ComplaintEvent
from app.domain.audit import GENESIS, chain_is_intact, event_hash

router = APIRouter(prefix="/v1/admin/audit", tags=["admin"], dependencies=[Depends(no_store)])

AdminReader = Annotated[Principal, Depends(require(Permission.READ_AUDIT))]
Db = Annotated[AsyncSession, Depends(get_db)]

UNSAFE_DETAIL_MARKERS = (
    "reason",
    "text",
    "body",
    "message",
    "email",
    "phone",
    "name",
    "address",
    "handle",
    "token",
    "secret",
    "password",
    "otp",
    "sealed",
    "raw",
    "content",
    "note",
    "description",
    "prompt",
    "completion",
    "instruction",
    "transcript",
)


class AuditEntryOut(BaseModel):
    event_id: int
    complaint_id: str | None
    public_id: str | None
    actor_type: str
    actor_id: str | None
    action: str
    from_status: str | None
    to_status: str | None
    detail: dict[str, Any] | None
    trace_id: str | None
    policy_rule: str | None
    created_at: datetime
    prev_hash: str
    hash: str


class AuditListOut(BaseModel):
    items: list[AuditEntryOut]
    next_cursor: str | None


class BrokenChainOut(BaseModel):
    complaint_id: str | None
    event_id: int
    code: str


class AuditVerifyOut(BaseModel):
    intact: bool
    chains_checked: int
    events_checked: int
    broken_chains: list[BrokenChainOut]


def _safe_detail_key(key: str) -> bool:
    lowered = key.lower()
    if lowered.endswith(("_hmac", "_hash")):
        return True
    return not any(marker in lowered for marker in UNSAFE_DETAIL_MARKERS)


def _safe_detail(detail: dict[str, Any] | None) -> dict[str, Any] | None:
    if not detail:
        return None
    safe: dict[str, Any] = {}
    for key, value in detail.items():
        if not isinstance(key, str) or not _safe_detail_key(key):
            continue
        if isinstance(value, list):
            if all(isinstance(item, str) and len(item) <= 200 for item in value):
                safe[key] = list(value)
        elif isinstance(value, str):
            if len(value) <= 300:
                safe[key] = value
        elif isinstance(value, (int, float, bool)) or value is None:
            safe[key] = value
    return safe or None


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_cursor(cursor: str | None) -> int | None:
    if cursor is None:
        return None
    try:
        value = int(cursor)
    except ValueError:
        raise AppError(ErrorCode.VALIDATION_ERROR, "Invalid cursor.") from None
    if value <= 0:
        raise AppError(ErrorCode.VALIDATION_ERROR, "Invalid cursor.")
    return value


@router.get("", response_model=AuditListOut)
async def list_audit(
    principal: AdminReader,
    db: Db,
    actor_id: str | None = None,
    actor: str | None = None,
    actor_type: Literal["admin", "officer", "system", "agent", "citizen"] | None = None,
    action: str | None = None,
    complaint_id: str | None = None,
    complaint: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: str | None = None,
) -> AuditListOut:
    """Safe audit projection: reason is never returned and detail is filtered."""
    query = select(ComplaintEvent, Complaint.public_id).outerjoin(
        Complaint, Complaint.complaint_id == ComplaintEvent.complaint_id
    )
    actor_value = actor_id or actor
    if actor_value is not None:
        query = query.where(ComplaintEvent.actor_id == actor_value)
    if actor_type is not None:
        query = query.where(ComplaintEvent.actor_type == actor_type)
    if action is not None:
        query = query.where(ComplaintEvent.action == action)
    complaint_value = complaint_id or complaint
    if complaint_value is not None:
        matching = select(Complaint.complaint_id).where(
            or_(
                Complaint.complaint_id == complaint_value,
                Complaint.public_id == complaint_value,
            )
        )
        query = query.where(
            or_(
                ComplaintEvent.complaint_id == complaint_value,
                ComplaintEvent.complaint_id.in_(matching),
            )
        )
    if date_from is not None:
        query = query.where(ComplaintEvent.created_at >= _utc(date_from))
    if date_to is not None:
        query = query.where(ComplaintEvent.created_at <= _utc(date_to))
    cursor_id = _parse_cursor(cursor)
    if cursor_id is not None:
        query = query.where(ComplaintEvent.event_id < cursor_id)
    rows = (await db.execute(query.order_by(ComplaintEvent.event_id.desc()).limit(limit + 1))).all()
    page = rows[:limit]
    items = [
        AuditEntryOut(
            event_id=event.event_id,
            complaint_id=event.complaint_id,
            public_id=public_id,
            actor_type=event.actor_type,
            actor_id=event.actor_id,
            action=event.action,
            from_status=event.from_status,
            to_status=event.to_status,
            detail=_safe_detail(event.detail_json),
            trace_id=event.trace_id,
            policy_rule=event.policy_rule,
            created_at=event.created_at,
            prev_hash=event.prev_hash,
            hash=event.hash,
        )
        for event, public_id in page
    ]
    return AuditListOut(
        items=items,
        next_cursor=str(page[-1][0].event_id) if len(rows) > limit else None,
    )


@router.post("/verify", response_model=AuditVerifyOut)
async def verify_audit(principal: AdminReader, db: Db) -> AuditVerifyOut:
    """Verify every audit chain (system chain and each complaint chain)."""
    events = list(
        await db.scalars(
            select(ComplaintEvent).order_by(
                ComplaintEvent.complaint_id.asc().nullsfirst(),
                ComplaintEvent.event_id.asc(),
            )
        )
    )
    chains: dict[str | None, list[ComplaintEvent]] = {}
    for event in events:
        chains.setdefault(event.complaint_id, []).append(event)

    broken: list[BrokenChainOut] = []
    for complaint_id, chain in chains.items():
        if chain_is_intact(chain):
            continue
        previous = GENESIS
        for event in chain:
            if event.prev_hash != previous:
                broken.append(
                    BrokenChainOut(
                        complaint_id=complaint_id,
                        event_id=event.event_id,
                        code="prev_hash_mismatch",
                    )
                )
                break
            if event.hash != event_hash(event):
                broken.append(
                    BrokenChainOut(
                        complaint_id=complaint_id,
                        event_id=event.event_id,
                        code="hash_mismatch",
                    )
                )
                break
            previous = event.hash
    return AuditVerifyOut(
        intact=not broken,
        chains_checked=len(chains),
        events_checked=len(events),
        broken_chains=broken,
    )
