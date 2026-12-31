"""Admin promise ledger listing and broken-promise filter (spec 14.4)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import no_store
from app.api.deps import require
from app.api.staff_complaints import get_db
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.db.models import Complaint, Promise
from app.domain.masking import mask_text

router = APIRouter(prefix="/v1/admin/promises", tags=["admin"], dependencies=[Depends(no_store)])

AdminReader = Annotated[Principal, Depends(require(Permission.READ_AUDIT))]
Db = Annotated[AsyncSession, Depends(get_db)]


class AdminPromiseItem(BaseModel):
    promise_id: str
    complaint_id: str
    public_id: str | None
    seq: int
    kind: str
    text_masked: str
    status: str
    due_at: datetime
    resolved_at: datetime | None
    superseded_by: str | None
    created_at: datetime


class AdminPromiseListOut(BaseModel):
    items: list[AdminPromiseItem]
    limit: int
    offset: int


def _superseded_by_map(
    promises: list[Promise],
) -> dict[str, str | None]:
    by_complaint: dict[str, list[Promise]] = {}
    for promise in promises:
        by_complaint.setdefault(promise.complaint_id, []).append(promise)
    result: dict[str, str | None] = {}
    for items in by_complaint.values():
        ordered = sorted(items, key=lambda item: item.seq)
        for index, item in enumerate(ordered):
            replacement = None
            if item.status == "superseded":
                for later in ordered[index + 1 :]:
                    if later.kind == item.kind:
                        replacement = later.promise_id
                        break
            result[item.promise_id] = replacement
    return result


@router.get("", response_model=AdminPromiseListOut)
async def list_admin_promises(
    principal: AdminReader,
    db: Db,
    broken: bool = False,
    status: str | None = None,
    complaint_id: str | None = None,
    kind: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AdminPromiseListOut:
    """Promise ledger entries, optionally filtered (e.g. broken only). Masked text only."""
    query = select(Promise, Complaint.public_id).outerjoin(
        Complaint, Complaint.complaint_id == Promise.complaint_id
    )
    if broken or status == "broken":
        query = query.where(Promise.status == "broken")
    elif status:
        query = query.where(Promise.status == status)
    if complaint_id:
        query = query.where(
            or_(
                Promise.complaint_id == complaint_id,
                Promise.complaint_id.in_(
                    select(Complaint.complaint_id).where(Complaint.public_id == complaint_id)
                ),
            )
        )
    if kind:
        query = query.where(Promise.kind == kind)
    query = (
        query.order_by(Promise.created_at.desc(), Promise.promise_id.desc())
        .offset(offset)
        .limit(limit)
    )
    rows = (await db.execute(query)).all()
    page = [row[0] for row in rows]
    complaint_ids = {promise.complaint_id for promise in page}
    all_promises: list[Promise] = []
    if complaint_ids:
        all_promises = list(
            await db.scalars(
                select(Promise)
                .where(Promise.complaint_id.in_(complaint_ids))
                .order_by(Promise.complaint_id, Promise.seq)
            )
        )
    replacements = _superseded_by_map(all_promises)
    items = [
        AdminPromiseItem(
            promise_id=promise.promise_id,
            complaint_id=promise.complaint_id,
            public_id=public_id,
            seq=promise.seq,
            kind=promise.kind,
            text_masked=mask_text(promise.text or ""),
            status=promise.status,
            due_at=promise.due_at,
            resolved_at=promise.resolved_at,
            superseded_by=replacements.get(promise.promise_id),
            created_at=promise.created_at,
        )
        for promise, public_id in rows
    ]
    return AdminPromiseListOut(items=items, limit=limit, offset=offset)
