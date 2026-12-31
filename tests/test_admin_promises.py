"""Phase 7 Slice B: admin promise ledger listing and daily head-hash export."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import admin_promises
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import Complaint, ComplaintEvent, Promise
from app.db.session import create_db_engine, create_session_factory
from app.domain.promises import export_promise_ledger

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
NOW = datetime(2026, 6, 2, 3, 30, tzinfo=UTC)
RAW_PHONE = "9876543210"
CLEAN = text("TRUNCATE complaints, complaint_events, promises CASCADE")


@pytest_asyncio.fixture
async def db(migrated_url: str) -> AsyncIterator[Sessions]:
    engine = create_db_engine(SecretStr(migrated_url))
    factory = create_session_factory(engine)
    async with engine.begin() as connection:
        await connection.execute(CLEAN)
    yield factory
    async with engine.begin() as connection:
        await connection.execute(CLEAN)
    await engine.dispose()


async def _seed_complaint(db: Sessions, public_id: str) -> str:
    complaint_id = new_ulid()
    async with db.begin() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id,
                language="en",
                input_mode="text",
                text_original_enc=b"sealed",
                text_key_id="v1",
                text_masked=f"Leak near {RAW_PHONE}",
                status="in_progress",
                filed_at=NOW - timedelta(days=1),
                status_changed_at=NOW - timedelta(days=1),
            )
        )
    return complaint_id


async def _seed_promise(
    db: Sessions,
    *,
    complaint_id: str,
    seq: int,
    kind: str,
    status: str,
    prev_hash: str,
    text_value: str | None = None,
) -> str:
    promise_id = new_ulid()
    promised_text = text_value or f"Update will be shared, call {RAW_PHONE}"
    async with db.begin() as session:
        session.add(
            Promise(
                promise_id=promise_id,
                seq=seq,
                complaint_id=complaint_id,
                kind=kind,
                text=promised_text,
                due_at=NOW + timedelta(days=2),
                status=status,
                resolved_at=NOW if status != "pending" else None,
                created_at=NOW - timedelta(hours=1),
                prev_hash=prev_hash,
                hash=f"hash-{promise_id}",
            )
        )
    return promise_id


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(self, token: str, role: str) -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type="staff",
            subject_id=new_ulid(),
            role=role,
            department_ids=(),
            remember=False,
            device_hash=None,
            step_up_at=None,
            transport="bearer",
        )

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token not in self.principals:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principals[token]


class FakeLimiter:
    async def hit(self, rules: object) -> SimpleNamespace:
        return SimpleNamespace(raise_if_blocked=lambda: None, headers=lambda: {})


async def test_admin_promise_list_filters_scope_and_masks(
    db: Sessions, auth_settings: Settings
) -> None:
    first = await _seed_complaint(db, "GRV-810001")
    second = await _seed_complaint(db, "GRV-810002")
    await _seed_promise(
        db, complaint_id=first, seq=1, kind="assignment", status="kept", prev_hash="genesis"
    )
    broken_id = await _seed_promise(
        db, complaint_id=first, seq=2, kind="first_update", status="broken", prev_hash="h1"
    )
    superseded_id = await _seed_promise(
        db, complaint_id=second, seq=1, kind="resolution", status="superseded", prev_hash="h1"
    )
    replacement_id = await _seed_promise(
        db, complaint_id=second, seq=2, kind="resolution", status="pending", prev_hash="h2"
    )

    sessions = FakeSessions()
    sessions.add("admin-token", "admin")
    sessions.add("officer-token", "officer")
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(admin_promises.router)
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=FakeLimiter(),  # type: ignore[arg-type]
        settings=auth_settings,
    )

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with db() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    admin = {"Authorization": "Bearer admin-token"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        forbidden = await client.get(
            "/v1/admin/promises", headers={"Authorization": "Bearer officer-token"}
        )
        assert forbidden.status_code == 403

        all_rows = await client.get("/v1/admin/promises", headers=admin)
        assert all_rows.status_code == 200
        assert len(all_rows.json()["items"]) == 4
        assert RAW_PHONE not in all_rows.text
        for item in all_rows.json()["items"]:
            assert "text" not in item
            assert "text_masked" in item
            assert item["status"] in {"pending", "kept", "broken", "superseded"}
            assert item["due_at"]
            assert "superseded_by" in item

        broken = await client.get("/v1/admin/promises?broken=true", headers=admin)
        assert [item["promise_id"] for item in broken.json()["items"]] == [broken_id]

        by_complaint = await client.get("/v1/admin/promises?complaint_id=GRV-810002", headers=admin)
        ids = {item["promise_id"] for item in by_complaint.json()["items"]}
        assert ids == {superseded_id, replacement_id}
        superseded = next(
            item for item in by_complaint.json()["items"] if item["promise_id"] == superseded_id
        )
        assert superseded["superseded_by"] == replacement_id

        by_kind = await client.get("/v1/admin/promises?kind=resolution", headers=admin)
        assert {item["promise_id"] for item in by_kind.json()["items"]} == {
            superseded_id,
            replacement_id,
        }

        paged = await client.get("/v1/admin/promises?limit=1&offset=1", headers=admin)
        assert paged.status_code == 200
        assert len(paged.json()["items"]) == 1
        assert paged.json()["limit"] == 1
        assert paged.json()["offset"] == 1


async def test_export_is_noop_when_unset(db: Sessions) -> None:
    async with db.begin() as session:
        report = await export_promise_ledger(session, path=None, now=NOW)
    assert report.exported is False
    assert report.path is None
    async with db.begin() as session:
        events = list(
            await session.scalars(
                select(ComplaintEvent).where(ComplaintEvent.action == "promise_ledger_exported")
            )
        )
        assert events == []


async def test_export_writes_head_hashes_once_and_no_raw_text(db: Sessions, tmp_path: Path) -> None:
    directory = tmp_path / "ledger"
    first = await _seed_complaint(db, "GRV-820001")
    second = await _seed_complaint(db, "GRV-820002")
    await _seed_promise(
        db, complaint_id=first, seq=1, kind="assignment", status="kept", prev_hash="genesis"
    )
    first_head = await _seed_promise(
        db, complaint_id=first, seq=2, kind="resolution", status="pending", prev_hash="h1"
    )
    second_head = await _seed_promise(
        db, complaint_id=second, seq=1, kind="assignment", status="superseded", prev_hash="genesis"
    )

    async with db.begin() as session:
        report = await export_promise_ledger(session, path=str(directory), now=NOW)
    assert report.exported is True
    assert report.chain_count == 2
    assert report.path is not None
    target = directory / "promise-ledger-2026-06-02.json"
    assert target.exists()
    content = target.read_text(encoding="utf-8")
    assert RAW_PHONE not in content
    payload = json.loads(content)
    assert payload["date"] == "2026-06-02"
    assert payload["exported_at"] == NOW.isoformat()
    assert payload["chain_count"] == 2
    by_complaint = {item["complaint_id"]: item for item in payload["chains"]}
    assert by_complaint[first]["head_hash"] == f"hash-{first_head}"
    assert by_complaint[first]["seq"] == 2
    assert by_complaint[second]["head_hash"] == f"hash-{second_head}"

    async with db.begin() as session:
        events = list(
            await session.scalars(
                select(ComplaintEvent).where(ComplaintEvent.action == "promise_ledger_exported")
            )
        )
        assert len(events) == 1
        detail = events[0].detail_json
        assert detail is not None
        assert detail["date"] == "2026-06-02"
        assert detail["head_hash"] == payload["head_hash"]
        assert RAW_PHONE not in json.dumps(detail)

    # Same day rerun does not rewrite the file or duplicate the audit event.
    async with db.begin() as session:
        rerun = await export_promise_ledger(
            session, path=str(directory), now=NOW + timedelta(hours=1)
        )
    assert rerun.exported is False
    assert rerun.skipped_existing is True
    assert target.read_text(encoding="utf-8") == content
    async with db.begin() as session:
        events = list(
            await session.scalars(
                select(ComplaintEvent).where(ComplaintEvent.action == "promise_ledger_exported")
            )
        )
        assert len(events) == 1

    # A new day gets its own file.
    async with db.begin() as session:
        next_day = await export_promise_ledger(
            session, path=str(directory), now=NOW + timedelta(days=1)
        )
    assert next_day.exported is True
    assert (directory / "promise-ledger-2026-06-03.json").exists()

    # A file path setting also keeps one file per day.
    file_target = tmp_path / "export.json"
    async with db.begin() as session:
        as_file = await export_promise_ledger(session, path=str(file_target), now=NOW)
    assert as_file.exported is True
    assert (file_target.parent / "export-2026-06-02.json").exists()
    assert not file_target.exists()
