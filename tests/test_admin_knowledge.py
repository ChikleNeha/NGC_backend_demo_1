"""Admin knowledge document endpoints (spec 11, 12.2)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api import admin_knowledge
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import ComplaintEvent, KnowledgeDocument, StaffUser

pytestmark = pytest.mark.asyncio
ADMIN_TOKEN = "admin-token"


class FakeSessions:
    def __init__(self) -> None:
        self.principal = Principal(
            session_id=new_ulid(),
            subject_type="staff",
            subject_id="ADMIN-1",
            role="admin",
            department_ids=(),
            remember=False,
            device_hash=None,
            step_up_at=datetime.now(UTC),
            transport="bearer",
        )

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token != ADMIN_TOKEN:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principal


class FakeLimiter:
    async def hit(self, rules: object) -> SimpleNamespace:
        return SimpleNamespace(raise_if_blocked=lambda: None, headers=lambda: {})


@pytest.fixture
def sessions() -> FakeSessions:
    return FakeSessions()


@pytest_asyncio.fixture
async def db(migrated_url: str) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(migrated_url)
    async with engine.connect() as connection:
        transaction = await connection.begin()
        async with AsyncSession(
            bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
        ) as session:
            session.add(
                StaffUser(
                    staff_id="ADMIN-1",
                    email_hash="admin-knowledge-test",
                    email_enc=b"x",
                    email_key_id="v1",
                    role="admin",
                )
            )
            await session.commit()
            yield session
        await transaction.rollback()
    await engine.dispose()


@pytest_asyncio.fixture
async def client(
    db: AsyncSession,
    auth_settings: Settings,
    sessions: FakeSessions,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncClient]:
    settings = SimpleNamespace(
        knowledge_storage_dir=str(tmp_path),
        redis_cache_url="redis://localhost:6399/1",
    )
    monkeypatch.setattr(admin_knowledge, "get_settings", lambda: settings)
    monkeypatch.setattr(admin_knowledge, "enqueue_document", lambda document_id: None)

    async def no_purge(*args: object, **kwargs: object) -> int:
        return 0

    monkeypatch.setattr("app.domain.search.cache.purge_search_caches", no_purge)
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(admin_knowledge.router)
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=FakeLimiter(),  # type: ignore[arg-type]
        settings=auth_settings,
    )

    async def override_db() -> AsyncIterator[AsyncSession]:
        yield db

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


def auth_headers(key: str | None = None) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {ADMIN_TOKEN}",
        "Idempotency-Key": key or str(uuid.uuid4()),
    }


def upload_fields() -> dict[str, str]:
    return {
        "title": "Water FAQ",
        "doc_type": "faq",
        "language": "en",
        "acl": "public",
    }


def upload_files() -> dict[str, tuple[str, bytes, str]]:
    return {
        "file": (
            "faq.txt",
            b"Water leaks are repaired within three days.\n",
            "text/plain",
        )
    }


async def test_upload_requires_admin_step_up_and_records_audit_no_text(
    client: AsyncClient, sessions: FakeSessions, db: AsyncSession
) -> None:
    sessions.principal = replace(sessions.principal, step_up_at=None)
    denied = await client.post(
        "/v1/admin/knowledge/documents",
        data=upload_fields(),
        files=upload_files(),
        headers=auth_headers(),
    )
    assert denied.status_code == 403

    sessions.principal = replace(sessions.principal, role="officer", step_up_at=datetime.now(UTC))
    officer = await client.post(
        "/v1/admin/knowledge/documents",
        data=upload_fields(),
        files=upload_files(),
        headers=auth_headers(),
    )
    assert officer.status_code == 403

    sessions.principal = replace(sessions.principal, role="admin", step_up_at=datetime.now(UTC))
    uploaded = await client.post(
        "/v1/admin/knowledge/documents",
        data=upload_fields(),
        files=upload_files(),
        headers=auth_headers("upload-1"),
    )
    assert uploaded.status_code == 202
    body = uploaded.json()
    assert body["status"] == "uploaded"
    assert body["deduplicated"] is False
    assert "Water leaks" not in uploaded.text

    listed = await client.get(
        "/v1/admin/knowledge/documents", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}
    )
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 1 and items[0]["id"] == body["document_id"]
    assert "source" in items[0] and items[0]["source"] == "faq.txt"

    jobs = await client.get(
        "/v1/admin/knowledge/jobs", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}
    )
    assert jobs.status_code == 200
    assert jobs.json()[0]["job_id"] == body["job_id"]
    assert jobs.json()[0]["state"] == "queued"

    events = list(
        await db.scalars(
            select(ComplaintEvent).where(ComplaintEvent.action == "knowledge_uploaded")
        )
    )
    assert len(events) == 1
    assert "Water leaks" not in str(events[0].detail_json)


async def test_reindex_and_delete_cancel_chunks_and_are_idempotent(
    client: AsyncClient, db: AsyncSession
) -> None:
    uploaded = await client.post(
        "/v1/admin/knowledge/documents",
        data=upload_fields(),
        files=upload_files(),
        headers=auth_headers(),
    )
    assert uploaded.status_code == 202
    document_id = uploaded.json()["document_id"]
    async with db.begin():
        await db.execute(
            update(KnowledgeDocument)
            .where(KnowledgeDocument.id == document_id)
            .values(state="indexed")
        )
    reindexed = await client.post(
        "/v1/admin/knowledge/reindex",
        json={"all": True},
        headers=auth_headers("reindex-1"),
    )
    assert reindexed.status_code == 202
    assert reindexed.json()["queued"] == 1
    replay = await client.post(
        "/v1/admin/knowledge/reindex",
        json={"all": True},
        headers=auth_headers("reindex-1"),
    )
    assert replay.status_code == 202
    assert replay.json() == reindexed.json()

    deleted = await client.delete(
        f"/v1/admin/knowledge/documents/{document_id}", headers=auth_headers()
    )
    assert deleted.status_code == 200
    assert deleted.json()["documents_deleted"] >= 1
    missing = await client.get(
        f"/v1/admin/knowledge/documents/{document_id}",
        headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
    )
    assert missing.status_code == 200
    assert missing.json()["state"] == "deleted"
    absent = await client.delete(
        "/v1/admin/knowledge/documents/does-not-exist", headers=auth_headers()
    )
    assert absent.status_code == 404
