from collections.abc import AsyncIterator, Iterator

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine
from testcontainers.community.postgres import PostgresContainer

from app.db.session import create_db_engine, create_session_factory


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    container = PostgresContainer("pgvector/pgvector:0.8.0-pg16", driver="asyncpg")
    with container:
        yield container.get_connection_url()


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    db_engine = create_db_engine(SecretStr(database_url))
    yield db_engine
    await db_engine.dispose()


async def test_repeated_queries_work(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        for _ in range(3):
            assert await connection.scalar(text("SELECT 1")) == 1


async def test_only_committed_work_is_kept(engine: AsyncEngine) -> None:
    sessions = create_session_factory(engine)
    async with engine.begin() as connection:
        await connection.execute(text("CREATE TABLE probe (id integer)"))

    async with sessions() as session:
        await session.execute(text("INSERT INTO probe VALUES (1)"))

    async with sessions() as session, session.begin():
        await session.execute(text("INSERT INTO probe VALUES (2)"))

    async with sessions() as session:
        rows = (await session.scalars(text("SELECT id FROM probe"))).all()
    assert rows == [2]


async def test_errors_hide_bound_values(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        with pytest.raises(DBAPIError) as error:
            await connection.execute(
                text("SELECT 1 / 0 WHERE :value <> ''"), {"value": "s3cret-value"}
            )
    assert "s3cret-value" not in str(error.value)
