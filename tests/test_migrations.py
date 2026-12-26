import asyncio
import base64
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from testcontainers.community.postgres import PostgresContainer

from app.config import get_settings
from app.db.session import create_db_engine

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    container = PostgresContainer("pgvector/pgvector:0.8.0-pg16", driver="asyncpg")
    with container:
        yield container.get_connection_url()


@pytest.fixture
def config(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Config]:
    values = {
        "ENV": "local",
        "API_BASE_URL": "http://localhost:8000",
        "CORS_ORIGINS": "http://localhost:3000",
        "COOKIE_DOMAIN": "localhost",
        "DATABASE_URL": database_url,
        "MIGRATION_DATABASE_URL": database_url,
        "REDIS_BROKER_URL": "redis://localhost:6379/0",
        "REDIS_CACHE_URL": "redis://localhost:6379/1",
        "SESSION_SECRET": "test",
        "OTP_HMAC_SECRET": "test",
        "PHONE_PEPPER": "test",
        "INTERNAL_TOKEN_SECRET": "test",
        "FIELD_ENCRYPTION_KEYS": "v1:" + base64.b64encode(bytes(32)).decode(),
        "STAFF_EMAIL_DOMAINS": "example.org",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()

    alembic_config = Config(str(ROOT / "alembic.ini"))
    alembic_config.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(alembic_config, "head")
    yield alembic_config
    command.downgrade(alembic_config, "base")
    get_settings.cache_clear()


def run_sql(url: str, sql: str) -> list[Any]:
    async def run() -> list[Any]:
        engine = create_db_engine(SecretStr(url))
        try:
            async with engine.begin() as connection:
                result = await connection.execute(text(sql))
                return list(result.scalars()) if result.returns_rows else []
        finally:
            await engine.dispose()

    return asyncio.run(run())


def test_models_match_migration(config: Config) -> None:
    command.check(config)


def test_extensions_are_installed(config: Config, database_url: str) -> None:
    names = run_sql(database_url, "SELECT extname FROM pg_extension")
    assert {"vector", "pg_trgm"} <= set(names)


def test_sensitive_category_cannot_auto_resolve(config: Config, database_url: str) -> None:
    run_sql(database_url, "INSERT INTO departments (department_id, name) VALUES ('d1', 'Test')")
    with pytest.raises(IntegrityError):
        run_sql(
            database_url,
            "INSERT INTO categories (category_id, category, responsible_department_id,"
            " sla_days, sensitive, auto_resolution_allowed)"
            " VALUES ('c1', 'Test', 'd1', 5, 1, 1)",
        )


def test_migration_is_reversible(config: Config, database_url: str) -> None:
    command.downgrade(config, "base")
    tables = run_sql(database_url, "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    assert set(tables) <= {"alembic_version"}
    command.upgrade(config, "head")


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO sessions (session_id, subject_type, subject_id, token_hash, expires_at,"
        " idle_expires_at, remember) VALUES ('s1', 'citizen', 'c1', 'h', now(), now(), 1)",
        "INSERT INTO staff_users (staff_id, email_hash, email_enc, email_key_id, role)"
        " VALUES ('u1', 'h', decode('00', 'hex'), 'v1', 'citizen')",
    ],
    ids=["remember_without_device", "unknown_staff_role"],
)
def test_identity_constraints(config: Config, database_url: str, sql: str) -> None:
    with pytest.raises(IntegrityError):
        run_sql(database_url, sql)
