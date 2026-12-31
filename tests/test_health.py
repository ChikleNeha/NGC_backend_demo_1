from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import text
from testcontainers.community.redis import RedisContainer
from testcontainers.postgres import PostgresContainer

from app import main
from app.api import health
from app.api.health import Revisions, migrations_applied
from app.config import Settings
from app.db.session import create_db_engine

# Nothing listens on port 1, so connections are refused at once.
DEAD_DATABASE = "postgresql+asyncpg://civic:civic@127.0.0.1:1/civic"
DEAD_REDIS = "redis://127.0.0.1:1/0"
FIELD_KEY = "k1:MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
REVISIONS = Revisions(heads=frozenset({"0002"}), known=frozenset({"0001", "0002"}))


def make_settings(database_url: str = DEAD_DATABASE, redis_url: str = DEAD_REDIS) -> Settings:
    return Settings.model_validate(
        {
            "env": "local",
            "api_base_url": "http://test",
            "cors_origins": "http://test",
            "cookie_domain": "test",
            "database_url": database_url,
            "migration_database_url": database_url,
            "redis_broker_url": redis_url,
            "redis_cache_url": redis_url,
            "session_secret": "s",
            "otp_hmac_secret": "o",
            "phone_pepper": "p",
            "field_encryption_keys": FIELD_KEY,
            "internal_token_secret": "i",
            "staff_email_domains": "test.local",
            "sms_adapter": "noop",
            "smtp_url": "smtp://localhost:1025",
            "smtp_from_email": "no-reply@test.local",
        }
    )


@pytest.fixture(autouse=True)
def keep_pytest_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main, "configure_logging", lambda: None)


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with PostgresContainer("pgvector/pgvector:0.8.0-pg16", driver="asyncpg") as postgres:
        yield postgres.get_connection_url()


@pytest.fixture(scope="module")
def redis_url() -> Iterator[str]:
    with RedisContainer("redis:7.4-alpine") as redis:
        yield f"redis://{redis.get_container_host_ip()}:{redis.get_exposed_port(6379)}/0"


@asynccontextmanager
async def client_for(settings: Settings) -> AsyncIterator[AsyncClient]:
    app = main.create_app(settings)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


async def set_revision(database_url: str, revision: str | None) -> None:
    engine = create_db_engine(SecretStr(database_url))
    async with engine.begin() as connection:
        await connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
        if revision is not None:
            await connection.execute(text("CREATE TABLE alembic_version (version_num text)"))
            await connection.execute(
                text("INSERT INTO alembic_version VALUES (:revision)"), {"revision": revision}
            )
    await engine.dispose()


@pytest.mark.parametrize(
    ("applied", "expected"),
    [(set(), False), ({"0001"}, False), ({"0002"}, True), ({"0003"}, True)],
)
def test_migrations_applied(applied: set[str], expected: bool) -> None:
    assert migrations_applied(frozenset(applied), REVISIONS) is expected


async def test_healthz_ignores_dependencies() -> None:
    async with client_for(make_settings()) as client:
        response = await client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["X-Trace-Id"]


async def test_startupz_follows_startup() -> None:
    app = main.create_app(make_settings())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        before = await client.get("/startupz")
        async with app.router.lifespan_context(app):
            after = await client.get("/startupz")

    assert before.status_code == 503
    assert after.status_code == 200


async def test_readyz_fails_when_postgres_is_down() -> None:
    async with client_for(make_settings()) as client:
        response = await client.get("/readyz")

    assert response.status_code == 503
    assert response.json()["code"] == "DEPENDENCY_UNAVAILABLE"
    assert response.headers["Retry-After"] == "5"
    assert "127.0.0.1" not in response.text


@pytest.mark.parametrize("revision", [None, "head"])
async def test_readyz_requires_migrations(database_url: str, revision: str | None) -> None:
    if revision == "head":
        revision = next(iter(health.load_revisions().heads))
    await set_revision(database_url, revision)

    async with client_for(make_settings(database_url)) as client:
        response = await client.get("/readyz")

    assert response.status_code == (503 if revision is None else 200)
    if revision is not None:
        assert response.json() == {"status": "degraded"}  # Redis is down here


async def test_readyz_ok(database_url: str, redis_url: str) -> None:
    await set_revision(database_url, next(iter(health.load_revisions().heads)))

    async with client_for(make_settings(database_url, redis_url)) as client:
        response = await client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
