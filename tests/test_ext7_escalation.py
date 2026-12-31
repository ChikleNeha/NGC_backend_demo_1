"""Ext7: Reopening and escalation ladder tests.

See doc/phases/Ext7_Escalation.md and doc/Constellation_Civic_Extensions_Addendum_v1.md (A5).

The ladder itself lives in ``app.domain.escalation`` (``trigger_escalation`` and
``check_escalations``). The HTTP surface is the citizen ``/confirm`` dispute path plus
the admin assignment endpoints.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import admin_escalation, complaints
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.rate_limit import RateLimiter
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    Category,
    Citizen,
    Complaint,
    Department,
    EscalationAssignment,
    EscalationEvent,
    StaffDepartment,
    StaffUser,
)
from app.domain.escalation import check_escalations, trigger_escalation

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
NOW = datetime.now(UTC).replace(microsecond=0)

ADMIN_TOKEN = "admin-token"
CITIZEN_TOKEN = "me"


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(self, token: str, subject_id: str, role: str = "citizen") -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type="citizen" if role == "citizen" else "staff",
            subject_id=subject_id,
            role=role,
            department_ids=(),
            remember=False,
            device_hash=None,
            step_up_at=datetime.now(UTC) if role == "admin" else None,
            transport="bearer",
        )

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token not in self.principals:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principals[token]


@pytest.fixture
def sessions() -> FakeSessions:
    fake = FakeSessions()
    fake.add(ADMIN_TOKEN, "ADMIN-TEST", role="admin")
    return fake


@pytest_asyncio.fixture
async def client(
    db: Sessions,
    auth_settings: Settings,
    auth_redis: object,
    sessions: FakeSessions,
) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(complaints.router)
    app.include_router(admin_escalation.router)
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


def confirm_headers(token: str = CITIZEN_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid.uuid4())}


def admin_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {ADMIN_TOKEN}"}


# ---------------------------------------------------------------------------
# Data helpers (each test gets a clean identity/complaint schema via `db`)
# ---------------------------------------------------------------------------


async def add_citizen(db: Sessions) -> str:
    citizen_id = new_ulid()
    async with db() as session:
        session.add(
            Citizen(
                citizen_id=citizen_id,
                phone_hash=citizen_id,
                phone_enc=b"x",
                phone_key_id="v1",
                phone_last4="0000",
            )
        )
        await session.commit()
    return citizen_id


async def add_category(db: Sessions) -> tuple[SimpleNamespace, SimpleNamespace]:
    department_id, category_id = new_ulid(), new_ulid()
    async with db() as session:
        session.add(Department(department_id=department_id, name="Water Department"))
        await session.flush()
        session.add(
            Category(
                category_id=category_id,
                category="Water supply",
                subcategory="No water",
                responsible_department_id=department_id,
                sla_days=5,
            )
        )
        await session.commit()
    return (
        SimpleNamespace(category_id=category_id),
        SimpleNamespace(department_id=department_id),
    )


async def add_staff_user(
    db: Sessions,
    *,
    role: str = "officer",
    department_id: str,
    active: int = 1,
) -> SimpleNamespace:
    staff_id = new_ulid()
    async with db() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=staff_id,
                email_enc=b"x",
                email_key_id="v1",
                role=role,
                active=active,
            )
        )
        await session.flush()
        session.add(StaffDepartment(staff_id=staff_id, department_id=department_id))
        await session.commit()
    return SimpleNamespace(staff_id=staff_id)


async def add_complaint(
    db: Sessions,
    *,
    citizen_id: str | None,
    public_id: str,
    status: str,
    category_id: str | None = None,
    department_id: str | None = None,
    assigned_staff_id: str | None = None,
    filed_at: datetime | None = None,
    sla_due_at: datetime | None = None,
    escalation_level: int = 0,
    escalation_due_at: datetime | None = None,
) -> str:
    complaint_id = new_ulid()
    async with db() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id,
                citizen_id=citizen_id,
                language="en",
                input_mode="text",
                text_original_enc=b"secret",
                text_key_id="v1",
                text_masked="masked text",
                status=status,
                category_id=category_id,
                department_id=department_id,
                assigned_staff_id=assigned_staff_id,
                filed_at=filed_at or NOW - timedelta(days=1),
                sla_due_at=sla_due_at,
                escalation_level=escalation_level,
                escalation_due_at=escalation_due_at,
            )
        )
        await session.commit()
    return complaint_id


async def add_assignment(db: Sessions, department_id: str, level: int, staff_id: str) -> None:
    async with db() as session:
        session.add(
            EscalationAssignment(department_id=department_id, level=level, staff_id=staff_id)
        )
        await session.commit()


async def escalation_events(db: Sessions, complaint_id: str) -> list[EscalationEvent]:
    async with db() as session:
        return list(
            await session.scalars(
                select(EscalationEvent)
                .where(EscalationEvent.complaint_id == complaint_id)
                .order_by(EscalationEvent.created_at, EscalationEvent.event_id)
            )
        )


async def load_complaint(db: Sessions, complaint_id: str) -> Complaint:
    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        return complaint


# ---------------------------------------------------------------------------
# 1. Dispute reopens and escalates (level 0 -> 1)
# ---------------------------------------------------------------------------


async def test_dispute_reopens_escalates_level_0_to_1(
    db: Sessions, sessions: FakeSessions, client: AsyncClient
) -> None:
    citizen = await add_citizen(db)
    sessions.add(CITIZEN_TOKEN, citizen)
    category, department = await add_category(db)
    supervisor = await add_staff_user(db, department_id=department.department_id)
    await add_assignment(db, department.department_id, 1, supervisor.staff_id)

    complaint_id = await add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-400001",
        status="resolved_pending_confirmation",
        category_id=category.category_id,
        department_id=department.department_id,
        filed_at=NOW - timedelta(days=1),
    )

    headers = confirm_headers()
    body = {"fixed": False, "comment": "Still no water"}

    first = await client.post("/v1/complaints/GRV-400001/confirm", json=body, headers=headers)
    assert first.status_code == 200
    assert first.json() == {
        "public_id": "GRV-400001",
        "new_status": "reopened",
        "escalated": True,
    }

    # Same idempotency key replays the stored answer without escalating again.
    replay = await client.post("/v1/complaints/GRV-400001/confirm", json=body, headers=headers)
    assert replay.status_code == 200 and replay.json() == first.json()

    complaint = await load_complaint(db, complaint_id)
    assert complaint.escalation_level == 1
    assert complaint.assigned_staff_id == supervisor.staff_id
    assert complaint.escalation_due_at is not None
    assert complaint.escalation_due_at > NOW
    assert complaint.human_intervention_required is False

    events = await escalation_events(db, complaint_id)
    assert len(events) == 1
    event = events[0]
    assert event.trigger_type == "dispute"
    assert event.level_from == 0
    assert event.level_to == 1
    assert event.owner_staff_id == supervisor.staff_id
    assert event.detail_json is not None
    assert event.detail_json["human_intervention_required"] is False


# ---------------------------------------------------------------------------
# 2. Level deadlines advance 1 -> 2, then human intervention at the top
# ---------------------------------------------------------------------------


async def test_advance_past_level_deadline_to_senior(db: Sessions) -> None:
    category, department = await add_category(db)
    senior = await add_staff_user(db, department_id=department.department_id)
    await add_assignment(db, department.department_id, 2, senior.staff_id)
    complaint_id = await add_complaint(
        db,
        citizen_id=None,
        public_id="GRV-400002",
        status="escalated",
        category_id=category.category_id,
        department_id=department.department_id,
        escalation_level=1,
        escalation_due_at=NOW - timedelta(hours=1),
    )

    moment = datetime.now(UTC)
    async with db() as session:
        report = await check_escalations(session, now=moment)
        await session.commit()

    assert report.advanced >= 1
    complaint = await load_complaint(db, complaint_id)
    assert complaint.escalation_level == 2
    assert complaint.assigned_staff_id == senior.staff_id
    # The ladder uses business time at trigger execution, which is ~= `moment`.
    assert complaint.escalation_due_at is not None
    assert (
        moment + timedelta(hours=12)
        <= complaint.escalation_due_at
        <= moment + timedelta(hours=12, minutes=1)
    )

    events = await escalation_events(db, complaint_id)
    assert [(e.trigger_type, e.level_from, e.level_to) for e in events] == [
        ("level_deadline_missed", 1, 2)
    ]


async def test_past_senior_deadline_human_intervention(db: Sessions) -> None:
    category, department = await add_category(db)
    complaint_id = await add_complaint(
        db,
        citizen_id=None,
        public_id="GRV-400003",
        status="escalated",
        category_id=category.category_id,
        department_id=department.department_id,
        escalation_level=2,
        escalation_due_at=NOW - timedelta(hours=1),
    )

    async with db() as session:
        report = await check_escalations(session, now=NOW)
        await session.commit()

    assert report.human_flagged >= 1
    complaint = await load_complaint(db, complaint_id)
    assert complaint.human_intervention_required is True
    assert complaint.escalation_level == 2

    events = await escalation_events(db, complaint_id)
    assert len(events) == 1
    assert events[0].level_from == 2
    assert events[0].level_to is None
    assert events[0].detail_json is not None
    assert events[0].detail_json["human_intervention_required"] is True

    # Another missed deadline no longer climbs; it just stays flagged.
    async with db() as session:
        report = await check_escalations(session, now=NOW + timedelta(hours=2))
        await session.commit()
    complaint = await load_complaint(db, complaint_id)
    assert complaint.escalation_level == 2
    assert complaint.human_intervention_required is True


# ---------------------------------------------------------------------------
# 3. Missed overall SLA escalates once; the same deadline never triggers twice
# ---------------------------------------------------------------------------


async def test_missed_sla_escalates_once(db: Sessions) -> None:
    category, department = await add_category(db)
    complaint_id = await add_complaint(
        db,
        citizen_id=None,
        public_id="GRV-400006",
        status="assigned",
        category_id=category.category_id,
        department_id=department.department_id,
        sla_due_at=NOW - timedelta(hours=1),
    )

    async with db() as session:
        first = await check_escalations(session, now=NOW)
        await session.commit()
    assert first.triggered == 1

    async with db() as session:
        second = await check_escalations(session, now=NOW)
        await session.commit()
    assert second.triggered == 0

    events = await escalation_events(db, complaint_id)
    assert [(e.trigger_type, e.level_from, e.level_to) for e in events] == [("sla_missed", 0, 1)]
    assert (await load_complaint(db, complaint_id)).escalation_level == 1


# ---------------------------------------------------------------------------
# 4. Closed and rejected cases are never escalated
# ---------------------------------------------------------------------------


async def test_closed_rejected_not_escalated(db: Sessions) -> None:
    category, department = await add_category(db)
    closed_id = await add_complaint(
        db,
        citizen_id=None,
        public_id="GRV-400008",
        status="closed",
        category_id=category.category_id,
        department_id=department.department_id,
    )
    rejected_id = await add_complaint(
        db,
        citizen_id=None,
        public_id="GRV-400009",
        status="rejected",
        category_id=category.category_id,
        department_id=department.department_id,
    )

    async with db() as session:
        for complaint_id in (closed_id, rejected_id):
            complaint = await session.get(Complaint, complaint_id)
            assert complaint is not None
            assert (
                await trigger_escalation(
                    session, complaint, "dispute", now_key=f"dispute:{complaint_id}:1"
                )
                is None
            )
        await session.commit()

    async with db() as session:
        report = await check_escalations(session, now=NOW)
        await session.commit()
    assert report.triggered == 0

    assert await escalation_events(db, closed_id) == []
    assert await escalation_events(db, rejected_id) == []


# ---------------------------------------------------------------------------
# 5. Idempotent trigger keys
# ---------------------------------------------------------------------------


async def test_trigger_idempotent_on_rerun(db: Sessions) -> None:
    category, department = await add_category(db)
    complaint_id = await add_complaint(
        db,
        citizen_id=None,
        public_id="GRV-400011",
        status="assigned",
        category_id=category.category_id,
        department_id=department.department_id,
    )

    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        first = await trigger_escalation(
            session, complaint, "dispute", now_key="dispute:GRV-400011:1"
        )
        assert first is not None
        await session.commit()

    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        assert complaint.escalation_level == 1
        again = await trigger_escalation(
            session, complaint, "dispute", now_key="dispute:GRV-400011:1"
        )
        assert again is None
        await session.commit()

    assert len(await escalation_events(db, complaint_id)) == 1
    assert (await load_complaint(db, complaint_id)).escalation_level == 1


# ---------------------------------------------------------------------------
# 6. Admin assignment endpoints
# ---------------------------------------------------------------------------


async def test_admin_endpoint_list_and_set_assignments(db: Sessions, client: AsyncClient) -> None:
    _category, department = await add_category(db)
    supervisor = await add_staff_user(db, department_id=department.department_id)

    listed = await client.get("/v1/admin/escalation_assignments", headers=admin_headers())
    assert listed.status_code == 200
    assert listed.json() == []

    result = await client.put(
        f"/v1/admin/escalation_assignments/{department.department_id}/1",
        json={"staff_id": supervisor.staff_id},
        headers=admin_headers(),
    )
    assert result.status_code == 200
    assert result.json() == {
        "department_id": department.department_id,
        "level": 1,
        "staff_id": supervisor.staff_id,
    }

    listed = await client.get("/v1/admin/escalation_assignments", headers=admin_headers())
    assert listed.json() == [
        {
            "department_id": department.department_id,
            "level": 1,
            "staff_id": supervisor.staff_id,
        }
    ]


async def test_admin_endpoint_409_missing_department(db: Sessions, client: AsyncClient) -> None:
    result = await client.put(
        f"/v1/admin/escalation_assignments/{new_ulid()}/1",
        json={"staff_id": "some-staff-id"},
        headers=admin_headers(),
    )
    assert result.status_code == 409


async def test_admin_endpoint_409_missing_staff(db: Sessions, client: AsyncClient) -> None:
    _category, department = await add_category(db)
    result = await client.put(
        f"/v1/admin/escalation_assignments/{department.department_id}/1",
        json={"staff_id": "nonexistent-staff-id"},
        headers=admin_headers(),
    )
    assert result.status_code == 409


async def test_admin_endpoint_422_inactive_staff(db: Sessions, client: AsyncClient) -> None:
    _category, department = await add_category(db)
    inactive = await add_staff_user(db, department_id=department.department_id, active=0)
    result = await client.put(
        f"/v1/admin/escalation_assignments/{department.department_id}/1",
        json={"staff_id": inactive.staff_id},
        headers=admin_headers(),
    )
    assert result.status_code == 422
