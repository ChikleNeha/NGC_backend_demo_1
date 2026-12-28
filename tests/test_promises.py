import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db.models import Complaint, ComplaintEvent, Promise
from app.domain.promises import create_promises, due_times, ledger_is_intact, settle_promise

FILED = datetime(2026, 12, 28, 10, tzinfo=UTC)


@pytest.mark.parametrize(("sla", "days"), [(1, [1, 1, 1]), (2, [1, 2, 2]), (7, [1, 3, 7])])
def test_due_times(sla: int, days: list[int]) -> None:
    due = due_times(FILED, sla)

    assert [(d - FILED) for d in due.values()] == [timedelta(days=n) for n in days]


@pytest_asyncio.fixture
async def db() -> AsyncIterator[AsyncSession]:
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL is not set")
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        transaction = await conn.begin()
        async with AsyncSession(
            bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
        ) as session:
            session.add(
                Complaint(
                    complaint_id="T-P1",
                    public_id="T-GRV-P1",
                    language="mr",
                    input_mode="text",
                    text_original_enc=b"x",
                    text_key_id="k1",
                    text_masked="masked",
                    status="submitted",
                )
            )
            await session.flush()
            yield session
        await transaction.rollback()
    await engine.dispose()


async def create(db: AsyncSession) -> list[Promise]:
    return await create_promises(db, complaint_id="T-P1", language="mr", sla_days=5, filed_at=FILED)


async def ledger(db: AsyncSession) -> list[Promise]:
    db.expunge_all()  # read back what the database stored
    rows = await db.scalars(
        select(Promise).where(Promise.complaint_id == "T-P1").order_by(Promise.seq)
    )
    return list(rows)


@pytest.mark.asyncio
async def test_adds_only_what_is_missing(db: AsyncSession) -> None:
    await create_promises(db, complaint_id="T-P1", language="mr", filed_at=FILED)
    await create(db)
    assert await create(db) == []

    stored = await ledger(db)

    assert [p.kind for p in stored] == ["assignment", "first_update", "resolution"]
    assert ledger_is_intact(stored)
    stored[0].due_at += timedelta(days=1)  # in memory only
    assert not ledger_is_intact(stored)


@pytest.mark.asyncio
async def test_settles_once_and_is_audited(db: AsyncSession) -> None:
    first = (await create(db))[0]

    assert await settle_promise(db, first.promise_id, kept=False)
    assert not await settle_promise(db, first.promise_id, kept=True)

    stored = await ledger(db)
    assert stored[0].status == "broken"
    assert ledger_is_intact(stored)
    actions = await db.scalars(
        select(ComplaintEvent.action)
        .where(ComplaintEvent.complaint_id == "T-P1")
        .order_by(ComplaintEvent.event_id)
    )
    assert list(actions) == ["promises_created", "promise_broken"]
