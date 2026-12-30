"""Knowledge retrieval endpoint with public/staff ACL (spec 9.2 search_knowledge, 11)."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import OptionalPrincipal
from app.api.staff_complaints import get_db
from app.auth.sessions import Principal
from app.domain.search.retrieval import search_knowledge

router = APIRouter(prefix="/v1/knowledge", tags=["knowledge"])

Db = Annotated[AsyncSession, Depends(get_db)]


class PassageOut(BaseModel):
    text: str
    source_id: str
    document_id: str
    document_title: str
    section_path: str | None
    document_version: int
    language: str
    acl: str
    score: float


class KnowledgeSearchOut(BaseModel):
    passages: list[PassageOut]
    used_dense: bool
    used_lexical: bool
    index_version: int
    evidence_sufficient: bool


def _acl_scope(principal: Principal | None) -> str:
    if principal is not None and principal.role in ("officer", "admin"):
        return "staff"
    return "public"


@router.get("/search", response_model=KnowledgeSearchOut)
async def knowledge_search(
    principal: OptionalPrincipal,
    db: Db,
    q: Annotated[str, Query(min_length=3, max_length=500)],
    language: Literal["en", "mr", "hi"] | None = None,
    doc_types: Annotated[list[Literal["policy", "sop", "faq"]] | None, Query()] = None,
    top_k: Annotated[int, Query(ge=1, le=8)] = 5,
) -> KnowledgeSearchOut:
    """Hybrid vector + lexical retrieval. ACL is applied inside both SQL queries."""
    result = await search_knowledge(
        db,
        q,
        acl_scope=_acl_scope(principal),
        language=language,
        doc_types=doc_types,
        top_k=top_k,
    )
    return KnowledgeSearchOut(
        passages=[
            PassageOut(
                text=hit.text[:1200],
                source_id=hit.chunk_id,
                document_id=hit.document_id,
                document_title=hit.title,
                section_path=hit.heading_path,
                document_version=hit.document_version,
                language=hit.language,
                acl=hit.acl,
                score=round(hit.score, 6),
            )
            for hit in result.hits
        ],
        used_dense=result.used_dense,
        used_lexical=result.used_lexical,
        index_version=result.index_version,
        evidence_sufficient=result.evidence_sufficient,
    )
