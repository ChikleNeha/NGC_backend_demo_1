"""Phase 7 Slice D: sealed reveal, 15-minute grants and identity dual control."""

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
from app.auth.crypto import FieldCipher, keyed_hash, new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    Category,
    Complaint,
    ComplaintEvent,
    Department,
    Notification,
    Outbox,
    SealedAccess,
    StaffDepartment,
    StaffUser,
)
from app.db.session import create_db_engine, create_session_factory
from app.domain.audit import chain_is_intact
from app.domain.masking import mask_text

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
CLEAN = text(
    "TRUNCATE complaints, complaint_events, promises, notifications, outbox,"
    " sealed_access, risk_scores, complaint_clusters, cluster_members, categories,"
    " departments, staff_users, staff_departments, review_items, citizens,"
    " evidence_items, closure_verifications, confirmation_reminders,"
    " fix_watch_links CASCADE"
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
        *,
        stepped_up: bool = True,
    ) -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type="staff",
            subject_id=subject_id,
            role=role,
            department_ids=department_ids,
            remember=False,
            device_hash=None,
            step_up_at=datetime.now(UTC) if stepped_up else None,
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
    db: Sessions, auth_settings: Settings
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


async def add_department(db: Sessions, name: str = "Water") -> str:
    department_id = new_ulid()
    async with db.begin() as session:
        session.add(Department(department_id=department_id, name=name))
    return department_id


async def add_staff(
    db: Sessions,
    role: str,
    department_id: str | None = None,
    *,
    can_reveal: bool = True,
) -> str:
    staff_id = new_ulid()
    async with db.begin() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=staff_id,
                email_enc=b"x",
                email_key_id="v1",
                role=role,
                can_reveal_sealed=can_reveal,
            )
        )
        if department_id is not None:
            await session.flush()
            session.add(StaffDepartment(staff_id=staff_id, department_id=department_id))
    return staff_id


async def add_category(db: Sessions, department_id: str, *, sensitive: int = 1) -> str:
    category_id = new_ulid()
    async with db.begin() as session:
        session.add(
            Category(
                category_id=category_id,
                category="Health",
                responsible_department_id=department_id,
                sla_days=5,
                sensitive=sensitive,
                identity_hiding=sensitive,
                auto_resolution_allowed=0,
            )
        )
    return category_id


async def add_complaint(
    db: Sessions,
    settings: Settings,
    *,
    department_id: str | None,
    category_id: str | None = None,
    text_value: str = "SEALED-TEXT 9800000000",
    masked_value: str = "SEALED-MASKED",
    sensitive: int = 1,
    identity_hidden: int = 1,
    handle: str | None = "HANDLE-PRIVATE",
) -> tuple[str, str]:
    complaint_id = new_ulid()
    public_id = f"GRV-{new_ulid()[-8:]}"
    cipher = FieldCipher.from_settings(settings)
    encrypted = cipher.encrypt(text_value, f"complaints.text_original:{complaint_id}")
    async with db.begin() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id,
                language="en",
                input_mode="text",
                text_original_enc=encrypted.blob,
                text_key_id=encrypted.key_id,
                text_masked=masked_value,
                status="assigned",
                category_id=category_id,
                department_id=department_id,
                handle=handle,
                sensitive=sensitive,
                identity_hidden=identity_hidden,
                filed_at=datetime.now(UTC) - timedelta(hours=1),
            )
        )
    return complaint_id, public_id


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_text_reveal_audits_masked_reason_and_never_leaks(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
    auth_settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    http, sessions = client
    dept = await add_department(db)
    category = await add_category(db, dept)
    officer = await add_staff(db, "officer", dept)
    sessions.add("officer", officer, "officer", (dept,))
    complaint_id, public_id = await add_complaint(
        db,
        auth_settings,
        department_id=dept,
        category_id=category,
        text_value="SEALED-TEXT 9800000000",
    )
    reason = "Field visit needs caller number 9800000000"
    masked_reason = mask_text(reason)

    with caplog.at_level("INFO"):
        response = await http.post(
            f"/v1/staff/complaints/{public_id}/reveal",
            json={"reason": reason},
            headers=bearer("officer"),
        )
    assert response.status_code == 200
    body = response.json()
    assert body["text"] == "SEALED-TEXT 9800000000"
    assert body["access_id"]
    expires_at = datetime.fromisoformat(body["expires_at"])
    assert timedelta(minutes=14) <= expires_at - datetime.now(UTC) <= timedelta(minutes=16)
    assert "9800000000" not in str(caplog.text)
    assert "SEALED-TEXT" not in str(caplog.text)

    async with db() as session:
        access = await session.get(SealedAccess, body["access_id"])
        assert access is not None
        assert access.complaint_id == complaint_id
        assert access.staff_id == officer
        assert access.reason == masked_reason and "9800000000" not in access.reason
        assert access.scope == "text" and access.status == "active"
        assert access.expires_at == expires_at
        assert access.second_approver_id is None
        events = list(
            await session.scalars(
                select(ComplaintEvent)
                .where(ComplaintEvent.complaint_id == complaint_id)
                .order_by(ComplaintEvent.event_id)
            )
        )
        assert chain_is_intact(events)
        assert len(events) == 1
        event = events[0]
        assert event.action == "sealed_reveal"
        assert event.reason is None
        assert event.detail_json == {
            "access_id": body["access_id"],
            "complaint_id": complaint_id,
            "staff_id": officer,
            "scope": "text",
            "status": "active",
            "reason_hmac": keyed_hash(auth_settings.phone_pepper, "reveal_reason", masked_reason),
        }
        assert "SEALED-TEXT" not in str(event.detail_json)
        assert reason not in str(event.detail_json) and masked_reason not in str(event.detail_json)
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 0
        assert await session.scalar(select(func.count()).select_from(Notification)) == 0
        stored = await session.get(Complaint, complaint_id)
        assert stored is not None
        assert b"SEALED-TEXT" not in stored.text_original_enc

    # The normal staff responses stay sealed after a reveal response.
    detail = await http.get(f"/v1/staff/complaints/{public_id}", headers=bearer("officer"))
    assert detail.status_code == 200
    detail_body = detail.json()
    assert detail_body["sealed"] is True
    assert detail_body["text_masked"] is None
    assert "SEALED-TEXT" not in detail.text and "9800000000" not in detail.text
    listed = await http.get("/v1/staff/complaints", headers=bearer("officer"))
    assert listed.status_code == 200
    assert listed.json()["items"][0]["masked_snippet"] is None
    assert "SEALED-TEXT" not in listed.text and "SEALED-MASKED" not in listed.text


async def test_reveal_permissions_scope_reason_step_up_and_flag(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
    auth_settings: Settings,
) -> None:
    http, sessions = client
    dept_a = await add_department(db, "A")
    dept_b = await add_department(db, "B")
    officer = await add_staff(db, "officer", dept_a)
    no_flag = await add_staff(db, "officer", dept_a, can_reveal=False)
    other_dept = await add_staff(db, "officer", dept_b)
    admin = await add_staff(db, "admin", None)
    admin_no_flag = await add_staff(db, "admin", None, can_reveal=False)
    sessions.add("officer", officer, "officer", (dept_a,))
    sessions.add("noflag", no_flag, "officer", (dept_a,))
    sessions.add("other", other_dept, "officer", (dept_b,))
    sessions.add("admin", admin, "admin")
    sessions.add("admin_no_flag", admin_no_flag, "admin")
    sessions.add("citizen", "C1", "citizen")
    sessions.add("norecent", officer, "officer", (dept_a,), stepped_up=False)
    _complaint_id, public_id = await add_complaint(db, auth_settings, department_id=dept_a)
    _plain_id, plain_public = await add_complaint(
        db, auth_settings, department_id=dept_a, sensitive=0, identity_hidden=0
    )
    url = f"/v1/staff/complaints/{public_id}/reveal"

    assert (
        await http.post(url, json={"reason": "Valid reason"}, headers=bearer("citizen"))
    ).status_code == 403
    assert (
        await http.post(url, json={"reason": "Valid reason"}, headers=bearer("noflag"))
    ).status_code == 403
    assert (
        await http.post(url, json={"reason": "Valid reason"}, headers=bearer("admin_no_flag"))
    ).status_code == 403
    assert (
        await http.post(url, json={"reason": "Valid reason"}, headers=bearer("other"))
    ).status_code == 404
    assert (
        await http.post(url, json={"reason": "Valid reason"}, headers=bearer("norecent"))
    ).status_code == 403
    assert (
        await http.post(url, json={"reason": "no"}, headers=bearer("officer"))
    ).status_code == 422
    assert (
        await http.post(url, json={"reason": "     "}, headers=bearer("officer"))
    ).status_code == 422
    assert (
        await http.post(
            url, json={"reason": "Valid reason", "extra": True}, headers=bearer("officer")
        )
    ).status_code == 422
    assert (
        await http.post(
            f"/v1/staff/complaints/{plain_public}/reveal",
            json={"reason": "Valid reason"},
            headers=bearer("officer"),
        )
    ).status_code == 409

    # Admin has cross-department scope.
    ok = await http.post(url, json={"reason": "Valid reason"}, headers=bearer("admin"))
    assert ok.status_code == 200 and ok.json()["text"] == "SEALED-TEXT 9800000000"


async def test_identity_reveal_needs_distinct_admin_and_expires(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
    auth_settings: Settings,
) -> None:
    http, sessions = client
    dept = await add_department(db)
    category = await add_category(db, dept)
    officer = await add_staff(db, "officer", dept)
    admin = await add_staff(db, "admin", None)
    second_admin = await add_staff(db, "admin", None)
    other_officer = await add_staff(db, "officer", dept)
    sessions.add("officer", officer, "officer", (dept,))
    sessions.add("admin", admin, "admin")
    sessions.add("second", second_admin, "admin")
    sessions.add("other_officer", other_officer, "officer", (dept,))
    complaint_id, public_id = await add_complaint(
        db, auth_settings, department_id=dept, category_id=category, handle="HANDLE-ABC"
    )

    pending = await http.post(
        f"/v1/staff/complaints/{public_id}/reveal",
        json={"reason": "Need to contact complainant", "identity": True},
        headers=bearer("officer"),
    )
    assert pending.status_code == 200
    pending_body = pending.json()
    assert pending_body["status"] == "pending_approval"
    assert "text" not in pending_body and "handle" not in pending_body
    assert "identity" not in pending_body
    access_id = pending_body["access_id"]

    # The same staff cannot approve their own request, and an officer cannot approve it.
    self_approve = await http.post(
        f"/v1/staff/sealed-access/{access_id}/approve", headers=bearer("officer")
    )
    assert self_approve.status_code == 403
    officer_approve = await http.post(
        f"/v1/staff/sealed-access/{access_id}/approve", headers=bearer("other_officer")
    )
    assert officer_approve.status_code == 403
    approved = await http.post(
        f"/v1/staff/sealed-access/{access_id}/approve",
        json={"reason": "Verified for field visit"},
        headers=bearer("second"),
    )
    assert approved.status_code == 200
    approved_body = approved.json()
    assert approved_body["access_id"] == access_id
    assert approved_body["status"] == "active"
    assert approved_body["handle"] == "HANDLE-ABC"
    assert approved_body["identity"] == "HANDLE-ABC"
    expires_at = datetime.fromisoformat(approved_body["expires_at"])
    assert timedelta(minutes=14) <= expires_at - datetime.now(UTC) <= timedelta(minutes=16)

    async with db() as session:
        access = await session.get(SealedAccess, access_id)
        assert access is not None
        assert access.status == "active" and access.scope == "identity"
        assert access.second_approver_id == second_admin
        assert access.approved_at is not None
        events = list(
            await session.scalars(
                select(ComplaintEvent)
                .where(ComplaintEvent.complaint_id == complaint_id)
                .order_by(ComplaintEvent.event_id)
            )
        )
        assert chain_is_intact(events)
        assert [e.action for e in events] == ["sealed_reveal", "sealed_identity_approved"]
        for event in events:
            assert event.reason is None
            assert "HANDLE-ABC" not in str(event.detail_json)

    # An admin cannot approve their own identity request.
    admin_pending = await http.post(
        f"/v1/staff/complaints/{public_id}/reveal",
        json={"reason": "Admin request", "identity": True},
        headers=bearer("admin"),
    )
    assert admin_pending.status_code == 200
    admin_self = await http.post(
        f"/v1/staff/sealed-access/{admin_pending.json()['access_id']}/approve",
        headers=bearer("admin"),
    )
    assert admin_self.status_code == 403

    # Re-approving an already active grant is refused; expired pending grants cannot activate.
    again = await http.post(
        f"/v1/staff/sealed-access/{access_id}/approve", headers=bearer("second")
    )
    assert again.status_code == 409
    second_pending = await http.post(
        f"/v1/staff/complaints/{public_id}/reveal",
        json={"reason": "Second request", "identity": True},
        headers=bearer("officer"),
    )
    expired_id = second_pending.json()["access_id"]
    async with db.begin() as session:
        expired = await session.get(SealedAccess, expired_id)
        assert expired is not None
        expired.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    expired_approve = await http.post(
        f"/v1/staff/sealed-access/{expired_id}/approve", headers=bearer("second")
    )
    assert expired_approve.status_code == 409
    async with db() as session:
        expired = await session.get(SealedAccess, expired_id)
        assert expired is not None and expired.status == "expired"
        assert expired.second_approver_id is None
