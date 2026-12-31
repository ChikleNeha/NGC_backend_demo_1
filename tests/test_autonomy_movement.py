"""Phase 7 Slice B: autonomy dial movement rule and idempotent audit trail."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.crypto import new_ulid
from app.db.models import (
    Category,
    Complaint,
    ComplaintEvent,
    Department,
    PolicyAutonomy,
    PolicyVersion,
    ReviewItem,
)
from app.db.session import create_db_engine, create_session_factory
from app.domain.autonomy import evaluate_autonomy_movements

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
NOW = datetime(2026, 6, 2, 3, 15, tzinfo=UTC)
CLEAN = text(
    "TRUNCATE complaints, complaint_events, review_items, policy_autonomy,"
    " policy_versions, categories, departments CASCADE"
)


@pytest_asyncio.fixture
async def db(migrated_url: str) -> AsyncIterator[Sessions]:
    engine = create_db_engine(SecretStr(migrated_url))
    factory = create_session_factory(engine)
    async with engine.begin() as connection:
        await connection.execute(CLEAN)
    yield factory
    async with engine.begin() as connection:
        await connection.execute(CLEAN)
    await engine.dispose()


async def _seed_dial(
    db: Sessions,
    *,
    level: int = 1,
    ceiling: int = 2,
    version_id: str | None = None,
) -> tuple[str, str, str, str]:
    department_id = new_ulid()
    category_id = new_ulid()
    create_version = version_id is None
    version_id = version_id or new_ulid()
    async with db.begin() as session:
        session.add(Department(department_id=department_id, name=f"Water {department_id[-4:]}"))
        await session.flush()
        session.add(
            Category(
                category_id=category_id,
                category="Water Supply",
                subcategory=f"Leakage {category_id[-4:]}",
                responsible_department_id=department_id,
                sla_days=3,
                sensitive=0,
                auto_resolution_allowed=1 if ceiling >= 2 else 0,
            )
        )
        if create_version:
            session.add(
                PolicyVersion(
                    policy_version_id=version_id,
                    version=int(new_ulid()[-4:], 36),
                    content_hash=new_ulid(),
                    status="active",
                    errors_json=None,
                    activated_by="test",
                    activated_at=NOW,
                    created_at=NOW,
                )
            )
        await session.flush()
        session.add(
            PolicyAutonomy(
                policy_version_id=version_id,
                department_id=department_id,
                category_id=category_id,
                level=level,
                ceiling=ceiling,
                rule_id=f"autonomy:{version_id}:{department_id}:{category_id}:L{level}",
                updated_by=None,
                updated_at=NOW,
            )
        )
    return department_id, category_id, version_id, new_ulid()


async def _seed_decisions(
    db: Sessions,
    *,
    department_id: str,
    category_id: str,
    version_id: str,
    outcomes: list[str],
    start: datetime,
) -> list[str]:
    complaint_id = new_ulid()
    async with db.begin() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=f"GRV-{complaint_id[-7:]}",
                language="en",
                input_mode="text",
                text_original_enc=b"x",
                text_key_id="v1",
                text_masked="masked",
                category_id=category_id,
                department_id=department_id,
                policy_version_id=version_id,
                status="flagged_for_review",
                filed_at=start - timedelta(days=1),
                status_changed_at=start - timedelta(days=1),
            )
        )
        await session.flush()
        ids: list[str] = []
        for index, outcome in enumerate(outcomes):
            review_id = new_ulid()
            ids.append(review_id)
            session.add(
                ReviewItem(
                    review_id=review_id,
                    complaint_id=complaint_id,
                    rule="autonomy_check",
                    suggestion_json={},
                    confidence_label=None,
                    status=outcome,
                    decided_by=None,
                    decided_at=start + timedelta(seconds=index + 1),
                    decision_reason="override reason" if outcome == "overridden" else None,
                    created_at=start,
                )
            )
    return ids


async def test_promotes_one_level_at_90_percent_and_rerun_is_idempotent(db: Sessions) -> None:
    dept, cat, version, _ = await _seed_dial(db, level=0, ceiling=2)
    await _seed_decisions(
        db,
        department_id=dept,
        category_id=cat,
        version_id=version,
        outcomes=["approved"] * 18 + ["edited", "overridden"],
        start=NOW - timedelta(hours=2),
    )
    async with db.begin() as session:
        report = await evaluate_autonomy_movements(session, now=NOW)
    assert report.evaluated == 1
    assert report.promoted == 1
    assert report.movements[0].old_level == 0
    assert report.movements[0].new_level == 1
    assert report.movements[0].accepted == 18
    assert report.movements[0].total == 20

    async with db.begin() as session:
        row = await session.scalar(
            select(PolicyAutonomy).where(PolicyAutonomy.policy_version_id == version)
        )
        assert row is not None
        assert row.level == 1
        assert row.last_evaluated_at is not None
        assert row.last_evaluated_review_id is not None
        events = list(
            await session.scalars(
                select(ComplaintEvent).where(ComplaintEvent.action == "autonomy_movement")
            )
        )
        assert len(events) == 1
        detail = events[0].detail_json
        assert detail is not None
        assert detail["old_level"] == 0 and detail["new_level"] == 1
        assert detail["accepted"] == 18 and detail["total"] == 20
        assert detail["rule_id"].endswith(":L1")
        assert events[0].policy_rule and events[0].policy_rule.endswith(":L1")

    # Nightly rerun sees no new decisions: no level change and no duplicate audit row.
    async with db.begin() as session:
        rerun = await evaluate_autonomy_movements(session, now=NOW + timedelta(days=1))
    assert rerun.evaluated == 0
    async with db.begin() as session:
        count = len(
            list(
                await session.scalars(
                    select(ComplaintEvent).where(ComplaintEvent.action == "autonomy_movement")
                )
            )
        )
        assert count == 1

    # More approvals can move only one level per run, then stop at the ceiling.
    await _seed_decisions(
        db,
        department_id=dept,
        category_id=cat,
        version_id=version,
        outcomes=["approved"] * 20,
        start=NOW + timedelta(hours=1),
    )
    async with db.begin() as session:
        second = await evaluate_autonomy_movements(session, now=NOW + timedelta(days=2))
    assert second.movements[0].old_level == 1
    assert second.movements[0].new_level == 2
    await _seed_decisions(
        db,
        department_id=dept,
        category_id=cat,
        version_id=version,
        outcomes=["approved"] * 20,
        start=NOW + timedelta(days=1, hours=2),
    )
    async with db.begin() as session:
        third = await evaluate_autonomy_movements(session, now=NOW + timedelta(days=3))
    assert third.movements[0].old_level == 2
    assert third.movements[0].new_level == 2
    assert third.movements[0].movement == "unchanged"


async def test_demotes_below_75_and_edits_overrides_not_accepted(db: Sessions) -> None:
    dept, cat, version, _ = await _seed_dial(db, level=2, ceiling=2)
    await _seed_decisions(
        db,
        department_id=dept,
        category_id=cat,
        version_id=version,
        outcomes=["approved"] * 14 + ["edited"] * 3 + ["overridden"] * 3,
        start=NOW - timedelta(hours=2),
    )
    async with db.begin() as session:
        report = await evaluate_autonomy_movements(session, now=NOW)
    assert report.demoted == 1
    assert report.movements[0].accepted == 14
    assert report.movements[0].total == 20
    assert report.movements[0].old_level == 2
    assert report.movements[0].new_level == 1


async def test_75_percent_is_not_demoted_and_floor_zero_enforced(db: Sessions) -> None:
    dept, cat, version, _ = await _seed_dial(db, level=1, ceiling=2)
    await _seed_decisions(
        db,
        department_id=dept,
        category_id=cat,
        version_id=version,
        outcomes=["approved"] * 15 + ["edited"] * 5,
        start=NOW - timedelta(hours=2),
    )
    async with db.begin() as session:
        report = await evaluate_autonomy_movements(session, now=NOW)
    assert report.evaluated == 1
    assert report.demoted == 0
    assert report.movements[0].old_level == 1
    assert report.movements[0].new_level == 1

    # Floor: level 0 with poor acceptance stays 0.
    dept2, cat2, version2, _ = await _seed_dial(db, level=0, ceiling=2, version_id=version)
    await _seed_decisions(
        db,
        department_id=dept2,
        category_id=cat2,
        version_id=version2,
        outcomes=["approved"] * 10 + ["overridden"] * 10,
        start=NOW - timedelta(hours=2),
    )
    async with db.begin() as session:
        floor = await evaluate_autonomy_movements(session, now=NOW + timedelta(minutes=1))
    matching = [m for m in floor.movements if m.category_id == cat2]
    assert matching and matching[0].old_level == 0 and matching[0].new_level == 0


async def test_sensitive_ceiling_zero_stays_zero(db: Sessions) -> None:
    dept, cat, version, _ = await _seed_dial(db, level=0, ceiling=0)
    await _seed_decisions(
        db,
        department_id=dept,
        category_id=cat,
        version_id=version,
        outcomes=["approved"] * 20,
        start=NOW - timedelta(hours=2),
    )
    async with db.begin() as session:
        report = await evaluate_autonomy_movements(session, now=NOW)
    assert report.evaluated == 1
    assert report.movements[0].old_level == 0
    assert report.movements[0].new_level == 0
    assert report.movements[0].movement == "unchanged"
    async with db.begin() as session:
        row = await session.scalar(
            select(PolicyAutonomy).where(PolicyAutonomy.policy_version_id == version)
        )
        assert row is not None and row.level == 0


async def test_fewer_than_20_decisions_are_kept_for_next_run(db: Sessions) -> None:
    dept, cat, version, _ = await _seed_dial(db, level=0, ceiling=2)
    await _seed_decisions(
        db,
        department_id=dept,
        category_id=cat,
        version_id=version,
        outcomes=["approved"] * 10,
        start=NOW - timedelta(hours=3),
    )
    async with db.begin() as session:
        first = await evaluate_autonomy_movements(session, now=NOW)
    assert first.evaluated == 0
    await _seed_decisions(
        db,
        department_id=dept,
        category_id=cat,
        version_id=version,
        outcomes=["approved"] * 10,
        start=NOW - timedelta(hours=1),
    )
    async with db.begin() as session:
        second = await evaluate_autonomy_movements(session, now=NOW)
    assert second.evaluated == 1
    assert second.promoted == 1
    assert second.movements[0].total == 20
