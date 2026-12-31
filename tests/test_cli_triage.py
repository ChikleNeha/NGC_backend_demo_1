import os
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.errors import AppError
from app.auth.crypto import email_hash
from app.cli import set_triage_officer
from app.db.models import StaffUser

pytestmark = pytest.mark.asyncio

SETTINGS = SimpleNamespace(phone_pepper=SecretStr("test-secret"))
EMAIL = "triage@example.test"


@pytest_asyncio.fixture
async def factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL is not set")
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        transaction = await conn.begin()
        sessions = async_sessionmaker(bind=conn, join_transaction_mode="create_savepoint")
        async with sessions.begin() as db:
            db.add(
                StaffUser(
                    staff_id="T-CLI",
                    email_hash=email_hash(SETTINGS.phone_pepper, EMAIL),
                    email_enc=b"x",
                    email_key_id="k1",
                    role="officer",
                )
            )
        yield sessions
        await transaction.rollback()
    await engine.dispose()


async def test_on_and_off(factory: async_sessionmaker[AsyncSession]) -> None:
    for value in (True, False):
        await set_triage_officer(factory, SETTINGS, EMAIL.upper(), value)  # type: ignore[arg-type]
        async with factory() as db:
            assert (await db.get_one(StaffUser, "T-CLI")).is_triage is value


async def test_unknown_email(factory: async_sessionmaker[AsyncSession]) -> None:
    with pytest.raises(AppError):
        await set_triage_officer(factory, SETTINGS, "nobody@example.test", True)  # type: ignore[arg-type]
