"""Phase 7 Slice C: Fix Watcher links, recurrence risk and officer notification."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import staff_complaints
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.auth.crypto import new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    Category,
    Complaint,
    ComplaintEvent,
    Department,
    FixWatchLink,
    Notification,
    Outbox,
    Promise,
    RiskScore,
    StaffDepartment,
    StaffUser,
)
from app.db.session import create_db_engine, create_session_factory
from app.domain.audit import chain_is_intact
from app.domain.closure import linked_earlier_cases
from app.domain.fix_watcher import find_earlier_closed_case, link_fix_watch
from app.domain.notifications import (
    TOPIC_FIX_WATCH_RECURRENCE,
    NoopSender,
    handle_outbox_topic,
)
from app.domain.risk import current_risk

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
NOW = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
CLEAN = text(
    "TRUNCATE complaints, complaint_events, promises, notifications, outbox,"
    " risk_scores, complaint_clusters, cluster_members, categories, departments,"
    " staff_users, staff_departments, review_items, citizens, evidence_items,"
    " closure_verifications, confirmation_reminders, fix_watch_links CASCADE"
)


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(
        self,
        token: str,
        subject_id: str,
        role: str,
        department_ids: tuple[str, ...] = (),
    ) -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type="staff",
            subject_id=subject_id,
            role=role,
            department_ids=department_ids,
            remember=False,
            device_hash=None,
            step_up_at=None,
            transport="bearer",
        )

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token not in self.principals:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principals[token]


class FakeLimiter:
    async def hit(self, rules: object) -> SimpleNamespace:
        return SimpleNamespace(raise_if_blocked=lambda: None, headers=lambda: {})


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


@pytest_asyncio.fixture
async def client(
    db: Sessions,
    auth_settings: Settings,
) -> AsyncIterator[tuple[AsyncClient, FakeSessions]]:
    sessions = FakeSessions()
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(staff_complaints.router)
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=FakeLimiter(),  # type: ignore[arg-type]
        settings=auth_settings,
    )

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with db() as session:
            yield session

    app.dependency_overrides[staff_complaints.get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http, sessions


def _settings(auth_settings: Settings, **updates: object) -> Settings:
    return auth_settings.model_copy(update=updates)


async def _dept_and_category(db: Sessions, name: str = "Water") -> tuple[str, str]:
    department_id = new_ulid()
    category_id = new_ulid()
    async with db.begin() as session:
        session.add(Department(department_id=department_id, name=name))
        await session.flush()
        session.add(
            Category(
                category_id=category_id,
                category=f"{name} category",
                subcategory="Leakage",
                responsible_department_id=department_id,
                sla_days=10,
                sensitive=0,
                auto_resolution_allowed=0,
            )
        )
    return department_id, category_id


async def _officer(
    db: Sessions,
    department_id: str,
    *,
    active: int = 1,
) -> str:
    staff_id = new_ulid()
    async with db.begin() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=staff_id,
                email_enc=b"x",
                email_key_id="v1",
                role="officer",
                active=active,
            )
        )
        await session.flush()
        session.add(StaffDepartment(staff_id=staff_id, department_id=department_id))
    return staff_id


async def _complaint(
    db: Sessions,
    *,
    department_id: str,
    category_id: str,
    status: str = "submitted",
    filed_at: datetime = NOW,
    closed_at: datetime | None = None,
    resolved_at: datetime | None = None,
    locality: str = "Market",
    assigned_staff_id: str | None = None,
    public_id: str | None = None,
    text_masked: str = "Water leak near 9876543210",
) -> tuple[str, str]:
    complaint_id = new_ulid()
    public_id = public_id or f"GRV-{complaint_id[-7:]}"
    async with db.begin() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id,
                language="en",
                input_mode="text",
                text_original_enc=b"sealed",
                text_key_id="v1",
                text_masked=text_masked,
                category_id=category_id,
                department_id=department_id,
                locality=locality,
                taluka="Pune",
                status=status,
                filed_at=filed_at,
                status_changed_at=filed_at,
                closed_at=closed_at,
                resolved_at=resolved_at,
                assigned_staff_id=assigned_staff_id,
            )
        )
    return complaint_id, public_id


async def _promise(db: Sessions, complaint_id: str) -> str:
    promise_id = new_ulid()
    async with db.begin() as session:
        session.add(
            Promise(
                promise_id=promise_id,
                complaint_id=complaint_id,
                seq=1,
                kind="resolution",
                text="resolution promise",
                due_at=NOW + timedelta(days=5),
                status="pending",
                created_at=NOW,
                prev_hash="a" * 64,
                hash="b" * 64,
            )
        )
    return promise_id


async def test_matching_closed_case_links_once_preserves_case_and_raises_risk(
    db: Sessions, auth_settings: Settings
) -> None:
    dept, category = await _dept_and_category(db)
    officer = await _officer(db, dept)
    earlier_id, earlier_public = await _complaint(
        db,
        department_id=dept,
        category_id=category,
        status="closed",
        filed_at=NOW - timedelta(days=25),
        closed_at=NOW - timedelta(days=10),
        resolved_at=NOW - timedelta(days=10),
        public_id="GRV-EARLY01",
        text_masked="EARLIER-RAW-MARKER",
    )
    new_id, new_public = await _complaint(
        db,
        department_id=dept,
        category_id=category,
        status="submitted",
        filed_at=NOW,
        assigned_staff_id=officer,
        public_id="GRV-NEW0001",
        text_masked="NEW-RAW-TEXT-MARKER",
    )
    promise_id = await _promise(db, new_id)

    async with db.begin() as session:
        new = await session.get(Complaint, new_id)
        assert new is not None
        found = await find_earlier_closed_case(session, new, now=NOW, settings=auth_settings)
        assert found is not None and found.complaint_id == earlier_id

        link = await link_fix_watch(session, new, now=NOW, settings=auth_settings)
        assert link is not None
        link_id = link.link_id
        again = await link_fix_watch(session, new, now=NOW, settings=auth_settings)
        assert again is not None and again.link_id == link_id

        links = list(await session.scalars(select(FixWatchLink)))
        assert len(links) == 1
        assert links[0].complaint_id == new_id
        assert links[0].earlier_complaint_id == earlier_id

        # The new complaint keeps its own identity, status, text and promise.
        assert new.complaint_id == new_id
        assert new.public_id == new_public
        assert new.status == "submitted"
        assert new.text_masked == "NEW-RAW-TEXT-MARKER"
        promise = await session.get(Promise, promise_id)
        assert promise is not None
        assert promise.text == "resolution promise"
        assert promise.status == "pending"
        earlier = await session.get(Complaint, earlier_id)
        assert earlier is not None
        assert earlier.public_id == earlier_public
        assert earlier.status == "closed"

        # One idempotent audit event and one outbox row, IDs only.
        events = list(
            await session.scalars(
                select(ComplaintEvent)
                .where(ComplaintEvent.complaint_id == new_id)
                .order_by(ComplaintEvent.event_id)
            )
        )
        assert [event.action for event in events] == ["fix_watch_linked"]
        assert chain_is_intact(events)
        assert "NEW-RAW-TEXT-MARKER" not in str(events[0].detail_json)
        outbox = list(await session.scalars(select(Outbox)))
        assert len(outbox) == 1
        assert outbox[0].topic == TOPIC_FIX_WATCH_RECURRENCE
        assert set(outbox[0].payload) == {
            "complaint_id",
            "earlier_complaint_id",
            "link_id",
        }
        assert outbox[0].payload["complaint_id"] == new_id
        assert outbox[0].payload["earlier_complaint_id"] == earlier_id
        assert "NEW-RAW-TEXT-MARKER" not in str(outbox[0].payload)

        # Recurrence risk is raised to high and records the link factor.
        risk = await session.scalar(
            select(RiskScore).where(
                RiskScore.complaint_id == new_id, RiskScore.kind == "recurrence"
            )
        )
        assert risk is not None
        assert risk.level == "high"
        assert risk.score >= 0.70
        assert risk.factors_json["fix_watch_linked"] is True
        assert risk.factors_json["fix_watch_link_id"] == link_id
        summary = await current_risk(session, new_id)
        assert summary is not None and summary.level == "high"


async def test_window_and_similarity_filters_prevent_false_links(
    db: Sessions, auth_settings: Settings
) -> None:
    dept, category = await _dept_and_category(db)
    other_dept, other_category = await _dept_and_category(db, name="Roads")
    await _complaint(
        db,
        department_id=dept,
        category_id=category,
        status="closed",
        filed_at=NOW - timedelta(days=25),
        closed_at=NOW - timedelta(days=10),
        resolved_at=NOW - timedelta(days=10),
        locality="Market",
    )
    # Same locality but a different category/department is not a match.
    world_id, _ = await _complaint(
        db,
        department_id=other_dept,
        category_id=other_category,
        locality="Market",
        filed_at=NOW,
    )
    # Same category but a different locality is not a match.
    different_locality, _ = await _complaint(
        db,
        department_id=dept,
        category_id=category,
        locality="River",
        filed_at=NOW,
    )
    # Same category and locality, but outside the configured 30 day window.
    await _complaint(
        db,
        department_id=dept,
        category_id=category,
        status="closed",
        filed_at=NOW - timedelta(days=60),
        closed_at=NOW - timedelta(days=45),
        resolved_at=NOW - timedelta(days=45),
        locality="Hill",
    )
    outside_id, _ = await _complaint(
        db,
        department_id=dept,
        category_id=category,
        locality="Hill",
        filed_at=NOW,
    )
    # A pending resolution is not closed yet and must not trigger Fix Watcher.
    await _complaint(
        db,
        department_id=dept,
        category_id=category,
        status="resolved_pending_confirmation",
        filed_at=NOW - timedelta(days=5),
        resolved_at=NOW - timedelta(days=2),
        locality="Lake",
    )
    pending_id, _ = await _complaint(
        db,
        department_id=dept,
        category_id=category,
        locality="Lake",
        filed_at=NOW,
    )

    async with db.begin() as session:
        for complaint_id in (world_id, different_locality, outside_id, pending_id):
            complaint = await session.get(Complaint, complaint_id)
            assert complaint is not None
            assert await link_fix_watch(session, complaint, now=NOW, settings=auth_settings) is None
        assert await session.scalar(select(func.count()).select_from(FixWatchLink)) == 0

    # The window setting is honoured: the 10-day-old Market case does not match
    # when the window is shorter, but the 45-day-old Hill case matches at 60 days.
    short = _settings(auth_settings, fix_watcher_window_days=5)
    async with db.begin() as session:
        world = await session.get(Complaint, world_id)
        assert world is not None
        assert await link_fix_watch(session, world, now=NOW, settings=short) is None
        outside = await session.get(Complaint, outside_id)
        assert outside is not None
        assert (
            await link_fix_watch(
                session,
                outside,
                now=NOW,
                settings=_settings(auth_settings, fix_watcher_window_days=60),
            )
            is not None
        )


async def test_officer_is_notified_once_and_fallback_is_department_scoped(
    db: Sessions, auth_settings: Settings
) -> None:
    dept, category = await _dept_and_category(db)
    officer = await _officer(db, dept)
    inactive = await _officer(db, dept, active=0)
    other_dept, _ = await _dept_and_category(db, name="Other")
    other_officer = await _officer(db, other_dept)
    await _complaint(
        db,
        department_id=dept,
        category_id=category,
        status="closed",
        filed_at=NOW - timedelta(days=20),
        closed_at=NOW - timedelta(days=5),
        resolved_at=NOW - timedelta(days=5),
        locality="Market",
    )
    # Unassigned case falls back to active officers in its own department.
    new_id, new_public = await _complaint(
        db,
        department_id=dept,
        category_id=category,
        locality="Market",
        filed_at=NOW,
        public_id="GRV-FALLBK",
        text_masked="PRIVATE-MARKER-XYZ",
    )
    async with db.begin() as session:
        new = await session.get(Complaint, new_id)
        assert new is not None
        await link_fix_watch(
            session,
            new,
            now=NOW,
            settings=_settings(auth_settings, fix_watcher_window_days=30),
        )
        outbox = await session.scalar(select(Outbox))
        assert outbox is not None
        delivered = await handle_outbox_topic(session, outbox, sender=NoopSender())
        assert delivered == 1
        rows = list(await session.scalars(select(Notification)))
        assert len(rows) == 1
        notification = rows[0]
        assert notification.recipient_type == "staff"
        assert notification.recipient_id == officer
        assert notification.template_key == TOPIC_FIX_WATCH_RECURRENCE
        assert new_public in notification.body
        assert "PRIVATE-MARKER-XYZ" not in notification.body
        # Inactive and other-department officers are not recipients.
        assert inactive != notification.recipient_id
        assert other_officer != notification.recipient_id
        # Re-delivery of the same outbox row is deduplicated.
        delivered_again = await handle_outbox_topic(session, outbox, sender=NoopSender())
        assert delivered_again == 0
        count = await session.scalar(select(func.count()).select_from(Notification))
        assert count == 1


async def test_staff_detail_exposes_linked_case_and_is_department_scoped(
    db: Sessions,
    auth_settings: Settings,
    client: tuple[AsyncClient, FakeSessions],
) -> None:
    http, sessions = client
    dept_a, category_a = await _dept_and_category(db, name="DeptA")
    dept_b, category_b = await _dept_and_category(db, name="DeptB")
    officer_a = await _officer(db, dept_a)
    officer_b = await _officer(db, dept_b)
    sessions.add("a", officer_a, "officer", (dept_a,))
    sessions.add("b", officer_b, "officer", (dept_b,))

    earlier_a, earlier_public_a = await _complaint(
        db,
        department_id=dept_a,
        category_id=category_a,
        status="closed",
        filed_at=NOW - timedelta(days=20),
        closed_at=NOW - timedelta(days=5),
        resolved_at=NOW - timedelta(days=5),
        locality="Market",
        public_id="GRV-OLDA001",
    )
    await _complaint(
        db,
        department_id=dept_b,
        category_id=category_b,
        status="closed",
        filed_at=NOW - timedelta(days=20),
        closed_at=NOW - timedelta(days=5),
        resolved_at=NOW - timedelta(days=5),
        locality="Market",
        public_id="GRV-OLDB001",
    )
    new_a, public_a = await _complaint(
        db,
        department_id=dept_a,
        category_id=category_a,
        locality="Market",
        filed_at=NOW,
        public_id="GRV-NEWA001",
    )
    new_b, public_b = await _complaint(
        db,
        department_id=dept_b,
        category_id=category_b,
        locality="Market",
        filed_at=NOW,
        public_id="GRV-NEWB001",
    )
    async with db.begin() as session:
        complaint = await session.get(Complaint, new_a)
        assert complaint is not None
        await link_fix_watch(
            session,
            complaint,
            now=NOW,
            settings=_settings(auth_settings, fix_watcher_window_days=30),
        )
        complaint_b = await session.get(Complaint, new_b)
        assert complaint_b is not None
        await link_fix_watch(
            session,
            complaint_b,
            now=NOW,
            settings=_settings(auth_settings, fix_watcher_window_days=30),
        )
        # Helper only returns an earlier case scoped to the requested department.
        allowed = await linked_earlier_cases(session, new_a, department_id=dept_a)
        assert [case.complaint_id for case in allowed] == [earlier_a]
        assert allowed[0].public_id == earlier_public_a
        assert await linked_earlier_cases(session, new_a, department_id=dept_b) == []

    response = await http.get(
        f"/v1/staff/complaints/{public_a}",
        headers={"Authorization": "Bearer a"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert [case["complaint_id"] for case in body["linked_earlier_cases"]] == [earlier_a]
    assert body["linked_earlier_cases"][0]["public_id"] == earlier_public_a
    assert body["linked_earlier_cases"][0]["status"] == "closed"

    # Another department's officer gets 404 and never sees either case.
    hidden = await http.get(
        f"/v1/staff/complaints/{public_a}",
        headers={"Authorization": "Bearer b"},
    )
    assert hidden.status_code == 404
    own = await http.get(
        f"/v1/staff/complaints/{public_b}",
        headers={"Authorization": "Bearer b"},
    )
    assert own.status_code == 200
    assert own.json()["linked_earlier_cases"][0]["public_id"] == "GRV-OLDB001"
