"""Alembic environment. Migrations connect with MIGRATION_DATABASE_URL (spec 18.2)."""

import asyncio

from alembic import context
from sqlalchemy.engine import Connection

from app.config import get_settings
from app.db.base import Base
from app.db.models import reference  # noqa: F401  (registers the tables)
from app.db.session import create_db_engine


def _run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def _migrate() -> None:
    engine = create_db_engine(get_settings().migration_database_url)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run)
    finally:
        await engine.dispose()


asyncio.run(_migrate())
