import os
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db.models import Complaint, ComplaintEvent
from app.domain.audit import GENESIS, append_event, chain_is_intact

pytestmark = pytest.mark.asyncio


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
                    complaint_id="T-A1",
                    public_id="T-GRV-A1",
                    language="en",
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


async def chain(db: AsyncSession, complaint_id: str | None) -> list[ComplaintEvent]:
    db.expunge_all()  # read back what the database stored
    rows = await db.scalars(
        select(ComplaintEvent)
        .where(ComplaintEvent.complaint_id == complaint_id)
        .order_by(ComplaintEvent.event_id)
    )
    return list(rows)


async def add(db: AsyncSession, complaint_id: str | None, action: str) -> None:
    await append_event(
        db,
        complaint_id=complaint_id,
        actor_type="officer",
        action=action,
        reason="तपासले",
        detail={"review_id": "T-R1", "count": 1, "flag": False},
        confidence=1,
    )


async def test_chain_survives_a_database_round_trip(db: AsyncSession) -> None:
    await add(db, "T-A1", "first")
    await add(db, "T-A1", "second")

    events = await chain(db, "T-A1")

    assert [e.action for e in events] == ["first", "second"]
    assert events[0].prev_hash == GENESIS
    assert events[1].prev_hash == events[0].hash
    assert chain_is_intact(events)


async def test_events_without_a_complaint_form_their_own_chain(db: AsyncSession) -> None:
    await add(db, "T-A1", "complaint_event")
    await add(db, None, "system_event")

    events = await chain(db, None)

    assert events[-1].action == "system_event"
    assert chain_is_intact(events)


@pytest.mark.parametrize(
    ("field", "value"),
    [("reason", "changed"), ("policy_rule", "other"), ("actor_type", "admin")],
)
async def test_tampering_is_detected(db: AsyncSession, field: str, value: str) -> None:
    await add(db, "T-A1", "first")
    events = await chain(db, "T-A1")

    setattr(events[0], field, value)  # in memory only, the table is append only

    assert not chain_is_intact(events)


async def test_removing_an_event_is_detected(db: AsyncSession) -> None:
    await add(db, "T-A1", "first")
    await add(db, "T-A1", "second")

    assert not chain_is_intact((await chain(db, "T-A1"))[1:])


async def test_unknown_complaint(db: AsyncSession) -> None:
    with pytest.raises(LookupError):
        await add(db, "T-missing", "first")
