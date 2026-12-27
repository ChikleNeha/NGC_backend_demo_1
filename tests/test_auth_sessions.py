from datetime import UTC, datetime, timedelta

import pytest
from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import AppError
from app.auth.crypto import new_ulid, token_hash
from app.auth.sessions import SessionService
from app.config import Settings
from app.db.models import AuthSession, StaffUser
from app.redis_client import create_redis_client

Db = async_sessionmaker[AsyncSession]


@pytest.fixture
def service(db: Db, auth_redis: Redis, auth_settings: Settings) -> SessionService:
    return SessionService(db, auth_redis, auth_settings)


async def add_staff(db: Db) -> str:
    staff_id = new_ulid()
    async with db.begin() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=staff_id,
                email_enc=b"x",
                email_key_id="v1",
                role="officer",
            )
        )
    return staff_id


async def rejected(service: SessionService, token: str, device_id: str | None = None) -> None:
    with pytest.raises(AppError):
        await service.resolve(token, device_id)


@pytest.mark.parametrize(
    ("remember", "hours"), [(False, 12), (True, 30 * 24)], ids=["normal", "remember"]
)
async def test_citizen_session_stores_only_the_hash(
    service: SessionService, db: Db, remember: bool, hours: int
) -> None:
    issued = await service.create("citizen", "c1", remember=remember, device_id="phone")
    principal = await service.resolve(issued.token, "phone")
    assert (principal.subject_id, principal.role) == ("c1", "citizen")

    async with db() as session:
        row = (await session.scalars(select(AuthSession))).one()
    assert row.token_hash == token_hash(issued.token)
    left = row.expires_at - datetime.now(UTC)
    assert timedelta(hours=hours - 1) < left <= timedelta(hours=hours)


async def test_remembered_session_is_bound_to_the_device(service: SessionService) -> None:
    with pytest.raises(AppError):
        await service.create("citizen", "c1", remember=True)
    issued = await service.create("citizen", "c1", remember=True, device_id="phone")
    await service.resolve(issued.token, "phone")  # fills the cache
    await rejected(service, issued.token, "other")
    await rejected(service, issued.token, None)


@pytest.mark.parametrize("column", ["idle_expires_at", "expires_at"])
async def test_expired_session_is_rejected(service: SessionService, db: Db, column: str) -> None:
    issued = await service.create("citizen", "c1")
    async with db.begin() as session:
        await session.execute(
            update(AuthSession).values({column: datetime.now(UTC) - timedelta(seconds=1)})
        )
    await rejected(service, issued.token)


async def test_logout_takes_effect_on_a_cached_session(service: SessionService) -> None:
    issued = await service.create("citizen", "c1")
    principal = await service.resolve(issued.token, None)
    await service.revoke(principal)
    await rejected(service, issued.token)


async def test_revoke_others_keeps_the_current_session(service: SessionService) -> None:
    current = await service.create("citizen", "c1")
    other = await service.create("citizen", "c1")
    stranger = await service.create("citizen", "c2")
    principal = await service.resolve(current.token, None)
    await service.resolve(other.token, None)

    await service.revoke_others(principal)

    await rejected(service, other.token)
    await service.resolve(stranger.token, None)
    assert [row.session_id for row in await service.list_active(principal)] == [current.session_id]


async def test_step_up_rotates_the_token(service: SessionService, db: Db) -> None:
    issued = await service.create("staff", await add_staff(db))
    before = await service.resolve(issued.token, None)
    assert before.step_up_at is None

    rotated = await service.rotate_for_step_up(before, issued.token)

    await rejected(service, issued.token)
    after = await service.resolve(rotated.token, None)
    assert after.session_id == before.session_id
    assert after.step_up_at is not None
    assert (await service.resolve(rotated.token, None)) == after  # from the cache


async def test_deactivated_staff_is_rejected(service: SessionService, db: Db) -> None:
    issued = await service.create("staff", await add_staff(db))
    async with db.begin() as session:
        await session.execute(update(StaffUser).values(active=0))
    await rejected(service, issued.token)


async def test_sessions_work_without_redis(db: Db, auth_settings: Settings) -> None:
    client = create_redis_client(auth_settings.session_secret.__class__("redis://127.0.0.1:1/0"))
    try:
        service = SessionService(db, client, auth_settings)
        issued = await service.create("citizen", "c1")
        assert (await service.resolve(issued.token, None)).subject_id == "c1"
    finally:
        await client.aclose()
