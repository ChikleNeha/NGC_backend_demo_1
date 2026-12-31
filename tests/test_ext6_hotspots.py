"""Ext6 recurring hotspots and possible root-cause proposals."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import staff_hotspots
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.rate_limit import RateLimiter
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    Category,
    Complaint,
    Department,
    HotspotProposal,
    Incident,
    IncidentComplaint,
)
from app.db.session import create_db_engine, create_session_factory
from app.domain.hotspots import detect_recurrence, group_incidents

pytestmark = pytest.mark.asyncio
Sessions = async_sessionmaker[AsyncSession]
CLEAN = text(
    "TRUNCATE complaints, complaint_events, incidents, incident_complaints,"
    " hotspot_proposals, automation_triggers, categories, departments, demo_clock CASCADE"
)
SETTINGS = cast(
    Settings,
    SimpleNamespace(
        hotspot_incident_window_days=14,
        hotspot_recurrence_window_days=180,
        hotspot_similarity_min=0.35,
        hotspot_related_categories=[],
    ),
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


async def add_category(db: Sessions, *, name: str = "Water", priority: str | None = None) -> str:
    department_id, category_id = new_ulid(), new_ulid()
    async with db.begin() as session:
        session.add(Department(department_id=department_id, name="Dept"))
        await session.flush()
        session.add(
            Category(
                category_id=category_id,
                category=name,
                responsible_department_id=department_id,
                sla_days=5,
                priority=priority,
            )
        )
    return category_id


async def add_complaint(
    db: Sessions,
    *,
    category_id: str,
    filed_at: datetime,
    taluka: str = "Hingna",
    locality: str = "Ward 4",
    body: str = "Water pipeline leakage flooding the main road near the market",
    status: str = "in_progress",
    data_origin: str = "live",
    closed_at: datetime | None = None,
) -> str:
    complaint_id = new_ulid()
    async with db.begin() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=f"GRV-{complaint_id[-7:]}",
                language="en",
                input_mode="text",
                text_original_enc=b"sealed",
                text_key_id="v1",
                text_masked=body,
                category_id=category_id,
                taluka=taluka,
                locality=locality,
                status=status,
                data_origin=data_origin,
                filed_at=filed_at,
                status_changed_at=filed_at,
                closed_at=closed_at,
            )
        )
    return complaint_id


async def test_five_similar_reports_become_one_incident_without_proposal(db: Sessions) -> None:
    category = await add_category(db)
    start = datetime(2026, 6, 1, 9, tzinfo=UTC)
    for index in range(5):
        await add_complaint(db, category_id=category, filed_at=start + timedelta(days=index))
    async with db.begin() as session:
        report = await group_incidents(session, settings=SETTINGS)
        assert report.incidents_created == 1
        assert report.complaints_grouped == 5
        recurrent = await detect_recurrence(session, settings=SETTINGS)
        assert recurrent.proposals_created == 0
        assert await session.scalar(select(func.count()).select_from(Incident)) == 1
        assert await session.scalar(select(func.count()).select_from(IncidentComplaint)) == 5


async def test_separate_incidents_months_apart_create_one_proposal(db: Sessions) -> None:
    category = await add_category(db)
    points = [datetime(2026, 1, 10, tzinfo=UTC), datetime(2026, 4, 10, tzinfo=UTC)]
    for point in points:
        await add_complaint(
            db,
            category_id=category,
            filed_at=point,
            status="closed",
            closed_at=point + timedelta(days=2),
        )
    await add_complaint(
        db,
        category_id=category,
        filed_at=datetime(2026, 7, 10, tzinfo=UTC),
    )
    async with db.begin() as session:
        await group_incidents(session, settings=SETTINGS)
        report = await detect_recurrence(session, settings=SETTINGS)
        assert report.proposals_created == 1
        proposal = await session.scalar(select(HotspotProposal))
        assert proposal is not None
        assert proposal.recurrence_count == 3
        assert len(proposal.incident_ids) == 3
        assert len(proposal.case_ids) == 3
        assert "possible cause" in proposal.summary.lower()
        assert "possible cause" in proposal.suggestion.lower()
        assert proposal.data_origin == "live"
        # Rerunning detection creates no duplicate incident or proposal.
        await group_incidents(session, settings=SETTINGS)
        again = await detect_recurrence(session, settings=SETTINGS)
        assert again.proposals_created == 0
        assert await session.scalar(select(func.count()).select_from(HotspotProposal)) == 1


async def test_related_categories_only_through_config(db: Sessions) -> None:
    first = await add_category(db, name="Pipeline")
    second = await add_category(db, name="Pothole")
    first_point = datetime(2026, 1, 1, tzinfo=UTC)
    await add_complaint(
        db,
        category_id=first,
        filed_at=first_point,
        body="Pipeline leakage flooding the road",
        status="closed",
        closed_at=first_point + timedelta(days=1),
    )
    await add_complaint(
        db,
        category_id=second,
        filed_at=datetime(2026, 5, 1, tzinfo=UTC),
        body="Pipeline leakage flooding the road",
    )
    async with db.begin() as session:
        await group_incidents(session, settings=SETTINGS)
        assert (await detect_recurrence(session, settings=SETTINGS)).proposals_created == 0
    related = cast(
        Settings,
        SimpleNamespace(
            hotspot_incident_window_days=14,
            hotspot_recurrence_window_days=180,
            hotspot_similarity_min=0.35,
            hotspot_related_categories=[f"{first}:{second}"],
        ),
    )
    async with db.begin() as session:
        report = await detect_recurrence(session, settings=related)
        assert report.proposals_created == 1
        proposal = await session.scalar(select(HotspotProposal))
        assert proposal is not None and proposal.related_category_ids == [first]


async def test_dissimilar_text_different_taluka_and_old_gap_do_not_group_or_propose(
    db: Sessions,
) -> None:
    category = await add_category(db)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    await add_complaint(
        db, category_id=category, filed_at=start, body="Water pipeline burst in the market"
    )
    await add_complaint(
        db,
        category_id=category,
        filed_at=start + timedelta(days=1),
        body="Streetlight pole is dark near the school",
    )
    await add_complaint(
        db,
        category_id=category,
        filed_at=start + timedelta(days=1),
        taluka="Another taluka",
        body="Water pipeline burst in the market",
    )
    await add_complaint(
        db,
        category_id=category,
        filed_at=start,
        body="Water pipeline burst in the market",
        status="closed",
        closed_at=start + timedelta(days=1),
    )
    await add_complaint(
        db,
        category_id=category,
        filed_at=start + timedelta(days=300),
        body="Water pipeline burst in the market",
    )
    async with db.begin() as session:
        await group_incidents(session, settings=SETTINGS)
        report = await detect_recurrence(session, settings=SETTINGS)
        assert report.proposals_created == 0
        incidents = await session.scalar(select(func.count()).select_from(Incident))
        assert incidents is not None and incidents >= 3


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(self, token: str, subject_id: str, role: str) -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type="staff" if role != "citizen" else "citizen",
            subject_id=subject_id,
            role=role,
            department_ids=(),
            remember=False,
            device_hash=None,
            step_up_at=None,
            transport="bearer",
        )

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token not in self.principals:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principals[token]


@pytest_asyncio.fixture
async def client(
    db: Sessions, auth_settings: Settings, auth_redis: object
) -> AsyncIterator[AsyncClient]:
    sessions = FakeSessions()
    sessions.add("officer", "officer-1", "officer")
    sessions.add("citizen", "citizen-1", "citizen")
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(staff_hotspots.router)
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=RateLimiter(auth_redis),  # type: ignore[arg-type]
        settings=auth_settings,
    )

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with db() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


async def test_decision_persists_and_roles_are_enforced(client: AsyncClient, db: Sessions) -> None:
    category = await add_category(db)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    await add_complaint(
        db,
        category_id=category,
        filed_at=start,
        status="closed",
        closed_at=start + timedelta(days=1),
    )
    await add_complaint(db, category_id=category, filed_at=datetime(2026, 5, 1, tzinfo=UTC))
    async with db.begin() as session:
        await group_incidents(session, settings=SETTINGS)
        await detect_recurrence(session, settings=SETTINGS)
        proposal = await session.scalar(select(HotspotProposal))
        assert proposal is not None
        proposal_id = proposal.proposal_id
    denied = await client.get(
        "/v1/staff/hotspots/proposals", headers={"Authorization": "Bearer citizen"}
    )
    assert denied.status_code == 403
    listed = await client.get(
        "/v1/staff/hotspots/proposals",
        params={"status": "open", "taluka": "Hingna"},
        headers={"Authorization": "Bearer officer"},
    )
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 1
    response = await client.post(
        f"/v1/staff/hotspots/proposals/{proposal_id}/decision",
        json={"decision": "accept", "reason": "Inspect this week"},
        headers={"Authorization": "Bearer officer", "Idempotency-Key": "decision-1"},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "accepted"
    async with db() as session:
        row = await session.get(HotspotProposal, proposal_id)
        assert row is not None and row.status == "accepted" and row.decided_by == "officer-1"
