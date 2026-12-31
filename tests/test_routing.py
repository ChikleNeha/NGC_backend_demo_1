import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db.models import (
    Category,
    Complaint,
    Department,
    Outbox,
    Promise,
    ReviewItem,
    StaffDepartment,
    StaffUser,
    WorkOrder,
)
from app.domain.routing import assign, route
from app.domain.sensitivity import CARRIED_KEY, Flags, screen
from app.domain.state_machine import Actor

pytestmark = pytest.mark.asyncio


def complaint(complaint_id: str, **extra: object) -> Complaint:
    values: dict[str, object] = {
        "complaint_id": complaint_id,
        "public_id": f"PUB-{complaint_id}",
        "language": "en",
        "input_mode": "text",
        "text_original_enc": b"x",
        "text_key_id": "k1",
        "text_masked": "masked",
        "status": "submitted",
        "category_id": "T-CAT",
        "sensitive": 0,
    }
    return Complaint(**(values | extra))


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
            session.add(Department(department_id="T-D1", name="One", webhook_id="W1"))
            for staff_id, name in (("T-DUTY", "Duty Officer"), ("T-FREE", "Other")):
                session.add(
                    StaffUser(
                        staff_id=staff_id,
                        email_hash=staff_id,
                        email_enc=b"x",
                        email_key_id="k1",
                        name=name,
                        role="officer",
                    )
                )
            await session.flush()
            for staff_id in ("T-DUTY", "T-FREE"):
                session.add(StaffDepartment(staff_id=staff_id, department_id="T-D1"))
            session.add(
                Category(
                    category_id="T-CAT",
                    category="Test",
                    responsible_department_id="T-D1",
                    default_assignee="Duty Officer",
                    sla_days=3,
                )
            )
            await session.flush()
            session.add(complaint("T-BUSY", status="assigned", assigned_staff_id="T-DUTY"))
            session.add(complaint("T-NEW"))
            await session.flush()
            yield session
        await transaction.rollback()
    await engine.dispose()


NO_FLAGS = Flags()


async def run(db: AsyncSession, seen: Flags = NO_FLAGS) -> Complaint:
    item = await db.get_one(Complaint, "T-NEW")
    await route(db, item, screen(seen, NO_FLAGS), seen)
    return item


async def test_duty_officer_is_preferred_even_when_busier(db: AsyncSession) -> None:
    result = await run(db)

    assert (result.status, result.assigned_staff_id) == ("assigned", "T-DUTY")
    order = (await db.scalars(select(WorkOrder).where(WorkOrder.complaint_id == "T-NEW"))).one()
    assert order.assignee_staff_id == "T-DUTY"
    sent = await db.scalars(select(Outbox).where(Outbox.payload["complaint_id"].astext == "T-NEW"))
    assert sent.one().payload["webhook_id"] == "W1"


async def test_inactive_duty_officer_is_skipped(db: AsyncSession) -> None:
    (await db.get_one(StaffUser, "T-DUTY")).active = 0
    await db.flush()

    assert (await run(db)).assigned_staff_id == "T-FREE"


async def test_no_officer_stays_in_the_department_queue(db: AsyncSession) -> None:
    for staff_id in ("T-DUTY", "T-FREE"):
        (await db.get_one(StaffUser, staff_id)).active = 0
    await db.flush()

    result = await run(db)

    assert (result.status, result.department_id) == ("triaged", "T-D1")
    topics = await db.scalars(
        select(Outbox.topic).where(Outbox.payload["complaint_id"].astext == "T-NEW")
    )
    assert list(topics) == ["admin_alert.no_officer"]


async def test_carried_flag_goes_to_review(db: AsyncSession) -> None:
    result = await run(db, Flags(sensitive=True))

    assert (result.status, result.sensitive) == ("flagged_for_review", 1)
    assert result.assigned_staff_id is None
    item = (await db.scalars(select(ReviewItem).where(ReviewItem.complaint_id == "T-NEW"))).one()
    assert item.suggestion_json[CARRIED_KEY]["sensitive"] is True


async def promises(db: AsyncSession) -> dict[str, str]:
    rows = await db.scalars(select(Promise).where(Promise.complaint_id == "T-NEW"))
    return {p.kind: p.status for p in rows}


async def alerts(db: AsyncSession) -> list[str]:
    query = select(Outbox.topic).where(Outbox.payload["complaint_id"].astext == "T-NEW")
    return list(await db.scalars(query))


async def test_review_gets_only_the_assignment_promise(db: AsyncSession) -> None:
    await run(db, Flags(sensitive=True))

    assert await promises(db) == {"assignment": "pending"}


async def test_routing_creates_each_promise_once(db: AsyncSession) -> None:
    await run(db)

    assert await promises(db) == {
        "assignment": "kept",
        "first_update": "pending",
        "resolution": "pending",
    }


async def test_late_assignment_is_broken(db: AsyncSession) -> None:
    (await db.get_one(Complaint, "T-NEW")).filed_at = datetime.now(UTC) - timedelta(days=5)

    await run(db)

    assert (await promises(db))["assignment"] == "broken"


@pytest.mark.parametrize("has_triage", [True, False])
async def test_unclassified_alerts_without_triage_officer(
    db: AsyncSession, has_triage: bool
) -> None:
    await db.execute(update(StaffUser).values(is_triage=False))
    (await db.get_one(StaffUser, "T-FREE")).is_triage = has_triage
    item = await db.get_one(Complaint, "T-NEW")
    item.category_id = None

    await route(db, item, screen(Flags(), None), Flags())

    assert item.status == "flagged_for_review"
    assert ("admin_alert.no_triage_officer" in await alerts(db)) is not has_triage


async def test_cross_department_move_is_notified(db: AsyncSession) -> None:
    item = await db.get_one(Complaint, "T-NEW")
    item.status = "flagged_for_review"
    category = await db.get_one(Category, "T-CAT")

    await assign(db, item, category, Actor.OFFICER, previous_department_id="T-D0")

    assert "department.reassigned" in await alerts(db)


async def test_sealed_unclassified_alerts_admin(db: AsyncSession) -> None:
    item = await db.get_one(Complaint, "T-NEW")
    item.category_id = None
    flags = Flags(sensitive=True)

    await route(db, item, screen(flags, None), flags)

    assert "admin_alert.no_triage_reveal" in await alerts(db)
