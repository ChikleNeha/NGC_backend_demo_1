"""Staff complaint search, duplicate/precedent lookup and category aliases (spec 6.5, 11)."""

from __future__ import annotations

import base64
import binascii
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require
from app.api.errors import AppError, ErrorCode
from app.api.staff_complaints import get_db
from app.auth.permissions import Permission, department_scope
from app.auth.sessions import Principal
from app.domain.risk import risk_for_complaints
from app.domain.search.aliases import search_category_aliases
from app.domain.search.retrieval import (
    ComplaintHit,
    find_similar_complaints,
    search_complaints,
)

router = APIRouter(prefix="/v1/staff/search", tags=["staff"])

Searcher = Annotated[Principal, Depends(require(Permission.READ_DEPARTMENT_COMPLAINTS))]
Db = Annotated[AsyncSession, Depends(get_db)]


class ComplaintSearchItem(BaseModel):
    public_id: str
    status: str
    category_id: str | None
    category_label: str | None
    department_id: str | None
    locality: str | None
    taluka: str | None
    filed_at: datetime
    language: str
    sensitive: bool
    masked_snippet: str | None
    risk_level: str | None = None
    risk_score: float | None = None


class ComplaintSearchOut(BaseModel):
    items: list[ComplaintSearchItem]
    next_cursor: str | None


class SimilarComplaintItem(ComplaintSearchItem):
    similarity: float
    resolved_in_days: int | None


class SimilarOut(BaseModel):
    matches: list[SimilarComplaintItem]


class CategoryAliasOut(BaseModel):
    category_id: str
    alias: str
    language: str
    score: float


def _invalid(detail: str) -> AppError:
    return AppError(ErrorCode.VALIDATION_ERROR, detail)


def _encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(str(offset).encode()).decode()


def _decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        value = int(base64.urlsafe_b64decode(cursor.encode()).decode())
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise _invalid("The cursor is not valid.") from None
    if value < 0:
        raise _invalid("The cursor is not valid.")
    return value


def _item(hit: ComplaintHit, risk: object | None = None) -> ComplaintSearchItem:
    risk_level = getattr(risk, "level", None)
    risk_score = getattr(risk, "score", None)
    return ComplaintSearchItem(
        public_id=hit.public_id,
        status=hit.status,
        category_id=hit.category_id,
        category_label=hit.category_label,
        department_id=hit.department_id,
        locality=hit.locality,
        taluka=hit.taluka,
        filed_at=hit.filed_at,
        language=hit.language,
        sensitive=hit.sensitive,
        masked_snippet=hit.masked_snippet,
        risk_level=risk_level,
        risk_score=risk_score,
    )


@router.get("/complaints", response_model=ComplaintSearchOut)
async def staff_search_complaints(
    principal: Searcher,
    db: Db,
    q: Annotated[str | None, Query(max_length=1000)] = None,
    status: str | None = None,
    category_id: str | None = None,
    department_id: str | None = None,
    taluka: str | None = None,
    locality: str | None = None,
    filed_from: Annotated[datetime | None, Query(alias="from")] = None,
    filed_to: Annotated[datetime | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> ComplaintSearchOut:
    """Structured filters first, then hybrid masked-text search inside department scope."""
    scope = department_scope(principal)
    if scope is not None and department_id and department_id not in scope:
        raise AppError(ErrorCode.FORBIDDEN)
    offset = _decode_cursor(cursor)
    hits = await search_complaints(
        db,
        query=q,
        department_scope=scope,
        status=status,
        category_id=category_id,
        department_id=department_id,
        taluka=taluka,
        locality=locality,
        filed_from=filed_from,
        filed_to=filed_to,
        limit=limit + 1,
        offset=offset,
    )
    page = hits[:limit]
    risks = await risk_for_complaints(db, [hit.complaint_id for hit in page])
    next_cursor = _encode_cursor(offset + limit) if len(hits) > limit else None
    return ComplaintSearchOut(
        items=[_item(hit, risks.get(hit.complaint_id)) for hit in page],
        next_cursor=next_cursor,
    )


@router.get("/similar", response_model=SimilarOut)
async def staff_similar_complaints(
    principal: Searcher,
    db: Db,
    complaint_id: str | None = None,
    q: Annotated[str | None, Query(max_length=1500)] = None,
    scope: Literal["duplicates_open", "precedents_resolved"] = "duplicates_open",
    limit: Annotated[int, Query(ge=1, le=10)] = 5,
) -> SimilarOut:
    """Duplicate/similar complaint lookup. Masked snippets only; sealed items omit text."""
    if bool(complaint_id) == bool(q):
        raise _invalid("Provide exactly one of complaint_id or q.")
    hits = await find_similar_complaints(
        db,
        department_scope=department_scope(principal),
        query=q,
        complaint_id=complaint_id,
        scope=scope,
        limit=limit,
    )
    risks = await risk_for_complaints(db, [hit.complaint_id for hit in hits])
    matches = [
        SimilarComplaintItem(
            **_item(hit, risks.get(hit.complaint_id)).model_dump(),
            similarity=round(hit.similarity, 4),
            resolved_in_days=(
                max(0, (hit.resolved_at - hit.filed_at).days)
                if hit.resolved_at is not None
                else None
            ),
        )
        for hit in hits
    ]
    return SimilarOut(matches=matches)


@router.get("/categories", response_model=list[CategoryAliasOut])
async def staff_search_categories(
    principal: Searcher,
    db: Db,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    language: Literal["en", "mr", "hi"] | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> list[CategoryAliasOut]:
    hits = await search_category_aliases(db, q, language=language, limit=limit)
    return [CategoryAliasOut(**hit.__dict__) for hit in hits]
