"""Ext5 silent citizens: draft resume/retry safety and reply reminders."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import intake
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import FieldCipher, new_ulid
from app.auth.rate_limit import RateLimiter
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    Category,
    Citizen,
    ClientSubmission,
    Complaint,
    Department,
    IdempotencyKey,
    IntakeSession,
    ReplyReminder,
    ReviewItem,
)
from app.db.session import create_db_engine, create_session_factory
from app.domain.clock import advance, business_now
from app.domain.intake import DraftFields, start_session, update_draft
from app.domain.routing import change_status
from app.domain.silent import check_reply_reminders, reminder_days, schedule_reply_reminders
from app.domain.state_machine import Actor, Status

pytestmark = pytest.mark.asyncio
Sessions = async_sessionmaker[AsyncSession]
FORMS = {"description": "No water for three days", "taluka": "Hingna", "locality": "Ward 4"}
CLEAN = text(
    "TRUNCATE complaints, complaint_events, promises, notifications, outbox,"
    " intake_sessions, idempotency_keys, citizens, staff_users, staff_departments,"
    " categories, departments, review_items, client_submissions, reply_reminders,"
    " automation_triggers, demo_clock CASCADE"
)


@pytest_asyncio.fixture
async def db(migrated_url: str) -> AsyncIterator[Sessions]:
    engine = create_db_engine(type("S", (), {"get_secret_value": lambda self: migrated_url})())
    factory = create_session_factory(engine)
    async with engine.begin() as connection:
        await connection.execute(CLEAN)
    yield factory
    async with engine.begin() as connection:
        await connection.execute(CLEAN)
    await engine.dispose()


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
            step_up_at=None,
            transport="bearer",
        )

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token not in self.principals:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principals[token]


@pytest.fixture
def sessions() -> FakeSessions:
    return FakeSessions()


@pytest_asyncio.fixture
async def client(
    db: Sessions,
    auth_settings: Settings,
    auth_redis: object,
    sessions: FakeSessions,
) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(intake.router)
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


async def add_citizen(db: Sessions) -> str:
    citizen_id = new_ulid()
    async with db.begin() as session:
        session.add(
            Citizen(
                citizen_id=citizen_id,
                phone_hash=citizen_id,
                phone_enc=b"x",
                phone_key_id="v1",
                phone_last4="0000",
            )
        )
    return citizen_id


async def add_category(db: Sessions, *, priority: str | None = None) -> str:
    department_id, category_id = new_ulid(), new_ulid()
    async with db.begin() as session:
        session.add(Department(department_id=department_id, name="Water"))
        await session.flush()
        session.add(
            Category(
                category_id=category_id,
                category="Water",
                responsible_department_id=department_id,
                sla_days=5,
                priority=priority,
            )
        )
    return category_id


async def add_complaint(
    db: Sessions,
    *,
    citizen_id: str,
    status: str = "resolved_pending_confirmation",
    urgency: str | None = None,
    sensitive: int = 0,
    identity_hidden: int = 0,
    category_id: str | None = None,
    language: str = "en",
) -> str:
    complaint_id = new_ulid()
    async with db.begin() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=f"GRV-{complaint_id[-7:]}",
                citizen_id=citizen_id,
                language=language,
                input_mode="text",
                text_original_enc=b"sealed",
                text_key_id="v1",
                text_masked="No water for three days",
                category_id=category_id,
                urgency=urgency,
                sensitive=sensitive,
                identity_hidden=identity_hidden,
                status=status,
                filed_at=datetime(2026, 1, 1, tzinfo=UTC),
                status_changed_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
    return complaint_id


async def make_draft(db: Sessions, cipher: FieldCipher, citizen_id: str) -> str:
    async with db.begin() as session:
        row, _ = await start_session(
            session, language="en", filed_for_other=False, citizen_id=citizen_id
        )
        await update_draft(session, row, DraftFields.model_validate(FORMS), cipher)
        return row.session_id


async def test_draft_lives_30_days_and_business_clock_expires_it(
    db: Sessions, auth_settings: Settings
) -> None:
    citizen = await add_citizen(db)
    cipher = FieldCipher.from_settings(auth_settings)
    session_id = await make_draft(db, cipher, citizen)
    async with db() as session:
        row = await session.get(IntakeSession, session_id)
        assert row is not None
        assert row.expires_at > datetime.now(UTC) + timedelta(days=29, hours=23)
    async with db.begin() as session:
        await advance(session, days=30)
    async with db() as session:
        row = await session.get(IntakeSession, session_id)
        assert row is not None
        assert await business_now(session) >= row.expires_at


async def test_resume_draft_with_token_and_reject_wrong_token(
    client: AsyncClient, db: Sessions, auth_settings: Settings
) -> None:
    import uuid

    started = await client.post(
        "/v1/intake/sessions",
        json={"language": "en", "filed_for_other": False},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert started.status_code == 201
    token = started.json()["intake_token"]
    session_id = started.json()["session_id"]
    patched = await client.patch(
        f"/v1/intake/sessions/{session_id}",
        json=FORMS,
        headers={"X-Intake-Token": token},
    )
    assert patched.status_code == 200
    resumed = await client.get(
        f"/v1/intake/sessions/{session_id}", headers={"X-Intake-Token": token}
    )
    assert resumed.status_code == 200
    assert resumed.json()["draft"]["description"] == FORMS["description"]
    wrong = await client.get(
        f"/v1/intake/sessions/{session_id}", headers={"X-Intake-Token": "wrong-token"}
    )
    assert wrong.status_code == 404
    missing = await client.get(f"/v1/intake/sessions/{session_id}")
    assert missing.status_code == 404
    async with db() as session:
        row = await session.get(IntakeSession, session_id)
        assert row is not None


async def test_retry_replays_after_idempotency_key_is_purged(
    client: AsyncClient, db: Sessions, auth_settings: Settings, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    cipher = FieldCipher.from_settings(auth_settings)
    first_draft = await make_draft(db, cipher, citizen)
    second_draft = await make_draft(db, cipher, citizen)
    sessions.add("citizen-token", citizen)
    headers = {"Authorization": "Bearer citizen-token", "Idempotency-Key": "submit-first"}
    body = {"client_submission_id": "client-submit-0001"}
    first = await client.post(
        f"/v1/intake/sessions/{first_draft}/submit", json=body, headers=headers
    )
    assert first.status_code == 200
    assert first.json()["replayed"] is False
    async with db.begin() as session:
        await session.execute(text("DELETE FROM idempotency_keys"))
    second = await client.post(
        f"/v1/intake/sessions/{second_draft}/submit",
        json=body,
        headers={**headers, "Idempotency-Key": "submit-second"},
    )
    assert second.status_code == 200
    assert second.json()["public_id"] == first.json()["public_id"]
    assert second.json()["replayed"] is True
    async with db() as session:
        count = await session.scalar(select(func.count()).select_from(Complaint))
        assert count == 1
        assert await session.scalar(select(func.count()).select_from(ClientSubmission)) == 1
        assert await session.scalar(select(func.count()).select_from(IdempotencyKey)) == 1


async def test_different_citizen_same_client_id_is_separate(
    client: AsyncClient, db: Sessions, auth_settings: Settings, sessions: FakeSessions
) -> None:
    first, second = await add_citizen(db), await add_citizen(db)
    cipher = FieldCipher.from_settings(auth_settings)
    d1, d2 = await make_draft(db, cipher, first), await make_draft(db, cipher, second)
    sessions.add("c1", first)
    sessions.add("c2", second)
    body = {"client_submission_id": "client-submit-0001"}
    r1 = await client.post(
        f"/v1/intake/sessions/{d1}/submit",
        json=body,
        headers={"Authorization": "Bearer c1", "Idempotency-Key": "one"},
    )
    r2 = await client.post(
        f"/v1/intake/sessions/{d2}/submit",
        json=body,
        headers={"Authorization": "Bearer c2", "Idempotency-Key": "two"},
    )
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["public_id"] != r2.json()["public_id"]


async def test_reminders_send_at_3_and_7_days_and_rerun_is_noop(db: Sessions) -> None:
    citizen = await add_citizen(db)
    complaint_id = await add_complaint(db, citizen_id=citizen)
    async with db.begin() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        await schedule_reply_reminders(session, complaint)
        first = await check_reply_reminders(session, now=datetime.now(UTC) + timedelta(days=3))
        assert first.sent == 1
        again = await check_reply_reminders(session, now=datetime.now(UTC) + timedelta(days=3))
        assert again.sent == 0
    async with db.begin() as session:
        second_report = await check_reply_reminders(
            session, now=datetime.now(UTC) + timedelta(days=7)
        )
        assert second_report.sent == 1
        again = await check_reply_reminders(session, now=datetime.now(UTC) + timedelta(days=7))
        assert again.sent == 0
    async with db() as session:
        rows = list(
            await session.scalars(select(ReplyReminder).order_by(ReplyReminder.reminder_no))
        )
        assert [row.status for row in rows] == ["sent", "sent"]
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None and complaint.status == "resolved_pending_confirmation"


async def test_urgent_creates_one_review_item_and_confirmation_cancels(db: Sessions) -> None:
    citizen = await add_citizen(db)
    category = await add_category(db, priority="high")
    complaint_id = await add_complaint(
        db,
        citizen_id=citizen,
        urgency="HIGH",
        category_id=category,
    )
    async with db.begin() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        await schedule_reply_reminders(session, complaint)
        report = await check_reply_reminders(session, now=datetime.now(UTC) + timedelta(days=3))
        assert report.urgent_flagged == 1
        again = await check_reply_reminders(session, now=datetime.now(UTC) + timedelta(days=3))
        assert again.urgent_flagged == 0
    async with db() as session:
        reviews = list(
            await session.scalars(
                select(ReviewItem).where(ReviewItem.rule == "silent_citizen_urgent")
            )
        )
        assert len(reviews) == 1 and reviews[0].status == "open"
    # A confirmation path cancels the still-pending second reminder.
    async with db.begin() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        await change_status(
            session,
            complaint,
            Status.CLOSED,
            Actor.CITIZEN,
            actor_id=citizen,
        )
    async with db() as session:
        second = await session.scalar(select(ReplyReminder).where(ReplyReminder.reminder_no == 2))
        assert second is not None and second.status == "cancelled"


async def test_reminder_days_default() -> None:
    assert reminder_days(None) == (3, 7)
