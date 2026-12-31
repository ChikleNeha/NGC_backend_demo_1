"""Ext0: shared business clock, demo endpoints and trigger-once keys."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import admin_demo
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.sessions import Principal
from app.config import Environment, Settings
from app.db.models import AutomationTrigger, ComplaintEvent, DemoClock
from app.db.session import create_db_engine, create_session_factory
from app.domain import clock
from app.domain.triggers import claim_trigger

pytestmark = pytest.mark.asyncio

TOKEN = "admin-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ADMIN_ID = "T0-ADMIN"


@pytest_asyncio.fixture
async def shared(migrated_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_db_engine(SecretStr(migrated_url))
    async with engine.begin() as connection:
        await connection.execute(delete(AutomationTrigger))
        await connection.execute(delete(DemoClock))
    yield create_session_factory(engine)
    async with engine.begin() as connection:
        await connection.execute(delete(AutomationTrigger))
        await connection.execute(delete(DemoClock))
    await engine.dispose()


def assert_close(left: datetime, right: datetime, tolerance: float = 2.0) -> None:
    assert abs((left - right).total_seconds()) < tolerance


async def audit_count(db: AsyncSession) -> int:
    count = await db.scalar(
        select(func.count())
        .select_from(ComplaintEvent)
        .where(ComplaintEvent.action == "demo_clock_changed")
    )
    return count or 0


async def test_offset_zero_returns_real_time(shared: async_sessionmaker[AsyncSession]) -> None:
    async with shared() as db:
        assert await clock.current_offset(db) == 0
        assert_close(await clock.business_now(db), clock.real_now())


async def test_advance_moves_business_time_and_persists(
    shared: async_sessionmaker[AsyncSession],
) -> None:
    offset = timedelta(days=2, hours=3)
    async with shared() as first:
        advanced = await clock.advance(first, days=2, hours=3, updated_by=ADMIN_ID)
        await first.commit()
        assert_close(advanced, clock.real_now() + offset)

    # A second, independent session/connection sees the stored offset.
    async with shared() as second:
        assert await clock.current_offset(second) == int(offset.total_seconds())
        assert_close(await clock.business_now(second), clock.real_now() + offset)
        row = await second.get(DemoClock, 1)
        assert row is not None
        assert row.offset_seconds == int(offset.total_seconds())
        assert row.updated_by == ADMIN_ID
        assert_close(row.updated_at, clock.real_now())

        reset_at = await clock.reset(second, updated_by=ADMIN_ID)
        await second.commit()
        assert_close(reset_at, clock.real_now())

    async with shared() as third:
        assert await clock.current_offset(third) == 0
        assert_close(await clock.business_now(third), clock.real_now())


async def test_advance_rejects_invalid_moves(shared: async_sessionmaker[AsyncSession]) -> None:
    async with shared() as db:
        for days, hours in [(-1, 0), (0, -1), (0, 0), (366, 0), (0, 365 * 24 + 1), (365, 1)]:
            with pytest.raises(ValueError):
                await clock.advance(db, days=days, hours=hours)
        with pytest.raises(ValueError):
            await clock.advance(db, days=True)
        assert await clock.current_offset(db) == 0


async def test_trigger_claimed_once_and_replays_are_false(
    shared: async_sessionmaker[AsyncSession],
) -> None:
    key = f"reminder:{uuid4()}:1"
    async with shared() as db:
        assert await claim_trigger(db, key) is True
        assert await claim_trigger(db, key) is False
        await db.commit()
    async with shared() as db:
        assert await claim_trigger(db, key) is False
        await db.commit()


async def test_trigger_rolls_back_with_caller_transaction(
    shared: async_sessionmaker[AsyncSession],
) -> None:
    key = f"escalation:{uuid4()}"
    async with shared() as db:
        assert await claim_trigger(db, key) is True
        await db.rollback()
    async with shared() as db:
        assert await claim_trigger(db, key) is True
        await db.rollback()

    # An exception escaping the caller's transaction also rolls the key back.
    with pytest.raises(RuntimeError):
        async with shared() as db:
            assert await claim_trigger(db, key) is True
            raise RuntimeError("caller failed")

    async with shared() as db:
        assert await claim_trigger(db, key) is True
        await db.commit()
    async with shared() as db:
        rows = await db.scalars(
            select(AutomationTrigger).where(AutomationTrigger.dedupe_key == key)
        )
        assert len(list(rows)) == 1


async def test_concurrent_trigger_claims_have_one_winner(
    shared: async_sessionmaker[AsyncSession],
) -> None:
    key = f"hotspot:{uuid4()}"

    async def second_claim() -> bool:
        async with shared() as db:
            claimed = await claim_trigger(db, key)
            await db.commit()
            return claimed

    async with shared() as first:
        assert await claim_trigger(first, key) is True
        task = asyncio.create_task(second_claim())
        await asyncio.sleep(0.2)
        assert not task.done()  # waits on the first transaction's insert
        await first.commit()
        assert await asyncio.wait_for(task, timeout=5) is False


class FakeSessions:
    def __init__(self) -> None:
        self.principal = Principal(
            session_id=new_ulid(),
            subject_type="staff",
            subject_id=ADMIN_ID,
            role="admin",
            department_ids=(),
            remember=False,
            device_hash=None,
            step_up_at=datetime.now(UTC),
            transport="bearer",
        )

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token != TOKEN:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principal


class FakeLimiter:
    async def hit(self, rules: object) -> SimpleNamespace:
        return SimpleNamespace(raise_if_blocked=lambda: None, headers=lambda: {})


@asynccontextmanager
async def client_for(
    factory: async_sessionmaker[AsyncSession], sessions: FakeSessions, settings: Settings
) -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    async with factory() as db:
        app = FastAPI()
        register_error_handlers(app)
        app.include_router(admin_demo.router)
        app.state.auth = AuthServices(
            sessions=sessions,  # type: ignore[arg-type]
            otp=None,  # type: ignore[arg-type]
            limiter=FakeLimiter(),  # type: ignore[arg-type]
            settings=settings,
        )

        async def override_db() -> AsyncIterator[AsyncSession]:
            yield db

        app.dependency_overrides[get_db] = override_db
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=AUTH
        ) as http:
            yield http, db


async def test_get_clock_is_admin_only(
    shared: async_sessionmaker[AsyncSession], auth_settings: Settings
) -> None:
    sessions = FakeSessions()
    async with client_for(shared, sessions, auth_settings) as (client, _db):
        response = await client.get("/v1/admin/demo/clock")
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"now", "offset_seconds"}
        assert body["offset_seconds"] == 0
        assert_close(datetime.fromisoformat(body["now"]), clock.real_now())

        sessions.principal = replace(sessions.principal, role="officer")
        denied = await client.get("/v1/admin/demo/clock")
        assert denied.status_code == 403
        assert denied.json()["code"] == "FORBIDDEN"


async def test_advance_and_reset_need_admin_and_step_up(
    shared: async_sessionmaker[AsyncSession], auth_settings: Settings
) -> None:
    sessions = FakeSessions()
    async with client_for(shared, sessions, auth_settings) as (client, _db):
        sessions.principal = replace(sessions.principal, step_up_at=None)
        assert (
            await client.post("/v1/admin/demo/clock/advance", json={"days": 1})
        ).status_code == 403
        assert (await client.post("/v1/admin/demo/clock/reset")).status_code == 403
        # GET only needs the admin role, not a fresh step up.
        assert (await client.get("/v1/admin/demo/clock")).status_code == 200

        sessions.principal = replace(
            sessions.principal, role="officer", step_up_at=datetime.now(UTC)
        )
        assert (
            await client.post("/v1/admin/demo/clock/advance", json={"days": 1})
        ).status_code == 403
        assert (await client.post("/v1/admin/demo/clock/reset")).status_code == 403


async def test_advance_and_reset_audited_with_offset(
    shared: async_sessionmaker[AsyncSession], auth_settings: Settings
) -> None:
    async with client_for(shared, FakeSessions(), auth_settings) as (client, db):
        response = await client.post("/v1/admin/demo/clock/advance", json={"days": 2, "hours": 3})
        assert response.status_code == 200
        expected_offset = 2 * 86400 + 3 * 3600
        body = response.json()
        assert body["offset_seconds"] == expected_offset
        assert_close(
            datetime.fromisoformat(body["now"]),
            clock.real_now() + timedelta(seconds=expected_offset),
        )

        current = await client.get("/v1/admin/demo/clock")
        assert current.status_code == 200
        assert current.json()["offset_seconds"] == expected_offset

        events = list(
            await db.scalars(
                select(ComplaintEvent)
                .where(ComplaintEvent.action == "demo_clock_changed")
                .order_by(ComplaintEvent.event_id)
            )
        )
        assert len(events) == 1
        assert events[0].complaint_id is None
        assert events[0].actor_type == "admin"
        assert events[0].actor_id == ADMIN_ID
        assert events[0].detail_json == {
            "op": "advance",
            "days": 2,
            "hours": 3,
            "offset_seconds": expected_offset,
        }

        reset = await client.post("/v1/admin/demo/clock/reset")
        assert reset.status_code == 200
        assert reset.json()["offset_seconds"] == 0
        assert_close(datetime.fromisoformat(reset.json()["now"]), clock.real_now())

        events = list(
            await db.scalars(
                select(ComplaintEvent)
                .where(ComplaintEvent.action == "demo_clock_changed")
                .order_by(ComplaintEvent.event_id)
            )
        )
        assert len(events) == 2
        assert events[1].detail_json == {"op": "reset", "offset_seconds": 0}

        row = await db.get(DemoClock, 1)
        assert row is not None
        assert row.offset_seconds == 0
        assert row.updated_by == ADMIN_ID


async def test_advance_validation_errors_create_no_state(
    shared: async_sessionmaker[AsyncSession], auth_settings: Settings
) -> None:
    async with client_for(shared, FakeSessions(), auth_settings) as (client, db):
        before = await audit_count(db)
        payloads: list[dict[str, object]] = [
            {},
            {"days": 0, "hours": 0},
            {"days": -1},
            {"hours": -1},
            {"days": 366},
            {"days": 365, "hours": 1},
            {"hours": 365 * 24 + 1},
            {"days": True},
            {"hours": "1.5"},
        ]
        for payload in payloads:
            response = await client.post("/v1/admin/demo/clock/advance", json=payload)
            assert response.status_code == 422, payload
            assert response.json()["code"] == "VALIDATION_ERROR"

        assert await clock.current_offset(db) == 0
        assert await audit_count(db) == before


async def test_demo_clock_refused_in_production(
    shared: async_sessionmaker[AsyncSession], auth_settings: Settings
) -> None:
    prod_settings = auth_settings.model_copy(update={"env": Environment.PRODUCTION})
    async with client_for(shared, FakeSessions(), prod_settings) as (client, db):
        before = await audit_count(db)
        for response in [
            await client.get("/v1/admin/demo/clock"),
            await client.post("/v1/admin/demo/clock/advance", json={"days": 1}),
            await client.post("/v1/admin/demo/clock/reset"),
        ]:
            assert response.status_code == 403
            assert response.json()["code"] == "FORBIDDEN"

        assert await clock.current_offset(db) == 0
        assert await audit_count(db) == before


async def test_real_time_helpers_ignore_business_offset(
    shared: async_sessionmaker[AsyncSession],
) -> None:
    async with shared() as db:
        before = clock.real_now()
        await clock.advance(db, days=30)
        await db.commit()
        after = clock.real_now()
        assert before <= after
        assert (after - before).total_seconds() < 2
        assert (await clock.business_now(db) - after).total_seconds() > 29 * 86400
        assert await db.scalar(text("SELECT count(*) FROM automation_triggers")) == 0
