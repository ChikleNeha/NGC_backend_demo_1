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
    conditions = [
        "(a.tsv @@ plainto_tsquery(CAST(:ts_config AS regconfig), :query)"
        " OR similarity(a.alias, :query) >= 0.15)"
    ]
    params: dict[str, object] = {"ts_config": config, "query": query, "limit": limit}
    if language:
        conditions.append("a.language = :language")
        params["language"] = language
    rows = await db.execute(
        text(
            # dynamic WHERE is built only from fixed clauses; values are bound
            "SELECT a.category_id, a.alias, a.language, "  # noqa: S608  # nosec B608
            "GREATEST(ts_rank_cd(a.tsv, plainto_tsquery(CAST(:ts_config AS regconfig), :query)), "
            " similarity(a.alias, :query)) AS score "
            "FROM category_aliases a "
            f"WHERE {' AND '.join(conditions)} "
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
