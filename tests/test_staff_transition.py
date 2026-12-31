"""Staff complaint transition API against real Postgres (needs Docker)."""

import secrets
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import staff_complaints
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.auth.crypto import keyed_hash, new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    Category,
    Complaint,
    ComplaintEvent,
    Department,
    Promise,
    StaffDepartment,
    StaffUser,
    WorkOrder,
)
from app.domain.audit import chain_is_intact

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
URL = "/v1/staff/complaints/{id}/transition"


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


@pytest.fixture
def sessions() -> FakeSessions:
    return FakeSessions()


@pytest_asyncio.fixture
async def client(
    db: Sessions,
    auth_settings: Settings,
    sessions: FakeSessions,
) -> AsyncIterator[AsyncClient]:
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
        yield http


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def headers_for(token: str, key: str | None = None) -> dict[str, str]:
    return {**bearer(token), "Idempotency-Key": key or new_ulid()}


async def add_department(db: Sessions) -> str:
    department_id = new_ulid()
    async with db() as session:
        session.add(Department(department_id=department_id, name="Test Department"))
        await session.commit()
    return department_id


async def add_category(
    db: Sessions,
    department_id: str,
    *,
    sensitive: int = 0,
    default_assignee: str | None = None,
    sla_days: int = 5,
) -> str:
    category_id = new_ulid()
    async with db() as session:
        session.add(
            Category(
                category_id=category_id,
                category="Test",
                responsible_department_id=department_id,
                default_assignee=default_assignee,
                sla_days=sla_days,
                sensitive=sensitive,
            )
        )
        await session.commit()
    return category_id


async def add_officer(
    db: Sessions, department_id: str, *, name: str | None = None, active: int = 1
) -> str:
    staff_id = new_ulid()
    async with db() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=staff_id,
                email_enc=b"x",
                email_key_id="v1",
                role="officer",
                name=name,
                active=active,
            )
        )
        await session.flush()
        session.add(StaffDepartment(staff_id=staff_id, department_id=department_id))
        await session.commit()
    return staff_id


async def add_complaint(
    db: Sessions,
    *,
    status: str,
    department_id: str | None = None,
    category_id: str | None = None,
    assigned_staff_id: str | None = None,
    sensitive: int = 0,
) -> tuple[str, str]:
    complaint_id = new_ulid()
    public_id = f"GRV-{secrets.randbelow(9_000_000) + 1_000_000}"
    async with db() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id,
                language="en",
                input_mode="text",
                text_original_enc=b"x",
                text_key_id="v1",
                text_masked="masked",
                status=status,
                department_id=department_id,
                category_id=category_id,
                assigned_staff_id=assigned_staff_id,
                sensitive=sensitive,
                filed_at=datetime.now(UTC) - timedelta(hours=1),
            )
        )
        await session.commit()
    return complaint_id, public_id


async def add_promise(
    db: Sessions, complaint_id: str, kind: str, *, seq: int, due_at: datetime, prev_hash: str
) -> str:
    promise_id = new_ulid()
    async with db() as session:
        session.add(
            Promise(
                promise_id=promise_id,
                complaint_id=complaint_id,
                seq=seq,
                kind=kind,
                text=f"{kind} promise",
                due_at=due_at,
                status="pending",
                created_at=datetime.now(UTC),
                prev_hash=prev_hash,
                hash=new_ulid(),
            )
        )
        await session.commit()
    return promise_id


async def transition(
    client: AsyncClient,
    complaint: str,
    token: str,
    body: Mapping[str, object],
    key: str | None = None,
) -> Response:
    return await client.post(URL.format(id=complaint), json=body, headers=headers_for(token, key))


async def events_for(db: Sessions, complaint_id: str) -> list[ComplaintEvent]:
    async with db() as session:
        return list(
            await session.scalars(
                select(ComplaintEvent)
                .where(ComplaintEvent.complaint_id == complaint_id)
                .order_by(ComplaintEvent.event_id)
            )
        )


async def test_officer_moves_through_guard_table_and_settles_promises(
    client: AsyncClient,
    db: Sessions,
    sessions: FakeSessions,
    auth_settings: Settings,
) -> None:
    department = await add_department(db)
    category = await add_category(db, department)
    officer = await add_officer(db, department)
    sessions.add("officer", officer, "officer", (department,))
    complaint_id, public_id = await add_complaint(
        db,
        status="assigned",
        department_id=department,
        category_id=category,
        assigned_staff_id=officer,
    )
    now = datetime.now(UTC)
    first_update = await add_promise(
        db, complaint_id, "first_update", seq=1, due_at=now + timedelta(days=1), prev_hash="a" * 64
    )
    resolution = await add_promise(
        db, complaint_id, "resolution", seq=2, due_at=now + timedelta(days=3), prev_hash="b" * 64
    )

    started = await transition(client, public_id, "officer", {"to_status": "in_progress"})
    assert started.status_code == 200
    assert started.json()["status"] == "in_progress"

    resolved = await transition(
        client,
        public_id,
        "officer",
        {"to_status": "resolved_pending_confirmation", "reason": "Pipeline repaired"},
    )
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "resolved_pending_confirmation"

    no_reason = await transition(client, public_id, "officer", {"to_status": "closed"})
    assert no_reason.status_code == 422

    reason = "Pipeline repaired, checked by officer"
    closed = await transition(
        client, public_id, "officer", {"to_status": "closed", "reason": reason}
    )
    assert closed.status_code == 200
    assert closed.json()["status"] == "closed"

    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        assert complaint.status == "closed"
        assert complaint.resolved_at is not None and complaint.closed_at is not None
        first = await session.get(Promise, first_update)
        final = await session.get(Promise, resolution)
        assert first is not None and first.status == "kept"
        assert final is not None and final.status == "kept"

    events = await events_for(db, complaint_id)
    assert chain_is_intact(events)
    status_events = [e for e in events if e.action == "status_changed"]
    assert [e.to_status for e in status_events] == [
        "in_progress",
        "resolved_pending_confirmation",
        "closed",
    ]
    assert all(e.actor_type == "officer" for e in status_events)
    last = status_events[-1]
    assert last.reason is None
    assert last.detail_json is not None
    assert last.detail_json["reason_hmac"] == keyed_hash(
        auth_settings.phone_pepper, "transition_reason", reason
    )
    assert all(reason not in str(e.detail_json) for e in events)


async def test_guard_table_scope_and_roles(
    client: AsyncClient,
    db: Sessions,
    sessions: FakeSessions,
) -> None:
    dept_a = await add_department(db)
    dept_b = await add_department(db)
    officer_a = await add_officer(db, dept_a)
    officer_b = await add_officer(db, dept_b)
    admin = new_ulid()
    sessions.add("a", officer_a, "officer", (dept_a,))
    sessions.add("b", officer_b, "officer", (dept_b,))
    sessions.add("admin", admin, "admin")
    sessions.add("citizen", "C1", "citizen")
    flagged_id, flagged_public = await add_complaint(
        db, status="flagged_for_review", department_id=dept_a
    )
    other_id, other_public = await add_complaint(
        db, status="flagged_for_review", department_id=dept_b
    )
    submitted_id, submitted_public = await add_complaint(
        db, status="submitted", department_id=dept_a
    )

    # Another department's officer gets 404, never 403.
    hidden = await transition(
        client, flagged_public, "b", {"to_status": "rejected", "reason": "Not in my department"}
    )
    assert hidden.status_code == 404

    # Guard table requires a reason for rejection.
    missing = await transition(client, flagged_public, "a", {"to_status": "rejected"})
    assert missing.status_code == 422
    reason = "Duplicate of another complaint"
    rejected = await transition(
        client, flagged_public, "a", {"to_status": "rejected", "reason": reason}
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"

    # Illegal move in the guard table.
    illegal = await transition(client, submitted_public, "a", {"to_status": "closed"})
    assert illegal.status_code == 409

    # Admins act as officers across departments.
    by_admin = await transition(
        client, other_public, "admin", {"to_status": "rejected", "reason": "Invalid complaint"}
    )
    assert by_admin.status_code == 200
    assert by_admin.json()["status"] == "rejected"

    # Citizens cannot use staff transition.
    citizen = await transition(client, submitted_public, "citizen", {"to_status": "rejected"})
    assert citizen.status_code == 403

    events = await events_for(db, flagged_id)
    status_event = next(e for e in events if e.action == "status_changed")
    assert status_event.actor_type == "officer"
    assert status_event.to_status == "rejected"
    assert status_event.reason is None
    assert status_event.detail_json is not None
    assert reason not in str(status_event.detail_json)
    assert (await events_for(db, submitted_id)) == []
    admin_event = next(e for e in await events_for(db, other_id) if e.action == "status_changed")
    assert admin_event.actor_type == "admin"


async def test_assign_transition_picks_officer(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    department = await add_department(db)
    category = await add_category(db, department, default_assignee="Duty Officer")
    officer = await add_officer(db, department, name="Duty Officer")
    sessions.add("officer", new_ulid(), "officer", (department,))
    complaint_id, public_id = await add_complaint(
        db, status="flagged_for_review", department_id=department, category_id=category
    )
    _, uncategorised = await add_complaint(
        db, status="flagged_for_review", department_id=department
    )

    response = await transition(client, public_id, "officer", {"to_status": "assigned"})
    assert response.status_code == 200
    assert response.json()["status"] == "assigned"

    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        assert complaint.status == "assigned" and complaint.assigned_staff_id == officer
        work_orders = await session.scalar(
            select(func.count())
            .select_from(WorkOrder)
            .where(WorkOrder.complaint_id == complaint_id)
        )
        assert work_orders == 1
        promises = list(
            await session.scalars(select(Promise).where(Promise.complaint_id == complaint_id))
        )
        assert {p.kind for p in promises} == {"assignment", "first_update", "resolution"}
        assignment = next(p for p in promises if p.kind == "assignment")
        assert assignment.status == "kept"

    no_category = await transition(client, uncategorised, "officer", {"to_status": "assigned"})
    assert no_category.status_code == 422


async def test_sensitive_complaint_can_only_be_closed_by_a_person(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    department = await add_department(db)
    category = await add_category(db, department, sensitive=1)
    admin = new_ulid()
    officer = await add_officer(db, department)
    sessions.add("admin", admin, "admin")
    sessions.add("officer", officer, "officer", (department,))
    _, public_id = await add_complaint(
        db,
        status="resolved_pending_confirmation",
        department_id=department,
        category_id=category,
        sensitive=1,
    )

    no_reason = await transition(client, public_id, "admin", {"to_status": "closed"})
    assert no_reason.status_code == 422

    closed = await transition(
        client,
        public_id,
        "admin",
        {"to_status": "closed", "reason": "Verified on site by officer"},
    )
    assert closed.status_code == 200
    assert closed.json()["status"] == "closed"


async def test_idempotency_replay_and_validation(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    department = await add_department(db)
    officer = await add_officer(db, department)
    sessions.add("officer", officer, "officer", (department,))
    complaint_id, public_id = await add_complaint(
        db, status="assigned", department_id=department, assigned_staff_id=officer
    )

    key = new_ulid()
    body = {"to_status": "in_progress"}
    first = await transition(client, public_id, "officer", body, key)
    assert first.status_code == 200
    replay = await transition(client, public_id, "officer", body, key)
    assert replay.status_code == 200 and replay.json() == first.json()

    reused = await transition(client, public_id, "officer", {"to_status": "awaiting_info"}, key)
    assert reused.status_code == 409

    missing_key = await client.post(
        URL.format(id=public_id), json={"to_status": "awaiting_info"}, headers=bearer("officer")
    )
    assert missing_key.status_code == 422
    short_reason = await transition(
        client, public_id, "officer", {"to_status": "rejected", "reason": "no"}
    )
    assert short_reason.status_code == 422
    extra = await transition(
        client, public_id, "officer", {"to_status": "in_progress", "force": True}
    )
    assert extra.status_code == 422
    unknown = await transition(client, public_id, "officer", {"to_status": "teleported"})
    assert unknown.status_code == 422

    # An illegal move on the same complaint with a fresh key is refused.
    conflict = await transition(client, public_id, "officer", {"to_status": "closed"})
    assert conflict.status_code == 409

    events = [e for e in await events_for(db, complaint_id) if e.to_status == "in_progress"]
    assert len(events) == 1
