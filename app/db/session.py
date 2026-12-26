"""Async database engine and session factory."""

from uuid import uuid4

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def _statement_name() -> str:
    return f"__asyncpg_{uuid4()}__"


def create_db_engine(database_url: SecretStr) -> AsyncEngine:
    """Build an engine that works behind PgBouncer in transaction mode (spec 3)."""
    return create_async_engine(
        database_url.get_secret_value(),
        hide_parameters=True,  # keeps bound values out of errors and logs
        connect_args={
            "statement_cache_size": 0,
            "prepared_statement_cache_size": 0,
            "prepared_statement_name_func": _statement_name,
        },
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)
