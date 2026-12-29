import base64
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from app.config import Environment, Settings, get_settings
from app.db.session import create_db_engine, create_session_factory
from app.redis_client import create_redis_client

ROOT = Path(__file__).resolve().parents[1]
FIELD_KEYS = "v1:" + base64.b64encode(bytes(range(32))).decode()


@pytest.fixture(scope="session")
def migrated_url() -> Iterator[str]:
    with PostgresContainer("pgvector/pgvector:0.8.0-pg16", driver="asyncpg") as container:
        url = container.get_connection_url()
        with pytest.MonkeyPatch.context() as patch:
            values = {
                "ENV": "local",
                "API_BASE_URL": "http://localhost:8000",
                "CORS_ORIGINS": "http://localhost:3000",
                "COOKIE_DOMAIN": "localhost",
                "DATABASE_URL": url,
                "MIGRATION_DATABASE_URL": url,
                "REDIS_BROKER_URL": "redis://localhost:6379/0",
                "REDIS_CACHE_URL": "redis://localhost:6379/1",
                "SESSION_SECRET": "test",
                "OTP_HMAC_SECRET": "test",
                "PHONE_PEPPER": "test",
                "INTERNAL_TOKEN_SECRET": "test",
                "FIELD_ENCRYPTION_KEYS": FIELD_KEYS,
                "STAFF_EMAIL_DOMAINS": "civic.test",
            }
            for name, value in values.items():
                patch.setenv(name, value)
            get_settings.cache_clear()
            config = Config(str(ROOT / "alembic.ini"))
            config.set_main_option("script_location", str(ROOT / "migrations"))
            command.upgrade(config, "head")
        get_settings.cache_clear()
        yield url


@pytest.fixture(scope="session")
def auth_redis_url() -> Iterator[str]:
    with RedisContainer("redis:7.4-alpine") as container:
        host = container.get_container_host_ip()
        yield f"redis://{host}:{container.get_exposed_port(6379)}/0"


@pytest.fixture
def live_llm_settings() -> Settings:
    """Settings for opt-in live tests. Tests skip themselves when the needed key is unset."""
    try:
        return get_settings()
    except Exception:
        pytest.skip("no LLM settings configured")


@pytest.fixture
def auth_settings() -> Settings:
    return Settings.model_construct(
        env=Environment.LOCAL,
        session_secret=SecretStr("s" * 40),
        otp_hmac_secret=SecretStr("o" * 40),
        phone_pepper=SecretStr("p" * 40),
        field_encryption_keys=SecretStr(FIELD_KEYS),
        staff_email_domains=["civic.test"],
    )


@pytest.fixture
async def db(migrated_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_db_engine(SecretStr(migrated_url))
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "TRUNCATE citizens, staff_users, staff_departments, otp_challenges,"
                " sessions CASCADE"
            )
        )
    yield create_session_factory(engine)
    await engine.dispose()


@pytest.fixture
async def auth_redis(auth_redis_url: str) -> AsyncIterator[Redis]:
    client = create_redis_client(SecretStr(auth_redis_url))
    await client.flushdb()
    yield client
    await client.aclose()
