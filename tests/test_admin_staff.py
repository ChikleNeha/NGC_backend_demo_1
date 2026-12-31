"""Phase 7 Slice E: admin staff lifecycle, dual control and safe notifications."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import admin_staff
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import FieldCipher, email_hash, new_ulid
from app.auth.otp import email_context
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    AuthSession,
    ComplaintEvent,
    Department,
    Notification,
    Outbox,
    StaffDepartment,
    StaffRoleRequest,
    StaffUser,
)
from app.db.session import create_db_engine, create_session_factory
from app.domain.notifications import (
    TOPIC_STAFF_ACTIVATION_CHANGED,
    TOPIC_STAFF_ROLE_CHANGED,
    handle_outbox_topic,
)

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
CLEAN = text(
    "TRUNCATE staff_role_requests, sessions, staff_departments, staff_users,"
    " departments, notifications, outbox, complaint_events, complaints CASCADE"
)


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}
        self.invalidated: list[str] = []

    def add(
        self,
        token: str,
        subject_id: str,
        role: str,
        *,
        stepped_up: bool = True,
    ) -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type="staff",
            subject_id=subject_id,
            role=role,
            department_ids=(),
            remember=False,
            device_hash=None,
            step_up_at=datetime.now(UTC) if stepped_up else None,
            transport="bearer",
        )

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token not in self.principals:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principals[token]

    async def invalidate_tokens(self, hashes: list[str]) -> None:
        self.invalidated.extend(hashes)


class FakeLimiter:
    async def hit(self, rules: object) -> SimpleNamespace:
        return SimpleNamespace(raise_if_blocked=lambda: None, headers=lambda: {})


class RecordingSender:
    def __init__(self) -> None:
        self.sent: list[Notification] = []

    async def send(self, notification: Notification) -> str:
        self.sent.append(notification)
        return f"test:{notification.notification_id}"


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
    db: Sessions, auth_settings: Settings
) -> AsyncIterator[tuple[AsyncClient, FakeSessions]]:
    sessions = FakeSessions()
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(admin_staff.router)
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
        yield http, sessions


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def add_department(db: Sessions, name: str = "Water") -> str:
    department_id = new_ulid()
    async with db.begin() as session:
        session.add(Department(department_id=department_id, name=name))
    return department_id


async def add_staff(
    db: Sessions,
    settings: Settings,
    *,
    role: str = "officer",
    email: str | None = None,
    active: int = 1,
    can_reveal: bool = False,
    department_id: str | None = None,
) -> str:
    staff_id = new_ulid()
    address = email or f"{staff_id}@civic.test"
    cipher = FieldCipher.from_settings(settings)
    encrypted = cipher.encrypt(address, email_context(staff_id))
    async with db.begin() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=email_hash(settings.phone_pepper, address),
                email_enc=encrypted.blob,
                email_key_id=encrypted.key_id,
                name="Test Person",
                role=role,
                active=active,
                can_reveal_sealed=can_reveal,
            )
        )
        if department_id is not None:
            await session.flush()
            session.add(StaffDepartment(staff_id=staff_id, department_id=department_id))
    return staff_id


async def add_session(db: Sessions, staff_id: str) -> str:
    token_hash = new_ulid()
    now = datetime.now(UTC)
    async with db.begin() as session:
        session.add(
            AuthSession(
                session_id=new_ulid(),
                subject_type="staff",
                subject_id=staff_id,
                token_hash=token_hash,
                expires_at=now + timedelta(days=1),
                idle_expires_at=now + timedelta(hours=1),
                transport="bearer",
            )
        )
    return token_hash


async def patch(http: AsyncClient, token: str, staff_id: str, body: dict[str, object]) -> Response:
    return await http.patch(f"/v1/admin/staff/{staff_id}", json=body, headers=bearer(token))


async def test_list_filters_paginates_and_returns_safe_email(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
    auth_settings: Settings,
) -> None:
    http, sessions = client
    dept = await add_department(db)
    other = await add_department(db, "Health")
    admin = await add_staff(db, auth_settings, role="admin", email="admin@civic.test")
    officer = await add_staff(
        db,
        auth_settings,
        email="officer@civic.test",
        department_id=dept,
    )
    inactive = await add_staff(
        db,
        auth_settings,
        role="admin",
        email="inactive@civic.test",
        active=0,
        department_id=other,
    )
    sessions.add("admin", admin, "admin")
    sessions.add("officer", officer, "officer")

    response = await http.get(
        "/v1/admin/staff?role=officer&department=" + dept, headers=bearer("admin")
    )
    assert response.status_code == 200
    body = response.json()
    assert [item["staff_id"] for item in body["items"]] == [officer]
    assert body["items"][0]["email"] == "officer@civic.test"
    assert body["items"][0]["department_ids"] == [dept]
    assert body["next_cursor"] is None
    raw = response.text
    assert "email_hash" not in raw
    assert "email_enc" not in raw
    assert "token" not in raw

    active_response = await http.get("/v1/admin/staff?active=false", headers=bearer("admin"))
    assert active_response.status_code == 200
    assert [item["staff_id"] for item in active_response.json()["items"]] == [inactive]

    first = await http.get("/v1/admin/staff?limit=1", headers=bearer("admin"))
    assert first.status_code == 200
    first_body = first.json()
    assert len(first_body["items"]) == 1
    assert first_body["next_cursor"]
    second = await http.get(
        "/v1/admin/staff?limit=1&cursor=" + first_body["next_cursor"],
        headers=bearer("admin"),
    )
    assert second.status_code == 200
    assert second.json()["items"][0]["staff_id"] != first_body["items"][0]["staff_id"]

    assert (await http.get("/v1/admin/staff", headers=bearer("officer"))).status_code == 403


async def test_patch_requires_admin_and_recent_step_up(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
    auth_settings: Settings,
) -> None:
    http, sessions = client
    admin = await add_staff(db, auth_settings, role="admin")
    target = await add_staff(db, auth_settings)
    sessions.add("admin", admin, "admin", stepped_up=False)
    sessions.add("officer", target, "officer")

    assert (await patch(http, "admin", target, {"can_reveal_sealed": True})).status_code == 403
    sessions.add("admin", admin, "admin")
    assert (await patch(http, "officer", target, {"can_reveal_sealed": True})).status_code == 403


async def test_departments_and_reveal_flag_are_audited_and_revoke_sessions(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
    auth_settings: Settings,
) -> None:
    http, sessions = client
    admin = await add_staff(db, auth_settings, role="admin")
    dept = await add_department(db)
    other = await add_department(db, "Health")
    target = await add_staff(db, auth_settings, department_id=dept)
    token_hash = await add_session(db, target)
    sessions.add("admin", admin, "admin")

    response = await patch(
        http, "admin", target, {"department_ids": [other], "can_reveal_sealed": True}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["department_ids"] == [other]
    assert body["can_reveal_sealed"] is True
    assert token_hash in sessions.invalidated

    async with db() as session:
        row = await session.get(
            AuthSession,
            await session.scalar(
                select(AuthSession.session_id).where(AuthSession.token_hash == token_hash)
            ),
        )
        assert row is not None and row.revoked_at is not None
        actions = list(
            await session.scalars(
                select(ComplaintEvent.action).where(ComplaintEvent.actor_id == admin)
            )
        )
        assert "staff_departments_changed" in actions
        assert "staff_reveal_changed" in actions
        events = list(await session.scalars(select(ComplaintEvent)))
        for event in events:
            detail = event.detail_json or {}
            assert "email" not in detail
            assert "officer@civic.test" not in str(detail)

    response = await patch(http, "admin", target, {"can_reveal_sealed": False})
    assert response.status_code == 200
    assert response.json()["can_reveal_sealed"] is False


async def test_role_change_uses_dual_control_and_notifies_admins_with_ids_only(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
    auth_settings: Settings,
) -> None:
    http, sessions = client
    first = await add_staff(db, auth_settings, role="admin", email="first@civic.test")
    second = await add_staff(db, auth_settings, role="admin", email="second@civic.test")
    officer = await add_staff(db, auth_settings, email="officer@civic.test")
    target_hash = await add_session(db, officer)
    sessions.add("first", first, "admin")
    sessions.add("second", second, "admin")

    pending = await patch(http, "first", officer, {"role": "admin"})
    assert pending.status_code == 202
    request_id = pending.json()["role_request_id"]
    assert pending.json()["role_request_status"] == "pending"
    assert pending.json()["role"] == "officer"

    repeated = await patch(http, "first", officer, {"role": "admin"})
    assert repeated.status_code == 202
    assert repeated.json()["role_request_id"] == request_id

    self_approval = await http.post(
        f"/v1/admin/staff/role-requests/{request_id}/approve", headers=bearer("first")
    )
    assert self_approval.status_code == 403

    approved = await http.post(
        f"/v1/admin/staff/role-requests/{request_id}/approve", headers=bearer("second")
    )
    assert approved.status_code == 200
    assert approved.json()["role"] == "admin"
    assert approved.json()["role_request_status"] == "approved"
    assert target_hash in sessions.invalidated

    repeat_approval = await http.post(
        f"/v1/admin/staff/role-requests/{request_id}/approve", headers=bearer("second")
    )
    assert repeat_approval.status_code == 200

    async with db() as session:
        outbox = await session.scalar(
            select(Outbox).where(Outbox.topic == TOPIC_STAFF_ROLE_CHANGED)
        )
        assert outbox is not None
        assert outbox.payload["staff_id"] == officer
        assert set(outbox.payload) <= {"staff_id", "actor_id"}
        assert "officer@civic.test" not in str(outbox.payload)
        assert "first@civic.test" not in str(outbox.payload)
        sender = RecordingSender()
        await handle_outbox_topic(session, outbox, sender=sender)
        await session.commit()
        notifications = list(
            await session.scalars(
                select(Notification).where(Notification.template_key == TOPIC_STAFF_ROLE_CHANGED)
            )
        )
        recipients = {row.recipient_id for row in notifications}
        assert recipients == {first, second, officer}
        for row in notifications:
            assert "officer@civic.test" not in row.body
            assert officer in row.body
        events = list(
            await session.scalars(
                select(ComplaintEvent).where(ComplaintEvent.action == "staff_role_changed")
            )
        )
        assert len(events) == 1
        assert events[0].detail_json is not None
        assert events[0].detail_json["staff_id"] == officer


async def test_admin_deactivation_is_dual_controlled_and_revokes_sessions(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
    auth_settings: Settings,
) -> None:
    http, sessions = client
    first = await add_staff(db, auth_settings, role="admin")
    second = await add_staff(db, auth_settings, role="admin")
    second_hash = await add_session(db, second)
    sessions.add("first", first, "admin")
    sessions.add("second", second, "admin")

    pending = await patch(http, "first", second, {"active": False})
    assert pending.status_code == 202
    assert pending.json()["active"] is True
    request_id = pending.json()["role_request_id"]

    approved = await http.post(
        f"/v1/admin/staff/role-requests/{request_id}/approve", headers=bearer("second")
    )
    assert approved.status_code == 200
    assert approved.json()["active"] is False
    assert second_hash in sessions.invalidated

    async with db() as session:
        events = list(
            await session.scalars(
                select(ComplaintEvent).where(ComplaintEvent.action == "staff_deactivated")
            )
        )
        assert len(events) == 1
        outbox = await session.scalar(
            select(Outbox).where(Outbox.topic == TOPIC_STAFF_ACTIVATION_CHANGED)
        )
        assert outbox is not None
        assert set(outbox.payload) <= {"staff_id", "actor_id"}


async def test_expired_role_request_is_refused(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
    auth_settings: Settings,
) -> None:
    http, sessions = client
    first = await add_staff(db, auth_settings, role="admin")
    second = await add_staff(db, auth_settings, role="admin")
    officer = await add_staff(db, auth_settings)
    sessions.add("first", first, "admin")
    sessions.add("second", second, "admin")

    pending = await patch(http, "first", officer, {"role": "admin"})
    request_id = pending.json()["role_request_id"]
    async with db.begin() as session:
        await session.execute(
            update(StaffRoleRequest)
            .where(StaffRoleRequest.request_id == request_id)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )

    refused = await http.post(
        f"/v1/admin/staff/role-requests/{request_id}/approve", headers=bearer("second")
    )
    assert refused.status_code == 409

    async with db() as session:
        row = await session.get(StaffRoleRequest, request_id)
        assert row is not None and row.status == "expired"
        target = await session.get(StaffUser, officer)
        assert target is not None and target.role == "officer"
        events = list(
            await session.scalars(
                select(ComplaintEvent).where(ComplaintEvent.action == "staff_role_request_expired")
            )
        )
        assert events


async def test_last_active_admin_is_protected_in_code_and_database(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
    auth_settings: Settings,
) -> None:
    http, sessions = client
    admin = await add_staff(db, auth_settings, role="admin")
    sessions.add("admin", admin, "admin")

    response = await patch(http, "admin", admin, {"active": False})
    assert response.status_code == 409
    assert "last active admin" in response.json()["detail"].lower()

    with pytest.raises(IntegrityError) as caught:
        async with db.begin() as session:
            await session.execute(
                update(StaffUser).where(StaffUser.staff_id == admin).values(role="officer")
            )
    assert "the last active admin cannot be removed" in str(caught.value)
