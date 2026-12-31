"""Knowledge document pipeline: parse, chunk, diff, embed, index (spec 11.2).

Every step commits its state. The indexing step is one transaction: new chunks become
active and the previous active version becomes superseded atomically. A failed step
never hides the previous active version.
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import structlog
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.db.models import Complaint, IndexJob, KnowledgeDocument
from app.domain.audit import append_event
from app.domain.search.chunking import CHUNKER_VERSION, Chunk, chunk_sections, diff_plan
from app.domain.search.parsing import PARSER_VERSION, parse_document
from app.domain.search.storage import read_document
from app.llm.gateway import embed as gateway_embed

logger = structlog.get_logger(__name__)

EMBEDDING_DIM = 1024
EMBED_BATCH_SIZE = 64


@dataclass(frozen=True)
class EmbeddingBatch:
    vectors: tuple[tuple[float, ...], ...]
    model: str


type EmbedFn = Callable[[Sequence[str]], Awaitable[EmbeddingBatch]]
type SessionFactory = async_sessionmaker[AsyncSession]


async def default_embedder(texts: Sequence[str]) -> EmbeddingBatch:
    result = await gateway_embed(
        texts=list(texts),
        actor_id="system:indexer",
        actor_role="staff",
    )
    return EmbeddingBatch(vectors=result.vectors, model=result.model)


def vector_literal(values: Sequence[float]) -> str:
    return "[" + ",".join(f"{value:.7f}" for value in values) + "]"


def _validate_vector(values: Sequence[float]) -> tuple[float, ...]:
    if len(values) != EMBEDDING_DIM:
        raise ValueError(f"embedding has dimension {len(values)}, expected {EMBEDDING_DIM}")
    if any(not math.isfinite(value) for value in values):
        raise ValueError("embedding contains a non-finite value")
    return tuple(values)


def _hash_key(content_hash: str) -> str:
    return content_hash


async def _set_state(
    factory: SessionFactory,
    document_id: str,
    state: str,
    **fields: object,
) -> KnowledgeDocument | None:
    async with factory.begin() as db:
        document = await db.get(KnowledgeDocument, document_id)
        if document is None:
            return None
        document.state = state
        document.updated_at = datetime.now(UTC)
        for name, value in fields.items():
            setattr(document, name, value)
        return document


async def _load_cache(
    db: AsyncSession,
    hashes: Sequence[str],
    model: str,
) -> dict[str, str]:
    if not hashes:
        return {}
    rows = await db.execute(
        text(
            "SELECT content_hash, vector::text FROM embedding_cache "
            "WHERE model = :model AND dim = :dim AND content_hash = ANY(:hashes)"
        ),
        {"model": model, "dim": EMBEDDING_DIM, "hashes": list(hashes)},
    )
    return {str(row[0]): str(row[1]) for row in rows}


async def _load_previous(
    db: AsyncSession, document: KnowledgeDocument
) -> tuple[KnowledgeDocument | None, dict[str, str]]:
    previous = await db.scalar(
        select(KnowledgeDocument)
        .where(
            KnowledgeDocument.document_key == document.document_key,
            KnowledgeDocument.id != document.id,
            KnowledgeDocument.state == "indexed",
        )
        .order_by(KnowledgeDocument.version.desc())
        .limit(1)
    )
    if previous is None:
        return None, {}
    rows = await db.execute(
        text(
            "SELECT content_hash, embedding::text FROM knowledge_chunks "
            "WHERE document_id = :document_id AND active AND embedding IS NOT NULL"
        ),
        {"document_id": previous.id},
    )
    vectors = {str(row[0]): str(row[1]) for row in rows}
    return previous, vectors


async def _embed_missing(
    db: AsyncSession,
    chunks: Sequence[Chunk],
    missing_hashes: Sequence[str],
    *,
    model: str,
    embed_fn: EmbedFn,
) -> dict[str, str]:
    by_hash: dict[str, Chunk] = {}
    for chunk in chunks:
        by_hash.setdefault(chunk.content_hash, chunk)
    vectors: dict[str, str] = {}
    pending = [h for h in missing_hashes if h not in vectors]
    for start in range(0, len(pending), EMBED_BATCH_SIZE):
        batch_hashes = pending[start : start + EMBED_BATCH_SIZE]
        texts = [f"{by_hash[h].heading_path}\n{by_hash[h].text}".strip() for h in batch_hashes]
        result = await embed_fn(texts)
        if len(result.vectors) != len(batch_hashes):
            raise ValueError("embedding batch size mismatch")
        for content_hash, vector in zip(batch_hashes, result.vectors, strict=True):
            validated = _validate_vector(vector)
            literal = vector_literal(validated)
            vectors[content_hash] = literal
            await db.execute(
                text(
                    (
                        # EMBEDDING_DIM is a code constant; values are bound
                        "INSERT INTO embedding_cache (content_hash, model, dim, vector) "
                        "VALUES (:hash, :model, :dim, CAST(:vector AS halfvec(__DIM__))) "
                        "ON CONFLICT (content_hash, model, dim) DO NOTHING"
                    ).replace("__DIM__", str(EMBEDDING_DIM))  # nosec B608
                ),
                {
                    "hash": _hash_key(content_hash),
                    "model": result.model or model,
                    "dim": EMBEDDING_DIM,
                    "vector": literal,
                },
            )
        await db.flush()
    return vectors


async def _index_chunks(
    factory: SessionFactory,
    document_id: str,
    chunks: Sequence[Chunk],
    vectors: dict[str, str],
    *,
    model: str,
    previous_document_id: str | None,
    reused: int,
    trace_id: str | None = None,
) -> int:
    async with factory.begin() as db:
        document = await db.get(KnowledgeDocument, document_id)
        if document is None:
            raise LookupError("knowledge document not found")
        # Idempotent retry of this step: clear any rows this document already wrote.
        await db.execute(
            text("DELETE FROM knowledge_chunks WHERE document_id = :document_id"),
            {"document_id": document_id},
        )
        if previous_document_id is not None:
            await db.execute(
                text("UPDATE knowledge_chunks SET active = false WHERE document_id = :document_id"),
                {"document_id": previous_document_id},
            )
            await db.execute(
                text(
                    "UPDATE knowledge_documents SET state = 'superseded', updated_at = now() "
                    "WHERE id = :document_id AND state = 'indexed'"
                ),
                {"document_id": previous_document_id},
            )
            await db.execute(
                text("UPDATE knowledge_documents SET superseded_by = :new_id WHERE id = :old_id"),
                {"new_id": document_id, "old_id": previous_document_id},
            )

        for chunk in chunks:
            vector = vectors.get(chunk.content_hash)
            await db.execute(
                text(
                    (
                        # EMBEDDING_DIM is a code constant; values are bound
                        "INSERT INTO knowledge_chunks "
                        "(chunk_id, document_id, document_version, position, heading_path, text, "
                        " token_count, language, content_hash, embedding, acl, active) "
                        "VALUES (:chunk_id, :document_id, :document_version, :position, "
                        " :heading_path, :text, :token_count, :language, :content_hash, "
                        " CAST(:embedding AS halfvec(__DIM__)), :acl, true)"
                    ).replace("__DIM__", str(EMBEDDING_DIM))  # nosec B608
                ),
                {
                    "chunk_id": f"{document_id}:{chunk.position:06d}",
                    "document_id": document_id,
                    "document_version": document.version,
                    "position": chunk.position,
                    "heading_path": chunk.heading_path,
                    "text": chunk.text,
                    "token_count": chunk.token_count,
                    "language": chunk.language,
                    "content_hash": chunk.content_hash,
                    "embedding": vector,
                    "acl": document.acl,
                },
            )

        document.state = "indexed"
        document.indexed_at = datetime.now(UTC)
        document.updated_at = datetime.now(UTC)
        document.embedding_model = model
        document.embedding_dim = EMBEDDING_DIM
        document.error_code = None

        index_version = await db.scalar(
            text(
                "UPDATE index_state SET index_version = index_version + 1, "
                "embedding_model = :model, embedding_dim = :dim, updated_at = now() "
                "WHERE id = 1 RETURNING index_version"
            ),
            {"model": model, "dim": EMBEDDING_DIM},
        )
        if index_version is None:
            index_version = await db.scalar(
                text(
                    "INSERT INTO index_state (id, index_version, embedding_model, embedding_dim) "
                    "VALUES (1, 1, :model, :dim) RETURNING index_version"
                ),
                {"model": model, "dim": EMBEDDING_DIM},
            )
        await db.execute(
            update(IndexJob)
            .where(IndexJob.document_id == document_id, IndexJob.state.in_(("queued", "running")))
            .values(
                state="done",
                finished_at=datetime.now(UTC),
                error_code=None,
            )
        )
        await append_event(
            db,
            complaint_id=None,
            actor_type="system",
            actor_id="indexer",
            action="knowledge_indexed",
            detail={
                "document_id": document_id,
                "version": document.version,
                "chunks": len(chunks),
                "reused_vectors": reused,
                "index_version": int(index_version),
            },
            trace_id=trace_id,
        )
        return int(index_version)


async def run_document_pipeline(
    factory: SessionFactory,
    document_id: str,
    *,
    embed_fn: EmbedFn | None = None,
    settings: Settings | None = None,
    model: str | None = None,
    trace_id: str | None = None,
) -> dict[str, int]:
    """Run all steps for one uploaded document version."""
    active_settings = settings or get_settings()
    embed = embed_fn or default_embedder
    started = datetime.now(UTC)

    async with factory() as db:
        document = await db.get(KnowledgeDocument, document_id)
    if document is None:
        raise LookupError("knowledge document not found")
    if document.state in ("indexed", "superseded", "deleted"):
        raise ValueError(f"document is already {document.state}")

    await _set_state(factory, document_id, "parsing", error_code=None, parser_version="1")
    async with factory() as db:
        await db.execute(
            update(IndexJob)
            .where(IndexJob.document_id == document_id)
            .values(state="running", started_at=started)
        )
        await db.commit()
    logger.info("knowledge.parse_started", document_id=document_id)

    try:
        raw = read_document(active_settings, document.storage_key)
        sections = parse_document(raw, document.source, document.language)
        if not sections:
            raise ValueError("parser produced no text")
        await _set_state(
            factory,
            document_id,
            "chunking",
            parser_version=PARSER_VERSION,
            chunker_version=CHUNKER_VERSION,
        )

        chunks = chunk_sections(sections)
        if not chunks:
            raise ValueError("chunker produced no chunks")

        await _set_state(factory, document_id, "embedding")
        embedding_model = model or active_settings.model_embed or "fake"
        async with factory() as db:
            previous, previous_vectors = await _load_previous(db, document)
            previous_hashes = list(previous_vectors)
            plan = diff_plan(previous_hashes, chunks)
            cached = await _load_cache(db, list(plan.to_embed_hashes), embedding_model)
            vectors: dict[str, str] = {}
            for content_hash in plan.reused_hashes:
                if content_hash in previous_vectors:
                    vectors[content_hash] = previous_vectors[content_hash]
            for content_hash, vector in cached.items():
                vectors[content_hash] = vector
            missing = [h for h in plan.to_embed_hashes if h not in vectors]
            fresh = await _embed_missing(
                db,
                chunks,
                missing,
                model=embedding_model,
                embed_fn=embed,
            )
            vectors.update(fresh)
            # Cache vectors reused from the previous version too.
            for content_hash in plan.reused_hashes:
                if content_hash in vectors:
                    await db.execute(
                        text(
                            (
                                # EMBEDDING_DIM is a code constant; values are bound
                                "INSERT INTO embedding_cache (content_hash, model, dim, vector) "
                                "VALUES (:hash, :model, :dim, "
                                "CAST(:vector AS halfvec(__DIM__))) "
                                "ON CONFLICT (content_hash, model, dim) DO NOTHING"
                            ).replace("__DIM__", str(EMBEDDING_DIM))  # nosec B608
                        ),
                        {
                            "hash": content_hash,
                            "model": embedding_model,
                            "dim": EMBEDDING_DIM,
                            "vector": vectors[content_hash],
                        },
                    )
            await db.commit()
            previous_id = previous.id if previous is not None else None
            reused_count = sum(1 for c in chunks if c.content_hash in plan.reused_hashes)

        await _set_state(factory, document_id, "indexing")
        index_version = await _index_chunks(
            factory,
            document_id,
            chunks,
            vectors,
            model=embedding_model,
            previous_document_id=previous_id,
            reused=reused_count,
            trace_id=trace_id,
        )
        logger.info(
            "knowledge.indexed",
            document_id=document_id,
            chunks=len(chunks),
            reused_vectors=reused_count,
            index_version=index_version,
        )
        return {
            "chunks": len(chunks),
            "reused_vectors": reused_count,
            "index_version": index_version,
        }
    except Exception as error:
        logger.warning(
            "knowledge.pipeline_step_failed",
            document_id=document_id,
            error=type(error).__name__,
        )
        raise


async def mark_failed(
    factory: SessionFactory,
    document_id: str,
    error_code: str,
    *,
    trace_id: str | None = None,
) -> None:
    """Mark a document failed without touching the previous active version."""
    async with factory.begin() as db:
        document = await db.get(KnowledgeDocument, document_id)
        if document is None:
            return
        if document.state not in ("indexed", "superseded", "deleted"):
            document.state = "failed"
            document.error_code = error_code[:120]
            document.updated_at = datetime.now(UTC)
        await db.execute(
            update(IndexJob)
            .where(IndexJob.document_id == document_id, IndexJob.state.in_(("queued", "running")))
            .values(
                state="failed",
                finished_at=datetime.now(UTC),
                error_code=error_code[:120],
            )
        )
        await append_event(
            db,
            complaint_id=None,
            actor_type="system",
            actor_id="indexer",
            action="knowledge_failed",
            detail={"document_id": document_id, "error_code": error_code[:120]},
            trace_id=trace_id,
        )
    logger.error("knowledge.index_failed", document_id=document_id, error_code=error_code[:120])


async def recompute_complaint_embedding(
    db: AsyncSession,
    complaint_id: str,
    text_masked: str,
    *,
    embed_fn: EmbedFn,
    model: str,
) -> bool:
    """Embed masked complaint text only when its content hash changed."""
    from hashlib import sha256

    from app.domain.masking import mask_text

    text_masked = mask_text(text_masked)
    content_hash = sha256(text_masked.encode()).hexdigest()
    existing = await db.scalar(
        select(Complaint.embedding_hash).where(Complaint.complaint_id == complaint_id)
    )
    if existing == content_hash:
        return False
    result = await embed_fn([text_masked])
    if len(result.vectors) != 1:
        raise ValueError("embedding batch size mismatch")
    vector = vector_literal(_validate_vector(result.vectors[0]))
    await db.execute(
        text(
            (
                # EMBEDDING_DIM is a code constant; values are bound
                "UPDATE complaints SET embedding = CAST(:vector AS halfvec(__DIM__)), "
                "embedding_hash = :hash, embedding_model = :model WHERE complaint_id = "
                ":complaint_id"
            ).replace("__DIM__", str(EMBEDDING_DIM))  # nosec B608
        ),
        {
            "vector": vector,
            "hash": content_hash,
            "model": result.model or model,
            "complaint_id": complaint_id,
        },
    )
    return True


__all__ = [
    "EmbedFn",
    "EmbeddingBatch",
    "default_embedder",
    "mark_failed",
    "recompute_complaint_embedding",
    "run_document_pipeline",
    "vector_literal",
]
