"""Opt-in live embedding evaluation: recall@5 and MRR per language (en/mr/hi).

Skipped without a real embedding model. Unit determinism is covered by the fake/toy
embedding tests; this file proves retrieval quality with the configured embed model.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.llm as llm
from app.auth.crypto import new_ulid
from app.config import Settings
from app.db.models import IndexJob, KnowledgeDocument
from app.db.session import create_db_engine, create_session_factory
from app.domain.search.pipeline import EmbeddingBatch, run_document_pipeline
from app.domain.search.retrieval import search_knowledge
from app.domain.search.storage import store_document

pytestmark = pytest.mark.live_llm

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
async def live_search_factory(migrated_url: str) -> AsyncIterator[Sessions]:
    engine = create_db_engine(SecretStr(migrated_url))
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "TRUNCATE knowledge_chunks, knowledge_documents, index_jobs, embedding_cache"
                " CASCADE"
            )
        )
        await connection.execute(text("UPDATE index_state SET index_version = 0"))
    yield create_session_factory(engine)
    await engine.dispose()


async def _add_doc(
    factory: Sessions,
    settings: Settings,
    *,
    title: str,
    content: str,
    language: str,
    filename: str,
) -> str:
    data = content.encode()
    sha = hashlib.sha256(data).hexdigest()
    key = store_document(settings, sha, data)
    document_id = new_ulid()
    async with factory.begin() as db:
        db.add(
            KnowledgeDocument(
                id=document_id,
                document_key=f"live-{document_id}",
                title=title,
                doc_type="policy",
                language=language,
                acl="public",
                version=1,
                state="uploaded",
                sha256=sha,
                source=filename,
                storage_key=key,
                size_bytes=len(data),
            )
        )
        await db.flush()
        db.add(
            IndexJob(
                job_id=new_ulid(),
                document_id=document_id,
                kind="index",
                state="queued",
                created_at=datetime.now(UTC),
            )
        )
    return document_id


async def test_live_embedding_recall_and_mrr_per_language(
    live_search_factory: Sessions, live_llm_settings: Settings
) -> None:
    settings = live_llm_settings
    if not settings.model_embed:
        pytest.skip("MODEL_EMBED is not configured")

    async def embed_fn(texts: Sequence[str]) -> EmbeddingBatch:
        result = await llm.embed(
            texts=list(texts),
            route="embed",
            actor_id="system:live-eval",
            actor_role="staff",
            settings=settings,
        )
        return EmbeddingBatch(vectors=result.vectors, model=result.model)

    corpus: list[tuple[str, str, str, str]] = [
        (
            "water",
            "Water pipeline repair and leaking tap complaint process.",
            "en",
            "water pipeline leak repair",
        ),
        (
            "roads",
            "Road pothole repair and street maintenance complaint process.",
            "en",
            "pothole road repair",
        ),
        (
            "garbage",
            "Garbage collection and waste pickup complaint process.",
            "en",
            "garbage waste pickup",
        ),
        ("water-mr", "पाणी नळ दुरुस्ती आणि पाणी गळती तक्रार प्रक्रिया.", "mr", "पाणी नळ दुरुस्ती"),
        ("roads-mr", "रस्ता खड्डे दुरुस्ती आणि रस्ता देखभाल तक्रार प्रक्रिया.", "mr", "रस्ता खड्डे दुरुस्ती"),
        ("garbage-mr", "कचरा संकलन आणि कचरा उचल तक्रार प्रक्रिया.", "mr", "कचरा संकलन"),
        ("water-hi", "पानी पाइप मरम्मत और पानी रिसाव शिकायत प्रक्रिया.", "hi", "पानी पाइप मरम्मत"),
        ("roads-hi", "सड़क गड्ढे मरम्मत और सड़क रखरखाव शिकायत प्रक्रिया.", "hi", "सड़क गड्ढे मरम्मत"),
        ("garbage-hi", "कचरा संग्रह और कचरा उठान शिकायत प्रक्रिया.", "hi", "कचरा संग्रह"),
    ]
    by_title: dict[str, str] = {}
    for title, content, language, _query in corpus:
        document_id = await _add_doc(
            live_search_factory,
            settings,
            title=title,
            content=content,
            language=language,
            filename=f"{title}.md",
        )
        await run_document_pipeline(
            live_search_factory,
            document_id,
            embed_fn=embed_fn,
            settings=settings,
            model=settings.model_embed or "embed",
        )
        by_title[title] = document_id

    async with live_search_factory() as db:
        for language in ("en", "mr", "hi"):
            cases = [case for case in corpus if case[2] == language]
            recalls: list[float] = []
            reciprocal_ranks: list[float] = []
            for title, _content, _lang, query in cases:
                result = await search_knowledge(
                    db,
                    query,
                    acl_scope="public",
                    language=language,
                    top_k=5,
                    embed_fn=embed_fn,
                )
                ranked_ids = [hit.document_id for hit in result.hits]
                target = by_title[title]
                rank = ranked_ids.index(target) + 1 if target in ranked_ids else None
                recalls.append(1.0 if rank is not None and rank <= 5 else 0.0)
                reciprocal_ranks.append(1.0 / rank if rank is not None else 0.0)
            recall_at_5 = sum(recalls) / len(recalls)
            mrr = sum(reciprocal_ranks) / len(reciprocal_ranks)
            assert recall_at_5 >= 0.5, f"{language} recall@5={recall_at_5}"
            assert mrr >= 0.3, f"{language} MRR={mrr}"
