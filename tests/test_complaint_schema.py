"""Database rules from migration 0005. Everything is rolled back."""

import os
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.domain.state_machine import TRANSITIONS

pytestmark = pytest.mark.asyncio

EVENT = text(
    "INSERT INTO complaint_events "
    "(complaint_id, actor_type, action, to_status, created_at, prev_hash, hash) "
    "VALUES (:cid, :actor, 'transition', 'closed', now(), :prev, :hash)"
)
CLOSE = text("UPDATE complaints SET status = 'closed' WHERE complaint_id = 'T-C1'")
CHECK_NOW = text("SET CONSTRAINTS ALL IMMEDIATE")


@pytest_asyncio.fixture
async def db() -> AsyncIterator[AsyncConnection]:
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL is not set")
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        transaction = await conn.begin()
        await conn.execute(
            text(
                "INSERT INTO complaints (complaint_id, public_id, language, input_mode, "
                "text_original_enc, text_key_id, text_masked, sensitive, status) "
                "VALUES ('T-C1', 'T-GRV-1', 'en', 'text', 'x', 'k1', 'masked', 1, "
                "'resolved_pending_confirmation')"
            )
        )
        yield conn
        await transaction.rollback()
    await engine.dispose()


async def refused(db: AsyncConnection, match: str, *statements: tuple[Any, Any]) -> None:
    savepoint = await db.begin_nested()
    with pytest.raises(DBAPIError, match=match):
        for statement, params in statements:
            await db.execute(statement, params)
    await savepoint.rollback()


async def test_guard_table_matches_code(db: AsyncConnection) -> None:
    rows = await db.execute(text("SELECT * FROM status_transitions"))
    in_db = {(r.from_status, r.to_status, r.actor_type, r.requires_reason) for r in rows}
    in_code = {
        (t.from_status.value, t.to_status.value, t.actor.value, int(t.requires_reason))
        for t in TRANSITIONS
    }
    assert in_db == in_code


async def test_audit_log_is_append_only(db: AsyncConnection) -> None:
    await db.execute(EVENT, {"cid": "T-C1", "actor": "officer", "prev": "0", "hash": "a"})
    update = text("UPDATE complaint_events SET hash = 'z' WHERE complaint_id = 'T-C1'")
    delete = text("DELETE FROM complaint_events WHERE complaint_id = 'T-C1'")
    await refused(db, "append only", (update, {}))
    await refused(db, "append only", (delete, {}))


@pytest.mark.parametrize("actor", ["agent", "system"])
async def test_no_agent_close_event(db: AsyncConnection, actor: str) -> None:
    params = {"cid": "T-C1", "actor": actor, "prev": "0", "hash": "a"}
    await refused(db, "cannot be closed", (EVENT, params))


async def test_sensitive_close_needs_human_event(db: AsyncConnection) -> None:
    await refused(db, "human audit event", (CLOSE, {}), (CHECK_NOW, {}))


@pytest.mark.parametrize("actor", ["officer", "admin", "citizen"])
async def test_sensitive_close_with_human_event(db: AsyncConnection, actor: str) -> None:
    await db.execute(EVENT, {"cid": "T-C1", "actor": actor, "prev": "0", "hash": "a"})
    await db.execute(CLOSE)
    await db.execute(CHECK_NOW)


@pytest.mark.parametrize("complaint_id", ["T-C1", None])
async def test_chain_cannot_fork(db: AsyncConnection, complaint_id: str | None) -> None:
    first = {"cid": complaint_id, "actor": "officer", "prev": "T-fork", "hash": "a"}
    await db.execute(EVENT, first)
    await refused(db, "duplicate key", (EVENT, first | {"hash": "b"}))
