"""Ext3: Department tasks, dependencies and hand-off loops.

See doc/phases/Ext3_Tasks_And_Loops.md and doc/Constellation_Civic_Extensions_Addendum_v1.md (A6).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api import staff_complaints, staff_work_orders
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    Category,
    Complaint,
    ComplaintEvent,
    Department,
    EscalationAssignment,
    Outbox,
    StaffDepartment,
    StaffUser,
    TaskDependency,
    TaskTemplate,
    TaskTransfer,
    WorkOrder,
)
from app.domain.complaint_views import complaint_detail_for_actor
from app.domain.notifications import TOPIC_TASK_LOOP_OWNER
from app.domain.work_orders import (
    TaskValidationError,
    create_manual_task,
    create_tasks_for_complaint,
    list_tasks_for_complaint,
    update_task_progress,
    validate_dependencies,
)

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]

ACTOR = Principal(
    session_id="test-session",
    subject_type="staff",
    subject_id="TEST-ADMIN",
    role="admin",
    department_ids=(),
    remember=False,
    device_hash=None,
    step_up_at=datetime.now(UTC),
    transport="bearer",
)


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(
        self,
        token: str,
        subject_id: str,
        role: str = "officer",
        department_ids: tuple[str, ...] = (),
    ) -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type="staff" if role != "citizen" else "citizen",
            subject_id=subject_id,
            role=role,
            department_ids=department_ids,
            remember=False,
            device_hash=None,
            step_up_at=datetime.now(UTC) if role == "admin" else None,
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
async def db(migrated_url: str) -> AsyncIterator[Sessions]:
    """Roll each test back at the end so committed fixture data does not leak."""
    engine = create_async_engine(migrated_url)
    async with engine.connect() as connection:
        transaction = await connection.begin()
        factory = async_sessionmaker(
            bind=connection,
            class_=AsyncSession,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        )
        yield factory
        await transaction.rollback()
    await engine.dispose()


@pytest_asyncio.fixture
async def client(
    db: Sessions,
    auth_settings: Settings,
    sessions: FakeSessions,
) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(staff_complaints.router)
    app.include_router(staff_work_orders.router)
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=FakeLimiter(),  # type: ignore[arg-type]
        settings=auth_settings,
    )

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with db() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def transition_headers(*, token: str) -> dict[str, str]:
    return {**bearer(token), "Idempotency-Key": new_ulid()}


async def add_department(db: Sessions, *, department_id: str | None = None) -> str:
    department_id = department_id or new_ulid()
    async with db() as session:
        if await session.get(Department, department_id) is None:
            session.add(Department(department_id=department_id, name="Test Department"))
            await session.commit()
    return department_id


async def add_category(db: Sessions, department_id: str, *, category_id: str | None = None) -> str:
    category_id = category_id or new_ulid()
    async with db() as session:
        if await session.get(Category, category_id) is None:
            session.add(
                Category(
                    category_id=category_id,
                    category="Test",
                    responsible_department_id=department_id,
                    sla_days=5,
                )
            )
            await session.commit()
    return category_id


async def add_officer(
    db: Sessions,
    *,
    department_id: str,
    name: str = "Test Officer",
    role: str = "officer",
    active: int = 1,
    email: str | None = None,
) -> str:
    staff_id = new_ulid()
    async with db() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=email or staff_id,
                email_enc=b"x",
                email_key_id="v1",
                name=name,
                role=role,
                active=active,
            )
        )
        await session.flush()
        session.add(StaffDepartment(staff_id=staff_id, department_id=department_id))
        await session.commit()
    return staff_id


async def add_assignment(db: Sessions, department_id: str, level: int, staff_id: str) -> None:
    async with db() as session:
        session.add(
            EscalationAssignment(department_id=department_id, level=level, staff_id=staff_id)
        )
        await session.commit()


async def add_complaint(
    db: Sessions,
    *,
    department_id: str | None,
    category_id: str | None = None,
    status: str = "in_progress",
    assigned_staff_id: str | None = None,
) -> str:
    complaint_id = new_ulid()
    async with db() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=f"GRV-{complaint_id[-8:]}",
                language="en",
                input_mode="text",
                text_original_enc=b"x",
                text_key_id="v1",
                text_masked="masked text",
                status=status,
                department_id=department_id,
                category_id=category_id,
                assigned_staff_id=assigned_staff_id,
                filed_at=datetime.now(UTC) - timedelta(hours=2),
            )
        )
        await session.commit()
    return complaint_id


async def get_complaint(db: Sessions, complaint_id: str) -> Complaint:
    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        return complaint


async def add_manual_task(
    db: Sessions,
    *,
    complaint_id: str,
    department_id: str,
    owner_staff_id: str | None = None,
    title: str = "Manual task",
    is_required: bool = True,
    depends_on_task_ids: list[str] | None = None,
    task_id: str | None = None,
) -> WorkOrder:
    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        wo = await create_manual_task(
            session,
            complaint=complaint,
            title=title,
            department_id=department_id,
            owner_staff_id=owner_staff_id,
            depends_on_task_ids=depends_on_task_ids,
            is_required=is_required,
            task_id=task_id,
            actor_type="admin",
            actor_id="TEST-ADMIN",
        )
        await session.commit()
        return wo


# ---------------------------------------------------------------------------
# Template tasks, dependencies, idempotency
# ---------------------------------------------------------------------------


async def test_c003_templates_create_three_tasks_and_completion_unblocks_road(
    db: Sessions,
) -> None:
    for department_id in ("D001", "D005", "D022"):
        await add_department(db, department_id=department_id)
        await add_officer(db, department_id=department_id)
    # Task templates are seeded by migration 0019.
    async with db() as session:
        templates = list(
            await session.scalars(select(TaskTemplate).where(TaskTemplate.category_id == "C003"))
        )
        keys = {tpl.task_key for tpl in templates}
        assert {"repair_pipe", "inspect_light", "repair_road"} <= keys
    category_id = await add_category(db, "D022", category_id="C003")
    complaint_id = await add_complaint(
        db, department_id="D022", category_id=category_id, status="in_progress"
    )

    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        created = await create_tasks_for_complaint(
            session, complaint, actor_type="officer", actor_id="officer-1"
        )
        assert {task.task_key for task in created} == {
            "repair_pipe",
            "inspect_light",
            "repair_road",
        }
        by_key = {task.task_key: task for task in created}
        assert by_key["repair_pipe"].status == "ready"
        assert by_key["inspect_light"].status == "ready"
        assert by_key["repair_road"].status == "blocked"
        assert await session.scalar(
            select(TaskDependency.task_id).where(
                TaskDependency.task_id == by_key["repair_road"].id,
                TaskDependency.depends_on_task_id == by_key["repair_pipe"].id,
            )
        )
        # Idempotent per complaint + task_key.
        again = await create_tasks_for_complaint(
            session, complaint, actor_type="officer", actor_id="officer-1"
        )
        assert again == []
        count = await session.scalar(
            select(func.count())
            .select_from(WorkOrder)
            .where(WorkOrder.complaint_id == complaint_id)
        )
        assert count == 3
        pipe_id = by_key["repair_pipe"].id
        road_id = by_key["repair_road"].id
        await session.commit()

    async with db() as session:
        await update_task_progress(
            session,
            task_id=pipe_id,
            status="done",
            actor_type="officer",
            actor_id="officer-1",
        )
        await session.commit()

    async with db() as session:
        views = await list_tasks_for_complaint(session, complaint_id=complaint_id)
    view_by_key = {view["task_key"]: view for view in views}
    assert view_by_key["repair_pipe"]["status"] == "done"
    assert view_by_key["repair_pipe"]["last_progress_at"] is not None
    assert view_by_key["repair_road"]["status"] == "ready"
    assert view_by_key["repair_road"]["depends_on"] == [pipe_id]
    assert view_by_key["repair_road"]["id"] == road_id
    assert view_by_key["repair_road"]["blockers"] == []


async def test_dependency_validation_rejects_self_and_cycles(db: Sessions) -> None:
    department_id = await add_department(db)
    complaint_id = await add_complaint(db, department_id=department_id)
    task_a = await add_manual_task(
        db, complaint_id=complaint_id, department_id=department_id, title="A"
    )
    task_b = await add_manual_task(
        db,
        complaint_id=complaint_id,
        department_id=department_id,
        title="B",
        depends_on_task_ids=[task_a.id],
    )
    task_c = await add_manual_task(
        db,
        complaint_id=complaint_id,
        department_id=department_id,
        title="C",
        depends_on_task_ids=[task_b.id],
    )
    async with db() as session:
        with pytest.raises(TaskValidationError):
            await validate_dependencies(
                session,
                complaint_id=complaint_id,
                task_id=task_c.id,
                depends_on_task_ids=[task_c.id],
            )
        with pytest.raises(TaskValidationError):
            await validate_dependencies(
                session,
                complaint_id=complaint_id,
                task_id=task_a.id,
                depends_on_task_ids=[task_c.id],
            )
        # Another complaint's task cannot be used as a dependency.
        other_complaint = await add_complaint(db, department_id=department_id)
        other_task = await add_manual_task(
            db, complaint_id=other_complaint, department_id=department_id, title="Other"
        )
        with pytest.raises(TaskValidationError):
            await validate_dependencies(
                session,
                complaint_id=complaint_id,
                task_id=task_a.id,
                depends_on_task_ids=[other_task.id],
            )


async def test_task_state_rules_and_last_progress(
    db: Sessions, client: AsyncClient, sessions: FakeSessions
) -> None:
    department_id = await add_department(db)
    officer_id = await add_officer(db, department_id=department_id)
    complaint_id = await add_complaint(db, department_id=department_id)
    blocked_dep = await add_manual_task(
        db, complaint_id=complaint_id, department_id=department_id, title="Prereq"
    )
    task = await add_manual_task(
        db,
        complaint_id=complaint_id,
        department_id=department_id,
        title="Blocked",
        depends_on_task_ids=[blocked_dep.id],
    )
    assert task.status == "blocked"
    async with db() as session:
        with pytest.raises(Exception) as state_error:
            await update_task_progress(
                session, task_id=task.id, status="in_progress", actor_type="officer"
            )
        assert state_error.value.__class__.__name__ == "TaskStateError"

    # Complete prerequisite through the API; blocked task becomes ready.
    sessions.add("officer", officer_id, "officer", (department_id,))
    response = await client.post(
        f"/v1/staff/tasks/{blocked_dep.id}/progress",
        json={"status": "done"},
        headers=bearer("officer"),
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "done"

    response = await client.post(
        f"/v1/staff/tasks/{task.id}/progress",
        json={"status": "in_progress"},
        headers=bearer("officer"),
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "in_progress"

    # A note alone updates last_progress_at and is masked + hashed in audit.
    raw_note = "Called +91 98765 43210 near Main Street"
    response = await client.post(
        f"/v1/staff/tasks/{task.id}/progress",
        json={"note": raw_note},
        headers=bearer("officer"),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["last_progress_at"] is not None
    assert body["status"] == "in_progress"

    async with db() as session:
        events = list(
            await session.scalars(
                select(ComplaintEvent).where(
                    ComplaintEvent.complaint_id == complaint_id,
                    ComplaintEvent.action == "task_progress",
                )
            )
        )
        assert events
        detail = events[-1].detail_json
        assert detail is not None
        assert detail["note_hmac"]
        assert "98765" not in str(detail.get("note_masked", ""))
        assert raw_note not in str(detail)
        assert events[-1].reason is None

    # Done is terminal.
    response = await client.post(
        f"/v1/staff/tasks/{task.id}/progress",
        json={"status": "done"},
        headers=bearer("officer"),
    )
    assert response.status_code == 200, response.text
    terminal = await client.post(
        f"/v1/staff/tasks/{task.id}/progress",
        json={"status": "done"},
        headers=bearer("officer"),
    )
    assert terminal.status_code == 409


# ---------------------------------------------------------------------------
# Resolution guard
# ---------------------------------------------------------------------------


async def test_resolution_guard_api_and_optional_cancelled_tasks(
    db: Sessions, client: AsyncClient, sessions: FakeSessions
) -> None:
    admin_id = await add_officer(db, department_id=await add_department(db), role="admin")
    department_id = await add_department(db)
    category_id = await add_category(db, department_id)
    sessions.add("admin", admin_id, "admin")
    sessions.add("service", "SERVICE", "service")

    complaint_id = await add_complaint(db, department_id=department_id, category_id=category_id)
    task = await add_manual_task(
        db, complaint_id=complaint_id, department_id=department_id, title="Required"
    )

    # Service accounts are not allowed on task endpoints.
    forbidden = await client.get(
        f"/v1/staff/complaints/{complaint_id}/tasks", headers=bearer("service")
    )
    assert forbidden.status_code == 403

    refused = await client.post(
        f"/v1/staff/complaints/{complaint_id}/transition",
        json={"to_status": "resolved_pending_confirmation"},
        headers=transition_headers(token="admin"),
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"].startswith("open_required_tasks")
    assert refused.json()["open_task_ids"] == [task.id]
    assert (await get_complaint(db, complaint_id)).status == "in_progress"

    # Completing the required task lets resolution proceed.
    done = await client.post(
        f"/v1/staff/tasks/{task.id}/progress",
        json={"status": "in_progress"},
        headers=bearer("admin"),
    )
    assert done.status_code == 200
    done = await client.post(
        f"/v1/staff/tasks/{task.id}/progress",
        json={"status": "done"},
        headers=bearer("admin"),
    )
    assert done.status_code == 200
    allowed = await client.post(
        f"/v1/staff/complaints/{complaint_id}/transition",
        json={"to_status": "resolved_pending_confirmation"},
        headers=transition_headers(token="admin"),
    )
    assert allowed.status_code == 200, allowed.text

    # Optional tasks and cancelled required tasks do not block resolution.
    second = await add_complaint(db, department_id=department_id, category_id=category_id)
    await add_manual_task(
        db,
        complaint_id=second,
        department_id=department_id,
        title="Optional",
        is_required=False,
    )
    cancelled = await add_manual_task(
        db, complaint_id=second, department_id=department_id, title="Cancelled"
    )
    async with db() as session:
        await update_task_progress(
            session, task_id=cancelled.id, status="cancelled", actor_type="admin"
        )
        await session.commit()
    allowed = await client.post(
        f"/v1/staff/complaints/{second}/transition",
        json={"to_status": "resolved_pending_confirmation"},
        headers=transition_headers(token="admin"),
    )
    assert allowed.status_code == 200, allowed.text


async def test_db_trigger_refuses_direct_resolution_update(db: Sessions) -> None:
    department_id = await add_department(db)
    complaint_id = await add_complaint(db, department_id=department_id)
    await add_manual_task(
        db, complaint_id=complaint_id, department_id=department_id, title="Required"
    )
    async with db() as session:
        with pytest.raises(IntegrityError) as caught:
            await session.execute(
                update(Complaint)
                .where(Complaint.complaint_id == complaint_id)
                .values(status="resolved_pending_confirmation")
            )
            await session.flush()
        assert "open_required_tasks" in str(caught.value.orig)

    # Cancel the task and the direct update succeeds.
    async with db() as session:
        task = await session.scalar(select(WorkOrder).where(WorkOrder.complaint_id == complaint_id))
        assert task is not None
        task.status = "cancelled"
        await session.commit()
    async with db() as session:
        await session.execute(
            update(Complaint)
            .where(Complaint.complaint_id == complaint_id)
            .values(status="resolved_pending_confirmation")
        )
        await session.commit()
    assert (await get_complaint(db, complaint_id)).status == "resolved_pending_confirmation"


# ---------------------------------------------------------------------------
# Transfers, loops and scope
# ---------------------------------------------------------------------------


async def test_transfer_loop_blocked_assigns_senior_and_persists_history(
    db: Sessions, client: AsyncClient, sessions: FakeSessions
) -> None:
    dept_a = await add_department(db)
    dept_b = await add_department(db)
    owner_a = await add_officer(db, department_id=dept_a)
    owner_b = await add_officer(db, department_id=dept_b)
    senior_b = await add_officer(db, department_id=dept_b)
    await add_assignment(db, dept_b, 2, senior_b)
    complaint_id = await add_complaint(db, department_id=dept_a)
    task = await add_manual_task(
        db,
        complaint_id=complaint_id,
        department_id=dept_a,
        owner_staff_id=owner_a,
        title="Repair",
    )
    sessions.add("officer_a", owner_a, "officer", (dept_a,))
    sessions.add("admin", "ADMIN-LOOP", "admin")

    moved = await client.post(
        f"/v1/staff/tasks/{task.id}/transfer",
        json={"to_department_id": dept_b, "to_staff_id": owner_b, "reason": "needs crew"},
        headers=bearer("officer_a"),
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["outcome"] == "moved"
    assert moved.json()["department_id"] == dept_b
    assert moved.json()["owner_staff_id"] == owner_b

    # B -> A without progress is blocked: stays in B, owner becomes B's senior.
    blocked = await client.post(
        f"/v1/staff/tasks/{task.id}/transfer",
        json={"to_department_id": dept_a, "reason": "send back"},
        headers=bearer("admin"),
    )
    assert blocked.status_code == 409, blocked.text
    body = blocked.json()
    assert body["detail"].startswith("task_loop_blocked")
    assert body["owner_staff_id"] == senior_b
    assert body["senior_owner_staff_id"] == senior_b

    async with db() as session:
        stored = await session.get(WorkOrder, task.id)
        assert stored is not None
        assert stored.department_id == dept_b
        assert stored.assignee_staff_id == senior_b
        assert stored.loop_blocked is True
        history = list(
            await session.scalars(
                select(TaskTransfer)
                .where(TaskTransfer.task_id == task.id)
                .order_by(TaskTransfer.created_at, TaskTransfer.transfer_id)
            )
        )
        assert [row.outcome for row in history] == ["moved", "blocked"]
        assert history[0].from_department_id == dept_a
        assert history[0].to_department_id == dept_b
        assert history[1].from_department_id == dept_b
        assert history[1].to_department_id == dept_a
        assert history[1].from_staff_id == owner_b
        assert history[1].to_staff_id == senior_b
        assert history[1].reason_hash is not None
        outbox = list(
            await session.scalars(select(Outbox).where(Outbox.topic == TOPIC_TASK_LOOP_OWNER))
        )
        matching = [
            row
            for row in outbox
            if isinstance(row.payload, dict) and row.payload.get("task_id") == task.id
        ]
        assert matching and matching[-1].payload["owner_staff_id"] == senior_b
        events = list(
            await session.scalars(
                select(ComplaintEvent).where(
                    ComplaintEvent.complaint_id == complaint_id,
                    ComplaintEvent.action == "task_transferred",
                )
            )
        )
        assert any(
            event.detail_json is not None
            and event.detail_json.get("outcome") == "blocked"
            and event.detail_json.get("senior_owner_staff_id") == senior_b
            for event in events
        )


async def test_progress_between_transfers_allows_return(
    db: Sessions, client: AsyncClient, sessions: FakeSessions
) -> None:
    dept_a = await add_department(db)
    dept_b = await add_department(db)
    owner_a = await add_officer(db, department_id=dept_a)
    owner_b = await add_officer(db, department_id=dept_b)
    complaint_id = await add_complaint(db, department_id=dept_a)
    task = await add_manual_task(
        db,
        complaint_id=complaint_id,
        department_id=dept_a,
        owner_staff_id=owner_a,
        title="Repair",
    )
    sessions.add("officer_a", owner_a, "officer", (dept_a,))
    sessions.add("officer_b", owner_b, "officer", (dept_b,))

    moved = await client.post(
        f"/v1/staff/tasks/{task.id}/transfer",
        json={"to_department_id": dept_b, "to_staff_id": owner_b},
        headers=bearer("officer_a"),
    )
    assert moved.status_code == 200, moved.text
    await asyncio.sleep(0.01)
    progress = await client.post(
        f"/v1/staff/tasks/{task.id}/progress",
        json={"status": "in_progress", "note": "started work"},
        headers=bearer("officer_b"),
    )
    assert progress.status_code == 200, progress.text
    assert progress.json()["last_progress_at"] is not None

    returned = await client.post(
        f"/v1/staff/tasks/{task.id}/transfer",
        json={"to_department_id": dept_a, "to_staff_id": owner_a},
        headers=bearer("officer_b"),
    )
    assert returned.status_code == 200, returned.text
    assert returned.json()["outcome"] == "moved"
    assert returned.json()["department_id"] == dept_a
    assert returned.json()["owner_staff_id"] == owner_a
    assert returned.json()["transfer"]["progress_since_last"] is True


async def test_task_scope_and_masked_read_for_assigned_officer(
    db: Sessions, client: AsyncClient, sessions: FakeSessions
) -> None:
    dept_a = await add_department(db)
    dept_b = await add_department(db)
    dept_c = await add_department(db)
    owner_a = await add_officer(db, department_id=dept_a)
    assigned_other = await add_officer(db, department_id=dept_b)
    unrelated = await add_officer(db, department_id=dept_c)
    category_id = await add_category(db, dept_a)
    complaint_id = await add_complaint(db, department_id=dept_a, category_id=category_id)
    task = await add_manual_task(
        db,
        complaint_id=complaint_id,
        department_id=dept_a,
        owner_staff_id=assigned_other,
        title="Cross-department task",
    )
    sessions.add("owner_a", owner_a, "officer", (dept_a,))
    sessions.add("assigned", assigned_other, "officer", (dept_b,))
    sessions.add("unrelated", unrelated, "officer", (dept_c,))

    # Task-assigned officer reads the task list and gets a masked complaint detail.
    listed = await client.get(
        f"/v1/staff/complaints/{complaint_id}/tasks", headers=bearer("assigned")
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()[0]["task_id"] == task.id

    async with db() as session:
        principal = sessions.principals["assigned"]
        detail = await complaint_detail_for_actor(
            session, public_id=f"GRV-{complaint_id[-8:]}", principal=principal, language="en"
        )
        assert detail is not None
        assert detail.public_id == f"GRV-{complaint_id[-8:]}"
        other_detail = await complaint_detail_for_actor(
            session,
            public_id=f"GRV-{complaint_id[-8:]}",
            principal=sessions.principals["unrelated"],
            language="en",
        )
        assert other_detail is None

    # Unrelated department gets 404 on list, progress and transfer.
    not_found = await client.get(
        f"/v1/staff/complaints/{complaint_id}/tasks", headers=bearer("unrelated")
    )
    assert not_found.status_code == 404
    denied_progress = await client.post(
        f"/v1/staff/tasks/{task.id}/progress",
        json={"status": "in_progress"},
        headers=bearer("unrelated"),
    )
    assert denied_progress.status_code == 404
    denied_transfer = await client.post(
        f"/v1/staff/tasks/{task.id}/transfer",
        json={"to_department_id": dept_c},
        headers=bearer("unrelated"),
    )
    assert denied_transfer.status_code == 404

    # Same-department officer and the task owner may progress the task.
    response = await client.post(
        f"/v1/staff/tasks/{task.id}/progress",
        json={"status": "in_progress"},
        headers=bearer("owner_a"),
    )
    assert response.status_code == 200, response.text
    response = await client.post(
        f"/v1/staff/tasks/{task.id}/progress",
        json={"status": "done"},
        headers=bearer("assigned"),
    )
    assert response.status_code == 200, response.text


async def test_manual_task_create_api_validates_dependencies(
    db: Sessions, client: AsyncClient, sessions: FakeSessions
) -> None:
    dept_a = await add_department(db)
    dept_b = await add_department(db)
    officer_a = await add_officer(db, department_id=dept_a)
    complaint_id = await add_complaint(db, department_id=dept_a)
    sessions.add("officer_a", officer_a, "officer", (dept_a,))

    created = await client.post(
        f"/v1/staff/complaints/{complaint_id}/tasks",
        json={"title": "First task", "department_id": dept_a},
        headers=bearer("officer_a"),
    )
    assert created.status_code == 200, created.text
    first_id = created.json()["task_id"]
    assert created.json()["status"] == "ready"

    dependent = await client.post(
        f"/v1/staff/complaints/{complaint_id}/tasks",
        json={
            "title": "Second task",
            "department_id": dept_a,
            "depends_on_task_ids": [first_id],
        },
        headers=bearer("officer_a"),
    )
    assert dependent.status_code == 200, dependent.text
    assert dependent.json()["status"] == "blocked"
    assert dependent.json()["blockers"] == [first_id]

    # Officer cannot create a task in a department they do not belong to.
    forbidden = await client.post(
        f"/v1/staff/complaints/{complaint_id}/tasks",
        json={"title": "Other dept", "department_id": dept_b},
        headers=bearer("officer_a"),
    )
    assert forbidden.status_code == 403

    # Self/unknown dependency is a validation error.
    bad = await client.post(
        f"/v1/staff/complaints/{complaint_id}/tasks",
        json={
            "title": "Bad",
            "department_id": dept_a,
            "depends_on_task_ids": ["does-not-exist"],
        },
        headers=bearer("officer_a"),
    )
    assert bad.status_code == 422
