"""Idempotency keys against a real Postgres (needs Docker)."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import Request
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import AppError, ErrorCode
from app.api.idempotency import claim
from app.config import Settings
from app.db.models.outbox import IdempotencyKey

ENDPOINT = "POST /v1/intake/sessions"
Sessions = async_sessionmaker[AsyncSession]


class Body(BaseModel):
    language: str = "en"


class Out(BaseModel):
    token: str


def make_request(key: str | None, ip: str = "10.0.0.1") -> Request:
    headers = [(b"idempotency-key", key.encode())] if key else []
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/intake/sessions",
            "query_string": b"",
            "headers": headers,
            "client": (ip, 1234),
        }
    )


async def call(
    sessions: Sessions,
    settings: Settings,
    key: str | None,
    token: str,
    *,
    ip: str = "10.0.0.1",
    language: str = "en",
    delay: float = 0,
) -> tuple[bytes, bool]:
    """Return (response body, whether the work ran)."""
    async with sessions() as db:
        entry = await claim(
            db, make_request(key, ip), settings, None, ENDPOINT, Body(language=language)
        )
        if entry.replay:
            return bytes(entry.replay.body), False
        await asyncio.sleep(delay)
        response = await entry.finish(201, Out(token=token))
        return bytes(response.body), True


async def expire(sessions: Sessions, key: str) -> None:
    async with sessions() as db:
        await db.execute(
            update(IdempotencyKey)
            .where(IdempotencyKey.idem_key == key)
            .values(created_at=datetime.now(UTC) - timedelta(hours=25))
        )
        await db.commit()


async def test_replay_returns_first_response_and_stores_it_encrypted(
    db: Sessions, auth_settings: Settings
) -> None:
    key = str(uuid.uuid4())
    first, ran = await call(db, auth_settings, key, "secret-token-1")
    second, ran_again = await call(db, auth_settings, key, "secret-token-2")

    assert (ran, ran_again) == (True, False)
    assert first == second
    async with db() as session:
        row = (
            await session.execute(select(IdempotencyKey).where(IdempotencyKey.idem_key == key))
        ).scalar_one()
    assert "secret-token" not in str(row.response_body)
    assert "10.0.0.1" not in row.subject_key


async def test_different_request_with_same_key_is_conflict(
    db: Sessions, auth_settings: Settings
) -> None:
    key = str(uuid.uuid4())
    await call(db, auth_settings, key, "a")
    with pytest.raises(AppError) as error:
        await call(db, auth_settings, key, "b", language="mr")
    assert error.value.code is ErrorCode.CONFLICT


@pytest.mark.parametrize("key", [None, "abc", str(uuid.uuid1())])
async def test_anonymous_key_must_be_uuid4(
    db: Sessions, auth_settings: Settings, key: str | None
) -> None:
    with pytest.raises(AppError) as error:
        await call(db, auth_settings, key, "a")
    assert error.value.code is ErrorCode.VALIDATION_ERROR


async def test_keys_are_scoped_by_ip(db: Sessions, auth_settings: Settings) -> None:
    key = str(uuid.uuid4())
    await call(db, auth_settings, key, "a")
    body, ran = await call(db, auth_settings, key, "b", ip="10.0.0.2")
    assert ran and b'"b"' in body


async def test_failed_request_frees_the_key(db: Sessions, auth_settings: Settings) -> None:
    key = str(uuid.uuid4())
    async with db() as session:
        await claim(session, make_request(key), auth_settings, None, ENDPOINT, Body())
        # closed without finish(): rolled back
    _, ran = await call(db, auth_settings, key, "a")
    assert ran


async def test_expired_row_is_replaced(db: Sessions, auth_settings: Settings) -> None:
    key = str(uuid.uuid4())
    await call(db, auth_settings, key, "old")
    await expire(db, key)

    body, ran = await call(db, auth_settings, key, "new", language="mr")
    assert ran and b'"new"' in body


async def test_concurrent_reuse_of_expired_key_runs_once(
    db: Sessions, auth_settings: Settings
) -> None:
    key = str(uuid.uuid4())
    await call(db, auth_settings, key, "old")
    await expire(db, key)

    results = await asyncio.gather(
        call(db, auth_settings, key, "first", delay=0.3),
        call(db, auth_settings, key, "second", delay=0.3),
    )

    assert sorted(ran for _, ran in results) == [False, True]
    assert results[0][0] == results[1][0]
    assert b'"old"' not in results[0][0]
