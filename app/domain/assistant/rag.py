"""Role-scoped retrieval augmented answer support for the assistant.

Public knowledge is retrieved for everyone; staff additionally search complaints within
their department scope, while a citizen searches only their own complaints. Top chunks
are passed to the context builder with source ids and versions. The caller enforces the
evidence floor before asking the model for a grounded, cited answer.

Retrieval results are cached in Redis for five minutes using the existing `cc:retrieval:`
prefix so `purge_search_caches` invalidates them. Staff case data and personal queries
are never cached.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.domain.assistant.context_builder import EvidenceChunk
from app.domain.assistant.messages import spoken_text
from app.domain.search.pipeline import EMBEDDING_DIM, EmbeddingBatch, EmbedFn
from app.domain.search.retrieval import KnowledgeHit, search_complaints, search_knowledge
from app.llm.gateway import embed as gateway_embed

CACHE_PREFIX = "cc:retrieval:rag:"
CACHE_TTL_SECONDS = 300
EVIDENCE_SCORE_FLOOR = 0.01
MAX_CHUNKS = 5

_PERSONAL = re.compile(
    r"\b(?:my|mine|own)\b|\bGRV-\d{3,8}\b|"
    r"(?:माझ|मेरा|मेरी|मेरे|तक्रार\s*क्रमांक)",
    re.IGNORECASE,
)


class GroundedAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reply: str
    citations: list[str] = Field(default_factory=list, max_length=10)


GROUNDED_INSTRUCTIONS = (
    "Answer using only the retrieved evidence above. Never guess or add facts that are "
    "not in the evidence. Cite the source ids in square brackets, for example [doc-id]. "
    'Reply JSON only with {"reply": "<answer>", "citations": ["<source id>"]}.'
)


@dataclass(frozen=True)
class RetrievalBundle:
    chunks: tuple[EvidenceChunk, ...]
    citations: tuple[str, ...]
    evidence_sufficient: bool
    index_version: int


def is_personal_query(query: str) -> bool:
    return bool(_PERSONAL.search(query))


async def _index_version(db: AsyncSession) -> int:
    value = await db.scalar(text("SELECT index_version FROM index_state WHERE id = 1"))
    return int(value or 0)


def _embed_for(db: AsyncSession, principal: Any, settings: Settings) -> EmbedFn:
    async def embed(texts: Any) -> EmbeddingBatch:
        result = await gateway_embed(
            texts=list(texts),
            route="embed",
            actor_id=principal.subject_id,
            actor_role="staff" if principal.role in ("officer", "admin") else "citizen",
            db=db,
            settings=settings,
        )
        if any(len(vector) != EMBEDDING_DIM for vector in result.vectors):
            # The default fake provider is 16-dimensional; fall back to lexical search.
            raise ValueError(f"embedding dimension is not {EMBEDDING_DIM}")
        return EmbeddingBatch(vectors=result.vectors, model=result.model)

    return embed


def _cache_key(
    *,
    query: str,
    acl_scope: str,
    role_scope: str,
    index_version: int,
    top_k: int,
) -> str:
    payload = json.dumps(
        {
            "query": query.strip().casefold(),
            "acl_scope": acl_scope,
            "role_scope": role_scope,
            "index_version": index_version,
            "top_k": top_k,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    digest = hashlib.sha256(payload.encode()).hexdigest()
    return f"{CACHE_PREFIX}{role_scope}:{index_version}:{digest}"


def _hit_to_dict(hit: KnowledgeHit) -> dict[str, Any]:
    return {
        "chunk_id": hit.chunk_id,
        "document_id": hit.document_id,
        "title": hit.title,
        "document_version": hit.document_version,
        "heading_path": hit.heading_path,
        "language": hit.language,
        "acl": hit.acl,
        "text": hit.text,
        "content_hash": hit.content_hash,
        "score": hit.score,
    }


def _hit_from_dict(data: dict[str, Any]) -> KnowledgeHit:
    return KnowledgeHit(
        chunk_id=str(data["chunk_id"]),
        document_id=str(data["document_id"]),
        title=str(data["title"]),
        document_version=int(data["document_version"]),
        heading_path=data.get("heading_path"),
        language=str(data["language"]),
        acl=str(data["acl"]),
        text=str(data["text"]),
        content_hash=str(data["content_hash"]),
        score=float(data["score"]),
    )


async def _cache_get(
    settings: Settings, key: str
) -> tuple[tuple[KnowledgeHit, ...], bool, bool] | None:
    url = getattr(settings, "redis_cache_url", None)
    if url is None:
        return None
    from app.redis_client import create_redis_client

    client = create_redis_client(url)
    try:
        raw = await client.get(key)
    except Exception:
        return None
    finally:
        await client.aclose()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        hits = tuple(_hit_from_dict(item) for item in data["hits"])
        return hits, bool(data["used_dense"]), bool(data["used_lexical"])
    except Exception:
        return None


async def _cache_set(
    settings: Settings,
    key: str,
    hits: tuple[KnowledgeHit, ...],
    *,
    used_dense: bool,
    used_lexical: bool,
) -> None:
    url = getattr(settings, "redis_cache_url", None)
    if url is None:
        return
    from app.redis_client import create_redis_client

    payload = json.dumps(
        {
            "hits": [_hit_to_dict(hit) for hit in hits],
            "used_dense": used_dense,
            "used_lexical": used_lexical,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    client = create_redis_client(url)
    try:
        await client.set(key, payload, ex=CACHE_TTL_SECONDS)
    except Exception:
        return
    finally:
        await client.aclose()


def _knowledge_source(hit: KnowledgeHit) -> str:
    return f"knowledge:{hit.document_id}:v{hit.document_version}:{hit.chunk_id}"


async def retrieve_evidence(
    db: AsyncSession,
    principal: Any,
    query: str,
    *,
    settings: Settings,
    embed_fn: EmbedFn | None = None,
    top_k: int = MAX_CHUNKS,
) -> RetrievalBundle:
    """Retrieve role-scoped evidence from public knowledge and permitted complaints."""
    role = principal.role
    is_staff = role in ("officer", "admin")
    acl_scope = "staff" if is_staff else "public"
    index_version = await _index_version(db)
    embed = embed_fn or _embed_for(db, principal, settings)

    allow_cache = (not is_staff) and not is_personal_query(query)
    key = _cache_key(
        query=query,
        acl_scope=acl_scope,
        role_scope=role,
        index_version=index_version,
        top_k=top_k,
    )
    knowledge_result = None
    if allow_cache:
        cached = await _cache_get(settings, key)
        if cached is not None:
            hits, _dense, _lex = cached
            knowledge_result = _knowledge_from_hits(hits, index_version, _dense, _lex)
    if knowledge_result is None:
        knowledge_result = await search_knowledge(
            db,
            query,
            acl_scope=acl_scope,
            top_k=top_k,
            embed_fn=embed,
        )
        if allow_cache and knowledge_result.hits:
            await _cache_set(
                settings,
                key,
                knowledge_result.hits,
                used_dense=knowledge_result.used_dense,
                used_lexical=knowledge_result.used_lexical,
            )

    complaint_hits = []
    if is_staff:
        if role == "admin":
            department_scope = None
        else:
            department_scope = tuple(getattr(principal, "department_ids", ()) or ())
        complaint_hits = await search_complaints(
            db,
            query=query,
            department_scope=department_scope,
            limit=top_k,
            embed_fn=embed,
        )
    else:
        complaint_hits = await search_complaints(
            db,
            query=query,
            department_scope=None,
            citizen_id=principal.subject_id,
            limit=top_k,
            embed_fn=embed,
        )

    chunks: list[EvidenceChunk] = []
    citations: list[str] = []
    for rank, hit in enumerate(knowledge_result.hits):
        source_id = _knowledge_source(hit)
        chunks.append(EvidenceChunk(text=hit.text, source_id=source_id, rank=rank))
        citations.append(source_id)
    base_rank = len(chunks)
    for offset, hit in enumerate(complaint_hits):
        if not hit.masked_snippet:
            continue
        source_id = f"complaint:{hit.public_id}:{hit.status}"
        chunks.append(
            EvidenceChunk(text=hit.masked_snippet, source_id=source_id, rank=base_rank + offset)
        )
        citations.append(source_id)

    top_chunks = tuple(sorted(chunks, key=lambda chunk: chunk.rank)[:MAX_CHUNKS])
    top_citations = tuple(chunk.source_id for chunk in top_chunks)
    sufficient = knowledge_result.evidence_sufficient or any(
        hit.score >= EVIDENCE_SCORE_FLOOR for hit in complaint_hits
    )
    return RetrievalBundle(
        chunks=top_chunks,
        citations=top_citations,
        evidence_sufficient=sufficient,
        index_version=knowledge_result.index_version,
    )


def _knowledge_from_hits(
    hits: tuple[KnowledgeHit, ...], index_version: int, used_dense: bool, used_lexical: bool
) -> Any:
    from app.domain.search.retrieval import KnowledgeResult

    return KnowledgeResult(
        hits=hits,
        index_version=index_version,
        used_dense=used_dense,
        used_lexical=used_lexical,
    )


def sanitize_citations(
    proposed: list[str],
    bundle: RetrievalBundle,
) -> list[str]:
    """Keep only citations that come from the retrieved bundle; never trust model ids."""
    allowed = set(bundle.citations)
    kept = [item for item in proposed if item in allowed]
    if not kept:
        kept = list(bundle.citations[:3])
    return kept


def attach_citations(reply: str, citations: list[str]) -> str:
    if not citations:
        return reply
    missing = [item for item in citations if item not in reply]
    if not missing:
        return reply
    return f"{reply}\nSources: {', '.join(missing)}"


def grounded_spoken_text(reply: str) -> str:
    return spoken_text(reply)
