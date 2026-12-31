"""Hybrid retrieval: dense HNSW + lexical tsvector/trgm, fused with RRF (spec 6.5, 11)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import ColumnElement, bindparam, cast, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Category, Complaint
from app.db.models.search import HalfVector
from app.domain.search.parsing import detect_language
from app.domain.search.pipeline import EMBEDDING_DIM, EmbedFn, default_embedder, vector_literal

logger = structlog.get_logger(__name__)

CANDIDATE_LIMIT = 30
RRF_K = 60
DEFAULT_TOP_K = 5
DEFAULT_EF_SEARCH = 40


@dataclass(frozen=True)
class KnowledgeHit:
    chunk_id: str
    document_id: str
    title: str
    document_version: int
    heading_path: str | None
    language: str
    acl: str
    text: str
    content_hash: str
    score: float


@dataclass(frozen=True)
class KnowledgeResult:
    hits: tuple[KnowledgeHit, ...]
    index_version: int
    used_dense: bool
    used_lexical: bool

    @property
    def evidence_sufficient(self) -> bool:
        return bool(self.hits and self.hits[0].score >= 0.01)


@dataclass(frozen=True)
class ComplaintHit:
    complaint_id: str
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
    identity_hidden: bool
    resolved_at: datetime | None
    masked_snippet: str | None
    similarity: float
    score: float


def rrf_merge(rankings: Sequence[Sequence[str]], *, k: int = RRF_K) -> list[tuple[str, float]]:
    """Reciprocal rank fusion. Deterministic tie break by id."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for position, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + position)
    return sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))


def _ts_config(language: str | None, query: str) -> str:
    resolved = language or detect_language(query)
    return "english" if resolved == "en" else "simple"


async def _embed_query(
    query: str,
    *,
    embed_fn: EmbedFn | None,
    query_vector: Sequence[float] | None,
) -> Sequence[float] | None:
    if query_vector is not None:
        return query_vector
    try:
        batch = await (embed_fn or default_embedder)([query])
    except Exception as error:  # lexical fallback when embeddings are unavailable
        logger.warning("search.query_embedding_failed", error=type(error).__name__)
        return None
    if not batch.vectors:
        return None
    return batch.vectors[0]


async def _index_version(db: AsyncSession) -> int:
    from sqlalchemy import text

    value = await db.scalar(text("SELECT index_version FROM index_state WHERE id = 1"))
    return int(value or 0)


async def search_knowledge(
    db: AsyncSession,
    query: str,
    *,
    acl_scope: str = "public",
    language: str | None = None,
    doc_types: Sequence[str] | None = None,
    top_k: int = DEFAULT_TOP_K,
    ef_search: int = DEFAULT_EF_SEARCH,
    embed_fn: EmbedFn | None = None,
    query_vector: Sequence[float] | None = None,
) -> KnowledgeResult:
    """Hybrid search over active indexed chunks with ACL applied inside both queries."""
    from sqlalchemy import text

    query = query.strip()
    if not query:
        return KnowledgeResult((), await _index_version(db), False, False)
    allowed_acl = ("public",) if acl_scope != "staff" else ("public", "staff")
    config = _ts_config(language, query)

    params: dict[str, Any] = {
        "acls": list(allowed_acl),
        "query": query,
        "ts_config": config,
        "language": language or None,
        "doc_types": list(doc_types) if doc_types else None,
    }

    dense_ids: list[str] = []
    lexical_ids: list[str] = []
    vector = await _embed_query(query, embed_fn=embed_fn, query_vector=query_vector)
    if vector is not None:
        await db.execute(
            text("SELECT set_config('hnsw.ef_search', :ef_search, true)"),
            {"ef_search": str(max(1, int(ef_search)))},
        )
        params_dense = {
            **params,
            "query_vector": vector_literal(vector),
            "limit": CANDIDATE_LIMIT,
        }
        rows = await db.execute(
            text(
                (
                    "SELECT c.chunk_id FROM knowledge_chunks c "  # nosec B608
                    "JOIN knowledge_documents d ON d.id = c.document_id "
                    "WHERE c.active AND d.state = 'indexed' AND c.acl = ANY(:acls) "
                    "AND (CAST(:language AS text) IS NULL "
                    " OR c.language = CAST(:language AS text)) "
                    "AND (CAST(:doc_types AS text[]) IS NULL "
                    " OR d.doc_type = ANY(CAST(:doc_types AS text[]))) "
                    "AND c.embedding IS NOT NULL "
                    "ORDER BY c.embedding <=> CAST(:query_vector AS halfvec(__DIM__)) "
                    "LIMIT :limit"
                ).replace("__DIM__", str(EMBEDDING_DIM))
            ),
            params_dense,
        )
        dense_ids = [str(row[0]) for row in rows]

    lexical_rows = await db.execute(
        text(
            "SELECT c.chunk_id, "
            "GREATEST("
            " ts_rank_cd(c.tsv, plainto_tsquery(CAST(:ts_config AS regconfig), :query)), "
            " similarity(c.text, :query)"
            ") AS score "
            "FROM knowledge_chunks c JOIN knowledge_documents d ON d.id = c.document_id "
            "WHERE c.active AND d.state = 'indexed' AND c.acl = ANY(:acls) "
            "AND (CAST(:language AS text) IS NULL OR c.language = CAST(:language AS text)) "
            "AND (CAST(:doc_types AS text[]) IS NULL "
            " OR d.doc_type = ANY(CAST(:doc_types AS text[]))) "
            "AND ("
            " c.tsv @@ plainto_tsquery(CAST(:ts_config AS regconfig), :query) "
            " OR similarity(c.text, :query) >= 0.05) "
            "ORDER BY score DESC "
            "LIMIT :limit"
        ),
        {**params, "limit": CANDIDATE_LIMIT},
    )
    lexical_ids = [str(row[0]) for row in lexical_rows]

    fused = rrf_merge([dense_ids, lexical_ids])[: max(1, top_k)]
    if not fused:
        return KnowledgeResult((), await _index_version(db), bool(dense_ids), bool(lexical_ids))
    ids = [item[0] for item in fused]
    scores = dict(fused)
    rows = await db.execute(
        text(
            "SELECT c.chunk_id, c.document_id, d.title, c.document_version, c.heading_path, "
            "c.language, c.acl, c.text, c.content_hash "
            "FROM knowledge_chunks c JOIN knowledge_documents d ON d.id = c.document_id "
            "WHERE c.chunk_id = ANY(:ids)"
        ),
        {"ids": ids},
    )
    details = {str(row[0]): row for row in rows}
    hits: list[KnowledgeHit] = []
    for chunk_id in ids:
        row = details.get(chunk_id)
        if row is None:
            continue
        hits.append(
            KnowledgeHit(
                chunk_id=str(row[0]),
                document_id=str(row[1]),
                title=str(row[2]),
                document_version=int(row[3]),
                heading_path=row[4],
                language=str(row[5]),
                acl=str(row[6]),
                text=str(row[7]),
                content_hash=str(row[8]),
                score=float(scores[chunk_id]),
            )
        )
    hits.sort(key=lambda hit: (-hit.score, hit.chunk_id))
    return KnowledgeResult(
        hits=tuple(hits),
        index_version=await _index_version(db),
        used_dense=bool(dense_ids),
        used_lexical=bool(lexical_ids),
    )


def _scope_filter(
    department_scope: tuple[str, ...] | None,
) -> list[ColumnElement[bool]]:
    if department_scope is None:
        return []
    return [Complaint.department_id.in_(department_scope)]


def _structured_filters(
    *,
    status: str | None,
    statuses: Sequence[str] | None,
    category_id: str | None,
    department_id: str | None,
    taluka: str | None,
    locality: str | None,
    filed_from: datetime | None,
    filed_to: datetime | None,
    exclude_id: str | None,
    citizen_id: str | None = None,
) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = []
    if citizen_id is not None:
        filters.append(Complaint.citizen_id == citizen_id)
    if status:
        filters.append(Complaint.status == status)
    if statuses:
        filters.append(Complaint.status.in_(statuses))
    if category_id:
        filters.append(Complaint.category_id == category_id)
    if department_id:
        filters.append(Complaint.department_id == department_id)
    if taluka:
        filters.append(Complaint.taluka == taluka)
    if locality:
        filters.append(Complaint.locality == locality)
    if filed_from:
        filters.append(Complaint.filed_at >= filed_from)
    if filed_to:
        filters.append(Complaint.filed_at <= filed_to)
    if exclude_id:
        filters.append(Complaint.complaint_id != exclude_id)
    return filters


async def search_complaints(
    db: AsyncSession,
    *,
    query: str | None,
    department_scope: tuple[str, ...] | None,
    status: str | None = None,
    statuses: Sequence[str] | None = None,
    category_id: str | None = None,
    department_id: str | None = None,
    taluka: str | None = None,
    locality: str | None = None,
    filed_from: datetime | None = None,
    filed_to: datetime | None = None,
    exclude_complaint_id: str | None = None,
    citizen_id: str | None = None,
    limit: int = 20,
    offset: int = 0,
    embed_fn: EmbedFn | None = None,
    query_vector: Sequence[float] | None = None,
) -> list[ComplaintHit]:
    """Find complaints within department/citizen scope. Only masked text leaves this function."""
    scope = _scope_filter(department_scope)
    structured = _structured_filters(
        status=status,
        statuses=statuses,
        category_id=category_id,
        department_id=department_id,
        taluka=taluka,
        locality=locality,
        filed_from=filed_from,
        filed_to=filed_to,
        exclude_id=exclude_complaint_id,
        citizen_id=citizen_id,
    )
    base = [*scope, *structured]

    query = (query or "").strip()
    if not query:
        rows = (
            await db.execute(
                _detail_select()
                .where(*base)
                .order_by(Complaint.filed_at.desc(), Complaint.complaint_id.desc())
                .offset(max(0, offset))
                .limit(limit)
            )
        ).all()
        return [_complaint_hit(row, similarity=0.0, score=0.0) for row in rows]

    vector = await _embed_query(query, embed_fn=embed_fn, query_vector=query_vector)
    dense_ids: list[str] = []
    dense_scores: dict[str, float] = {}
    if vector is not None:
        from sqlalchemy import text

        await db.execute(
            text("SELECT set_config('hnsw.ef_search', :ef_search, true)"),
            {"ef_search": str(DEFAULT_EF_SEARCH)},
        )
        qvec = cast(bindparam("qvec"), HalfVector())
        distance = Complaint.embedding.op("<=>")(qvec)
        rows = (
            await db.execute(
                select(Complaint.complaint_id, (literal(1.0) - distance).label("similarity"))
                .where(*base, Complaint.embedding.is_not(None))
                .order_by(distance)
                .limit(CANDIDATE_LIMIT),
                {"qvec": vector_literal(vector)},
            )
        ).all()
        dense_ids = [str(row[0]) for row in rows]
        dense_scores = {str(row[0]): float(row[1]) for row in rows}

    ts_config = _ts_config(None, query)
    tsquery = func.plainto_tsquery(ts_config, query)
    trigram = func.similarity(Complaint.text_masked, query)
    rank = func.greatest(func.ts_rank_cd(Complaint.tsv, tsquery), trigram)
    lexical_rows = (
        await db.execute(
            select(Complaint.complaint_id, trigram.label("trgm"))
            .where(
                *base,
                or_(Complaint.tsv.op("@@")(tsquery), trigram >= 0.05),
            )
            .order_by(rank.desc())
            .limit(CANDIDATE_LIMIT)
        )
    ).all()
    lexical_ids = [str(row[0]) for row in lexical_rows]
    lexical_scores = {str(row[0]): max(0.0, min(1.0, float(row[1]))) for row in lexical_rows}

    fused_all = rrf_merge([dense_ids, lexical_ids])
    fused = fused_all[offset : offset + limit]
    if not fused:
        return []
    ids = [item[0] for item in fused]
    scores = dict(fused)
    rows = (await db.execute(_detail_select().where(Complaint.complaint_id.in_(ids)))).all()
    by_id = {str(row[0]): row for row in rows}
    hits: list[ComplaintHit] = []
    for complaint_id in ids:
        row = by_id.get(complaint_id)
        if row is None:
            continue
        similarity = dense_scores.get(complaint_id)
        if similarity is None:
            similarity = lexical_scores.get(complaint_id, 0.0)
        hits.append(
            _complaint_hit(
                row,
                similarity=max(0.0, min(1.0, similarity)),
                score=scores[complaint_id],
            )
        )
    hits.sort(key=lambda hit: (-hit.score, hit.complaint_id))
    return hits


def _detail_select() -> Any:
    return (
        select(
            Complaint.complaint_id,
            Complaint.public_id,
            Complaint.status,
            Complaint.category_id,
            Category.category,
            Complaint.department_id,
            Complaint.locality,
            Complaint.taluka,
            Complaint.filed_at,
            Complaint.language,
            Complaint.sensitive,
            Complaint.identity_hidden,
            Complaint.resolved_at,
            Complaint.text_masked,
        )
        .select_from(Complaint)
        .outerjoin(Category, Category.category_id == Complaint.category_id)
    )


def _complaint_hit(row: Any, *, similarity: float, score: float) -> ComplaintHit:
    sensitive = bool(row[10])
    identity_hidden = bool(row[11])
    text_masked = str(row[13] or "")
    snippet = None if (sensitive or identity_hidden) else text_masked[:200]
    return ComplaintHit(
        complaint_id=str(row[0]),
        public_id=str(row[1]),
        status=str(row[2]),
        category_id=row[3],
        category_label=row[4],
        department_id=row[5],
        locality=row[6],
        taluka=row[7],
        filed_at=row[8],
        language=str(row[9]),
        sensitive=sensitive,
        identity_hidden=identity_hidden,
        resolved_at=row[12],
        masked_snippet=snippet,
        similarity=float(similarity),
        score=float(score),
    )


async def find_similar_complaints(
    db: AsyncSession,
    *,
    department_scope: tuple[str, ...] | None,
    query: str | None = None,
    complaint_id: str | None = None,
    scope: str = "duplicates_open",
    limit: int = 5,
    embed_fn: EmbedFn | None = None,
) -> list[ComplaintHit]:
    """Find duplicate or precedent complaints for staff within their department scope."""
    source: Complaint | None = None
    if complaint_id:
        source = await db.scalar(
            select(Complaint).where(
                or_(
                    Complaint.complaint_id == complaint_id,
                    Complaint.public_id == complaint_id,
                ),
                *_scope_filter(department_scope),
            )
        )
        if source is None:
            return []
        query = source.text_masked
    if not query or not query.strip():
        return []
    statuses: tuple[str, ...] | None = None
    if scope == "duplicates_open":
        statuses = (
            "submitted",
            "classified",
            "flagged_for_review",
            "assigned",
            "in_progress",
            "reopened",
            "escalated",
            "resolved_pending_confirmation",
        )
    elif scope == "precedents_resolved":
        statuses = ("closed", "resolved_pending_confirmation")
    return await search_complaints(
        db,
        query=query,
        department_scope=department_scope,
        statuses=statuses,
        exclude_complaint_id=source.complaint_id if source is not None else None,
        limit=max(1, min(10, limit)),
        embed_fn=embed_fn,
    )
