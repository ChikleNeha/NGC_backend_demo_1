"""Alembic environment. Migrations connect with MIGRATION_DATABASE_URL (spec 18.2)."""

import asyncio

from alembic import context
from sqlalchemy.dialects.postgresql import base as pg_base
from sqlalchemy.engine import Connection

from app.config import get_settings
from app.db.base import Base
from app.db.models import reference  # noqa: F401  (registers the tables)
from app.db.models.search import HalfVector
from app.db.session import create_db_engine

# Teach SQLAlchemy's PostgreSQL reflection about pgvector's halfvec so Alembic can
# compare columns without "Did not recognize type" warnings.
pg_base.ischema_names.setdefault("halfvec", HalfVector)


def _run(connection: Connection) -> None:
    # pgvector's halfvec is a user-defined type; reflection reports it as USER-DEFINED,
    # so type comparison is disabled to keep `alembic check` parity focused on structure.
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        compare_type=False,
    )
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
