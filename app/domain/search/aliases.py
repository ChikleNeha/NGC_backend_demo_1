"""Category alias text index over en, mr and hi terms (spec 11.1)."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.search.retrieval import _ts_config


@dataclass(frozen=True)
class CategoryAliasHit:
    category_id: str
    alias: str
    language: str
    score: float


async def search_category_aliases(
    db: AsyncSession,
    query: str,
    *,
    language: str | None = None,
    limit: int = 10,
) -> list[CategoryAliasHit]:
    query = query.strip()
    if not query:
        return []
    config = _ts_config(language, query)
    params: dict[str, object] = {
        "ts_config": config,
        "query": query,
        "language": language or None,
        "limit": limit,
    }
    rows = await db.execute(
        text(
            "SELECT a.category_id, a.alias, a.language, "
            "GREATEST(ts_rank_cd(a.tsv, plainto_tsquery(CAST(:ts_config AS regconfig), :query)), "
            " similarity(a.alias, :query)) AS score "
            "FROM category_aliases a "
            "WHERE (a.tsv @@ plainto_tsquery(CAST(:ts_config AS regconfig), :query)"
            " OR similarity(a.alias, :query) >= 0.15) "
            "AND (CAST(:language AS text) IS NULL OR a.language = CAST(:language AS text)) "
            "ORDER BY score DESC, a.alias_id "
            "LIMIT :limit"
        ),
        params,
    )
    return [
        CategoryAliasHit(
            category_id=str(row[0]),
            alias=str(row[1]),
            language=str(row[2]),
            score=float(row[3]),
        )
        for row in rows
    ]
