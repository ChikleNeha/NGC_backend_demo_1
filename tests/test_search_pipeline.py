"""Integration tests: document pipeline diff, retrieval recall@5, ACL isolation."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.crypto import new_ulid
from app.config import Environment, Settings
from app.db.models import IndexJob, KnowledgeDocument
from app.db.session import create_db_engine, create_session_factory
from app.domain.search.pipeline import (
    EmbeddingBatch,
    run_document_pipeline,
)
from app.domain.search.retrieval import search_complaints, search_knowledge
from app.domain.search.storage import store_document

TOKEN = re.compile(r"[\w\u0900-\u097F]+")


class ToyEmbedder:
    """Deterministic bag-of-tokens hasher for retrieval evaluation without a model."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def __call__(self, texts: Sequence[str]) -> EmbeddingBatch:
        self.calls.append(list(texts))
        vectors: list[tuple[float, ...]] = []
        for value in texts:
            vector = [0.0] * 2048
            for token in TOKEN.findall(value.lower()):
                digest = hashlib.sha256(token.encode()).digest()
                index = int.from_bytes(digest[:4], "big") % 2048
                vector[index] += 1.0
            norm = math.sqrt(sum(item * item for item in vector)) or 1.0
            vectors.append(tuple(item / norm for item in vector))
        return EmbeddingBatch(vectors=tuple(vectors), model="toy")


@pytest.fixture
async def search_factory(migrated_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_db_engine(SecretStr(migrated_url))
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "TRUNCATE knowledge_chunks, knowledge_documents, index_jobs, embedding_cache "
                "CASCADE"
            )
        )
        await connection.execute(text("UPDATE index_state SET index_version = 0"))
    yield create_session_factory(engine)
    await engine.dispose()


def make_settings(tmp_path: object) -> Settings:
    return Settings.model_construct(
        env=Environment.LOCAL,
        model_embed="toy",
        knowledge_storage_dir=str(tmp_path),
        redis_cache_url=SecretStr("redis://localhost:6379/1"),
    )


async def add_document(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    title: str,
    content: str,
    filename: str,
    acl: str = "public",
    language: str = "en",
    document_key: str | None = None,
    version: int = 1,
) -> str:
    data = content.encode()
    sha = hashlib.sha256(data).hexdigest()
    key = store_document(settings, sha, data)
    document_id = new_ulid()
    now = datetime.now(UTC)
    async with factory.begin() as db:
        db.add(
            KnowledgeDocument(
                id=document_id,
                document_key=document_key or f"key-{title}",
                title=title,
                doc_type="policy",
                language=language,
                acl=acl,
                version=version,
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
                created_at=now,
            )
        )
    return document_id


async def test_version_diff_reuses_unchanged_vectors_and_supersedes_atomically(
    search_factory: async_sessionmaker[AsyncSession], tmp_path: object
) -> None:
    settings = make_settings(tmp_path)
    embedder = ToyEmbedder()
    document_key = "policy-water"
    old_content = (
        "# Water\n\n## Repairs\n\nUnchanged paragraph about leaking water pipeline repair.\n\n"
        "## Tanker\n\nOld paragraph about drainage complaints."
    )
    new_content = (
        "# Water\n\n## Repairs\n\nUnchanged paragraph about leaking water pipeline repair.\n\n"
        "## Tanker\n\nNew paragraph about street light complaints."
    )
    first_id = await add_document(
        search_factory,
        settings,
        title="Water",
        content=old_content,
        filename="water.md",
        document_key=document_key,
    )
    result_one = await run_document_pipeline(
        search_factory,
        first_id,
        embed_fn=embedder,
        settings=settings,
        model="toy",
    )
    assert result_one["index_version"] == 1
    async with search_factory() as db:
        old_rows = (
            await db.execute(
                text(
                    "SELECT content_hash, embedding::text FROM knowledge_chunks "
                    "WHERE document_id = :id"
                ),
                {"id": first_id},
            )
        ).all()
    old_vectors = {str(row[0]): str(row[1]) for row in old_rows}
    assert len(old_vectors) >= 2

    embedder.calls.clear()
    second_id = await add_document(
        search_factory,
        settings,
        title="Water",
        content=new_content,
        filename="water.md",
        document_key=document_key,
        version=2,
    )
    result_two = await run_document_pipeline(
        search_factory,
        second_id,
        embed_fn=embedder,
        settings=settings,
        model="toy",
    )
    assert result_two["index_version"] == 2
    assert result_two["reused_vectors"] >= 1
    embedded_texts = [value for call in embedder.calls for value in call]
    assert not any("Unchanged paragraph" in value for value in embedded_texts)

    async with search_factory() as db:
        old_state = await db.scalar(
            text("SELECT state FROM knowledge_documents WHERE id = :id"), {"id": first_id}
        )
        new_state = await db.scalar(
            text("SELECT state FROM knowledge_documents WHERE id = :id"), {"id": second_id}
        )
        old_active = await db.scalar(
            text("SELECT count(*) FROM knowledge_chunks WHERE document_id = :id AND active"),
            {"id": first_id},
        )
        new_vectors = (
            await db.execute(
                text(
                    "SELECT content_hash, embedding::text FROM knowledge_chunks "
                    "WHERE document_id = :id"
                ),
                {"id": second_id},
            )
        ).all()
    assert old_state == "superseded"
    assert new_state == "indexed"
    assert old_active == 0
    new_map = {str(row[0]): str(row[1]) for row in new_vectors}
    for content_hash, vector in new_map.items():
        if content_hash in old_vectors:
            assert vector == old_vectors[content_hash]


async def test_retrieval_recall_at_5_per_language_and_acl_isolation(
    search_factory: async_sessionmaker[AsyncSession], tmp_path: object
) -> None:
    settings = make_settings(tmp_path)
    embedder = ToyEmbedder()
    docs = [
        (
            "Water emergency",
            "# Water\n\nWater pipeline repair and emergency drinking water tanker request.",
            "en",
            "public",
        ),
        (
            "पाणी तक्रार",
            "# पाणी\n\nपाणी पुरवठा नळ दुरुस्ती आणि पाण्याची तक्रार निवारण प्रक्रिया.",
            "mr",
            "public",
        ),
        (
            "पानी शिकायत",
            "# पानी\n\nपानी आपूर्ति पाइप मरम्मत और शिकायत निवारण प्रक्रिया.",
            "hi",
            "public",
        ),
        (
            "Staff checklist",
            "# Internal\n\nInternal escalation checklist for pipeline repair.",
            "en",
            "staff",
        ),
    ]
    ids: dict[str, str] = {}
    for title, content, language, acl in docs:
        document_id = await add_document(
            search_factory,
            settings,
            title=title,
            content=content,
            filename=f"{abs(hash(title))}.md",
            acl=acl,
            language=language,
        )
        await run_document_pipeline(
            search_factory,
            document_id,
            embed_fn=embedder,
            settings=settings,
            model="toy",
        )
        ids[title] = document_id

    eval_set = [
        ("Water emergency", "water pipeline repair emergency tanker", "en"),
        ("पाणी तक्रार", "पाणी नळ दुरुस्ती तक्रार", "mr"),
        ("पानी शिकायत", "पानी पाइप मरम्मत शिकायत", "hi"),
    ]
    recalled = 0
    async with search_factory() as db:
        for title, query, language in eval_set:
            result = await search_knowledge(
                db,
                query,
                acl_scope="public",
                language=language,
                top_k=5,
                embed_fn=embedder,
            )
            assert ids[title] in {hit.document_id for hit in result.hits}
            recalled += 1
        assert recalled / len(eval_set) == 1.0
        await db.rollback()

        public_result = await search_knowledge(
            db,
            "internal escalation checklist",
            acl_scope="public",
            language="en",
            top_k=5,
            embed_fn=embedder,
        )
        assert ids["Staff checklist"] not in {hit.document_id for hit in public_result.hits}
        await db.rollback()

        staff_result = await search_knowledge(
            db,
            "internal escalation checklist",
            acl_scope="staff",
            language="en",
            top_k=5,
            embed_fn=embedder,
        )
        assert ids["Staff checklist"] in {hit.document_id for hit in staff_result.hits}


async def test_complaint_search_filters_department_inside_sql(
    search_factory: async_sessionmaker[AsyncSession], tmp_path: object
) -> None:
    embedder = ToyEmbedder()
    async with search_factory.begin() as db:
        await db.execute(
            text(
                "INSERT INTO departments (department_id, name) "
                "VALUES ('D1','Water'), ('D2','Roads')"
            )
        )
        await db.execute(
            text(
                "INSERT INTO complaints (complaint_id, public_id, language, input_mode, "
                "text_original_enc, text_key_id, text_masked, status, department_id, "
                "filed_at, status_changed_at) VALUES "
                "('c1','GRV-1','en','text',decode('00','hex'),'v1',"
                "'water leak in street','submitted','D1',now(),now()),"
                "('c2','GRV-2','en','text',decode('00','hex'),'v1',"
                "'water leak in street','submitted','D2',now(),now())"
            )
        )
        await db.execute(
            text(
                "INSERT INTO categories (category_id, category, responsible_department_id, "
                "sla_days) VALUES ('cat1','Water','D1',3) ON CONFLICT DO NOTHING"
            )
        )
    async with search_factory() as db:
        hits = await search_complaints(
            db,
            query="water leak",
            department_scope=("D1",),
            embed_fn=embedder,
        )
        assert [hit.public_id for hit in hits] == ["GRV-1"]
        assert hits[0].masked_snippet == "water leak in street"
