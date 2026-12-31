"""Phase 7 Slice E: admin audit read, filtering and hash-chain verification."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import admin_audit
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import Complaint, ComplaintEvent
from app.db.session import create_db_engine, create_session_factory
from app.domain.audit import append_event

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
CLEAN = text("TRUNCATE complaint_events, complaints CASCADE")


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(self, token: str, subject_id: str, role: str) -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type="staff",
            subject_id=subject_id,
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


@pytest_asyncio.fixture
async def client(
    db: Sessions, auth_settings: Settings
) -> AsyncIterator[tuple[AsyncClient, FakeSessions]]:
    sessions = FakeSessions()
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(admin_audit.router)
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
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http, sessions


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def add_complaint(db: Sessions) -> tuple[str, str]:
    complaint_id = new_ulid()
    public_id = f"GRV-{new_ulid()[-8:]}"
    async with db.begin() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id,
                language="en",
                input_mode="text",
                text_original_enc=b"x",
                text_key_id="v1",
                text_masked="masked",
                status="assigned",
                filed_at=datetime.now(UTC) - timedelta(hours=1),
            )
        )
    return complaint_id, public_id


async def test_audit_requires_admin_scope(
    client: tuple[AsyncClient, FakeSessions],
) -> None:
    http, sessions = client
    sessions.add("admin", "A1", "admin")
    sessions.add("officer", "O1", "officer")

    assert (await http.get("/v1/admin/audit", headers=bearer("officer"))).status_code == 403
    assert (await http.post("/v1/admin/audit/verify", headers=bearer("officer"))).status_code == 403
    assert (await http.get("/v1/admin/audit", headers=bearer("admin"))).status_code == 200


async def test_audit_list_filters_paginates_and_never_returns_raw_reason(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
) -> None:
    http, sessions = client
    sessions.add("admin", "A1", "admin")
    complaint_id, public_id = await add_complaint(db)

    async with db.begin() as session:
        system_event = await append_event(
            session,
            complaint_id=None,
            actor_type="admin",
            actor_id="A1",
            action="staff_role_changed",
            reason="RAW-SYSTEM-REASON",
            detail={
                "staff_id": "S1",
                "reason": "raw detail reason",
                "email": "person@civic.test",
                "token": "secret-token",
                "reason_hmac": "safe-hmac",
                "nested": {"secret": "hidden"},  # type: ignore[dict-item]
            },
        )
        complaint_event = await append_event(
            session,
            complaint_id=complaint_id,
            actor_type="officer",
            actor_id="O1",
            action="revealed",
            reason="RAW-SEALED-REASON 9800000000",
            detail={
                "complaint_id": complaint_id,
                "sealed_text": "SEALED-TEXT",
                "text_hmac": "safe-text-hmac",
            },
        )
        await append_event(
            session,
            complaint_id=None,
            actor_type="system",
            actor_id="SYS",
            action="other_action",
            detail={"staff_id": "S2"},
        )

    response = await http.get("/v1/admin/audit?action=staff_role_changed", headers=bearer("admin"))
    assert response.status_code == 200
    body = response.json()
    assert [item["event_id"] for item in body["items"]] == [system_event.event_id]
    item = body["items"][0]
    assert "reason" not in item
    assert item["detail"] == {"staff_id": "S1", "reason_hmac": "safe-hmac"}
    for secret in (
        "RAW-SYSTEM-REASON",
        "raw detail reason",
        "person@civic.test",
        "secret-token",
        "hidden",
    ):
        assert secret not in response.text

    by_actor = await http.get("/v1/admin/audit?actor=A1&actor_type=admin", headers=bearer("admin"))
    assert [item["event_id"] for item in by_actor.json()["items"]] == [system_event.event_id]

    by_public_id = await http.get(f"/v1/admin/audit?complaint={public_id}", headers=bearer("admin"))
    assert by_public_id.status_code == 200
    complaint_items = by_public_id.json()["items"]
    assert [item["event_id"] for item in complaint_items] == [complaint_event.event_id]
    assert complaint_items[0]["public_id"] == public_id
    assert complaint_items[0]["detail"] == {
        "complaint_id": complaint_id,
        "text_hmac": "safe-text-hmac",
    }
    for secret in (
        "RAW-SEALED-REASON",
        "9800000000",
        "SEALED-TEXT",
        "RAW-SYSTEM-REASON",
    ):
        assert secret not in by_public_id.text

    by_complaint_id = await http.get(
        f"/v1/admin/audit?complaint_id={complaint_id}", headers=bearer("admin")
    )
    assert [item["event_id"] for item in by_complaint_id.json()["items"]] == [
        complaint_event.event_id
    ]

    now = datetime.now(UTC)
    in_range = await http.get(
        "/v1/admin/audit",
        params={
            "date_from": (now - timedelta(days=1)).isoformat(),
            "date_to": (now + timedelta(days=1)).isoformat(),
        },
        headers=bearer("admin"),
    )
    assert len(in_range.json()["items"]) == 3
    future = await http.get(
        "/v1/admin/audit",
        params={"date_from": (now + timedelta(days=1)).isoformat()},
        headers=bearer("admin"),
    )
    assert future.json()["items"] == []
    past = await http.get(
        "/v1/admin/audit",
        params={"date_to": (now - timedelta(days=1)).isoformat()},
        headers=bearer("admin"),
    )
    assert past.json()["items"] == []

    first = await http.get("/v1/admin/audit?limit=1", headers=bearer("admin"))
    assert first.status_code == 200
    assert len(first.json()["items"]) == 1
    assert first.json()["next_cursor"]
    second = await http.get(
        "/v1/admin/audit?limit=1&cursor=" + first.json()["next_cursor"],
        headers=bearer("admin"),
    )
    assert second.status_code == 200
    assert len(second.json()["items"]) == 1
    assert second.json()["items"][0]["event_id"] != first.json()["items"][0]["event_id"]

    bad_cursor = await http.get("/v1/admin/audit?cursor=nope", headers=bearer("admin"))
    assert bad_cursor.status_code == 422


async def test_audit_verify_reports_break_without_sensitive_data(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
) -> None:
    http, sessions = client
    sessions.add("admin", "A1", "admin")
    complaint_id, _ = await add_complaint(db)

    async with db.begin() as session:
        system_event = await append_event(
            session,
            complaint_id=None,
            actor_type="admin",
            actor_id="A1",
            action="staff_departments_changed",
            detail={"staff_id": "S1"},
        )
        await append_event(
            session,
            complaint_id=complaint_id,
            actor_type="officer",
            actor_id="O1",
            action="revealed",
            reason="RAW-SEALED-REASON",
            detail={"complaint_id": complaint_id},
        )
        await append_event(
            session,
            complaint_id=complaint_id,
            actor_type="officer",
            actor_id="O1",
            action="replied",
            detail={"complaint_id": complaint_id},
        )

    intact = await http.post("/v1/admin/audit/verify", headers=bearer("admin"))
    assert intact.status_code == 200
    body = intact.json()
    assert body["intact"] is True
    assert body["chains_checked"] == 2
    assert body["events_checked"] == 3
    assert body["broken_chains"] == []

    forged = ComplaintEvent(
        complaint_id=None,
        actor_type="system",
        actor_id="TAMPER",
        action="forged",
        detail_json={"secret": "TAMPERED"},
        created_at=datetime.now(UTC),
        prev_hash="1" * 64,
        hash="2" * 64,
    )
    async with db.begin() as session:
        session.add(forged)
    assert forged.event_id != system_event.event_id

    broken = await http.post("/v1/admin/audit/verify", headers=bearer("admin"))
    assert broken.status_code == 200
    broken_body = broken.json()
    assert broken_body["intact"] is False
    assert len(broken_body["broken_chains"]) == 1
    issue = broken_body["broken_chains"][0]
    assert issue["event_id"] == forged.event_id
    assert issue["complaint_id"] is None
    assert issue["code"] == "prev_hash_mismatch"
    assert "RAW-SEALED-REASON" not in broken.text
    assert "TAMPERED" not in broken.text

    async with db() as session:
        stored = await session.scalar(
            select(ComplaintEvent).where(ComplaintEvent.event_id == system_event.event_id)
        )
        assert stored is not None
        assert stored.detail_json == {"staff_id": "S1"}
