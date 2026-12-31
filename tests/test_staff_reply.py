"""Phase 7 Slice D: staff reply delivery, idempotency, masking and audit safety."""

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

from app.api import complaints, staff_complaints
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.auth.crypto import new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    Category,
    Citizen,
    Complaint,
    ComplaintEvent,
    Department,
    Notification,
    Outbox,
    StaffDepartment,
    StaffUser,
)
from app.db.session import create_db_engine, create_session_factory
from app.domain.audit import chain_is_intact
from app.domain.masking import mask_text
from app.domain.notifications import (
    DISCREET_TEMPLATES,
    TOPIC_STAFF_REPLY,
    NoopSender,
    handle_outbox_topic,
)

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
CLEAN = text(
    "TRUNCATE complaints, complaint_events, promises, notifications, outbox,"
    " sealed_access, risk_scores, complaint_clusters, cluster_members, categories,"
    " departments, staff_users, staff_departments, review_items, citizens,"
    " evidence_items, closure_verifications, confirmation_reminders,"
    " fix_watch_links, idempotency_keys CASCADE"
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
        subject_type: str | None = None,
    ) -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type=subject_type or ("citizen" if role == "citizen" else "staff"),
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
    db: Sessions, auth_settings: Settings
) -> AsyncIterator[tuple[AsyncClient, FakeSessions]]:
    sessions = FakeSessions()
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(staff_complaints.router)
    app.include_router(complaints.router)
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


async def add_category(db: Sessions, department_id: str) -> str:
    category_id = new_ulid()
    async with db.begin() as session:
        session.add(
            Category(
                category_id=category_id,
                category="Water supply",
                responsible_department_id=department_id,
                sla_days=5,
                sensitive=0,
                auto_resolution_allowed=0,
            )
        )
    return category_id


async def add_staff(db: Sessions, role: str, department_id: str | None = None) -> str:
    staff_id = new_ulid()
    async with db.begin() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=staff_id,
                email_enc=b"x",
                email_key_id="v1",
                role=role,
            )
        )
        if department_id is not None:
            await session.flush()
            session.add(StaffDepartment(staff_id=staff_id, department_id=department_id))
    return staff_id


async def add_citizen(db: Sessions, language: str = "en") -> str:
    citizen_id = new_ulid()
    async with db.begin() as session:
        session.add(
            Citizen(
                citizen_id=citizen_id,
                phone_hash=citizen_id,
                phone_enc=b"x",
                phone_key_id="v1",
                phone_last4="0000",
                preferred_language=language,
            )
        )
    return citizen_id


async def add_complaint(
    db: Sessions,
    *,
    citizen_id: str | None = None,
    department_id: str | None = None,
    category_id: str | None = None,
    status: str = "assigned",
    language: str = "en",
    discreet: int = 1,
    sensitive: int = 0,
    identity_hidden: int = 0,
) -> tuple[str, str]:
    complaint_id = new_ulid()
    public_id = f"GRV-{new_ulid()[-8:]}"
    async with db.begin() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id,
                citizen_id=citizen_id,
                language=language,
                input_mode="text",
                text_original_enc=b"secret",
                text_key_id="v1",
                text_masked="MASKED-COMPLAINT-SECRET",
                status=status,
                category_id=category_id,
                department_id=department_id,
                sensitive=sensitive,
                identity_hidden=identity_hidden,
                discreet_messages=discreet,
                filed_at=datetime.now(UTC) - timedelta(hours=1),
            )
        )
    return complaint_id, public_id


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def post_headers(token: str, key: str | None = None) -> dict[str, str]:
    return {**bearer(token), "Idempotency-Key": key or new_ulid()}


async def test_reply_masks_stores_audits_queues_and_preserves_timeline(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
    auth_settings: Settings,
) -> None:
    http, sessions = client
    dept = await add_department(db)
    category = await add_category(db, dept)
    citizen = await add_citizen(db, language="mr")
    officer = await add_staff(db, "officer", dept)
    sessions.add("officer", officer, "officer", (dept,))
    sessions.add("citizen", citizen, "citizen", subject_type="citizen")
    complaint_id, public_id = await add_complaint(
        db,
        citizen_id=citizen,
        department_id=dept,
        category_id=category,
        language="mr",
        discreet=0,
    )
    message = "The repair is complete. Call 9800000000 to confirm."
    masked = mask_text(message)

    response = await http.post(
        f"/v1/staff/complaints/{public_id}/reply",
        json={"message": message},
        headers=post_headers("officer"),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["public_id"] == public_id
    assert body["status"] == "assigned"
    assert body["notification_queued"] is True
    event_id = body["event_id"]

    async with db() as session:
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
        assert event.event_id == event_id
        assert event.action == "staff_reply"
        assert event.actor_type == "officer" and event.actor_id == officer
        assert event.reason == masked and "9800000000" not in event.reason
        assert event.detail_json is not None
        assert set(event.detail_json) == {"message_hmac"}
        assert message not in str(event.detail_json) and masked not in str(event.detail_json)

        outboxes = list(await session.scalars(select(Outbox)))
        assert len(outboxes) == 1
        outbox = outboxes[0]
        assert outbox.topic == TOPIC_STAFF_REPLY
        assert outbox.payload == {"complaint_id": complaint_id, "event_id": event_id}
        assert message not in str(outbox.payload) and masked not in str(outbox.payload)
        assert "MASKED-COMPLAINT-SECRET" not in str(outbox.payload)
        assert await session.scalar(select(func.count()).select_from(Notification)) == 0

        # Deliver through the existing outbox handler: localized template, no reply body.
        await handle_outbox_topic(session, outbox, sender=NoopSender())
        await session.commit()
        notes = list(await session.scalars(select(Notification)))
        assert len(notes) == 1
        note = notes[0]
        assert note.template_key == "staff_reply"
        assert note.language == "mr" and note.discreet == 0
        assert public_id in note.body and "साइन इन" in note.body
        assert message not in note.body and masked not in note.body
        assert "MASKED-COMPLAINT-SECRET" not in note.body

    # Citizen timeline keeps the reply label and never exposes sealed text/body.
    citizen_view = await http.get(f"/v1/complaints/{public_id}", headers=bearer("citizen"))
    assert citizen_view.status_code == 200
    timeline = citizen_view.json()["timeline"]
    assert any(item["label"] == "विभागाकडून उत्तर" for item in timeline)
    assert message not in citizen_view.text and masked not in citizen_view.text
    assert "MASKED-COMPLAINT-SECRET" not in citizen_view.text


async def test_reply_idempotency_scope_state_and_validation(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
    auth_settings: Settings,
) -> None:
    http, sessions = client
    dept_a = await add_department(db, "A")
    dept_b = await add_department(db, "B")
    officer_a = await add_staff(db, "officer", dept_a)
    officer_b = await add_staff(db, "officer", dept_b)
    admin = await add_staff(db, "admin", None)
    sessions.add("a", officer_a, "officer", (dept_a,))
    sessions.add("b", officer_b, "officer", (dept_b,))
    sessions.add("admin", admin, "admin")
    sessions.add("citizen", "C1", "citizen")
    _complaint_id, public_id = await add_complaint(db, department_id=dept_a)
    closed_id, closed_public = await add_complaint(db, department_id=dept_a, status="closed")
    _rejected_id, rejected_public = await add_complaint(db, department_id=dept_a, status="rejected")
    url = f"/v1/staff/complaints/{public_id}/reply"

    key = new_ulid()
    first = await http.post(
        url, json={"message": "Please confirm."}, headers=post_headers("a", key)
    )
    assert first.status_code == 200
    replay = await http.post(
        url, json={"message": "Please confirm."}, headers=post_headers("a", key)
    )
    assert replay.status_code == 200 and replay.json() == first.json()
    reused = await http.post(
        url, json={"message": "Different body."}, headers=post_headers("a", key)
    )
    assert reused.status_code == 409
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(ComplaintEvent)) == 1
        assert await session.scalar(select(func.count()).select_from(Outbox)) == 1

    assert (await http.post(url, json={"message": "Hi"}, headers=bearer("a"))).status_code == 422
    assert (
        await http.post(url, json={"message": "   "}, headers=post_headers("a"))
    ).status_code == 422
    assert (
        await http.post(url, json={"message": "Hi", "extra": 1}, headers=post_headers("a"))
    ).status_code == 422
    assert (
        await http.post(url, json={"message": "Hi"}, headers=post_headers("b"))
    ).status_code == 404
    assert (
        await http.post(url, json={"message": "Hi"}, headers=post_headers("citizen"))
    ).status_code == 403
    assert (
        await http.post(
            f"/v1/staff/complaints/{closed_public}/reply",
            json={"message": "Hi"},
            headers=post_headers("a"),
        )
    ).status_code == 409
    assert (
        await http.post(
            f"/v1/staff/complaints/{rejected_public}/reply",
            json={"message": "Hi"},
            headers=post_headers("a"),
        )
    ).status_code == 409
    # Admin can reply across departments.
    admin_ok = await http.post(
        f"/v1/staff/complaints/{closed_public}/reply",
        json={"message": "Closed cannot reply"},
        headers=post_headers("admin"),
    )
    assert admin_ok.status_code == 409
    assert closed_id


async def test_sealed_reply_is_discreet_and_never_leaks_complaint_content(
    client: tuple[AsyncClient, FakeSessions],
    db: Sessions,
    auth_settings: Settings,
) -> None:
    http, sessions = client
    dept = await add_department(db)
    category = await add_category(db, dept)
    citizen = await add_citizen(db, language="hi")
    officer = await add_staff(db, "officer", dept)
    sessions.add("officer", officer, "officer", (dept,))
    complaint_id, public_id = await add_complaint(
        db,
        citizen_id=citizen,
        department_id=dept,
        category_id=category,
        language="hi",
        discreet=1,
        sensitive=1,
        identity_hidden=1,
    )
    response = await http.post(
        f"/v1/staff/complaints/{public_id}/reply",
        json={"message": "Please call 9800000000."},
        headers=post_headers("officer"),
    )
    assert response.status_code == 200
    async with db() as session:
        outbox = await session.scalar(select(Outbox))
        assert outbox is not None
        assert outbox.payload == {
            "complaint_id": complaint_id,
            "event_id": response.json()["event_id"],
        }
        await handle_outbox_topic(session, outbox, sender=NoopSender())
        await session.commit()
        note = await session.scalar(select(Notification))
        assert note is not None
        assert note.template_key == "staff_reply"
        assert note.language == "hi" and note.discreet == 1
        assert note.body == DISCREET_TEMPLATES["hi"].format(public_id=public_id)
        assert "9800000000" not in note.body
        assert "MASKED-COMPLAINT-SECRET" not in note.body
