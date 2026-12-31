"""Citizen complaints API against real Postgres and Redis (needs Docker)."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import complaints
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
    ComplaintEvent,
    Department,
    Feedback,
    Promise,
    StaffUser,
)
from app.main import create_app

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
NOW = datetime.now(UTC)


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
    app.include_router(complaints.router)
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


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def post_headers(token: str, key: str | None = None) -> dict[str, str]:
    return {**bearer(token), "Idempotency-Key": key or new_ulid()}


async def add_citizen(db: Sessions, language: str = "en") -> str:
    citizen_id = new_ulid()
    async with db() as session:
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
        await session.commit()
    return citizen_id


async def add_category(
    db: Sessions, *, sensitive: int = 0, identity_hiding: int = 0
) -> tuple[str, str, str]:
    department_id, category_id, department_name = new_ulid(), new_ulid(), "Water Department"
    async with db() as session:
        session.add(Department(department_id=department_id, name=department_name))
        await session.flush()
        session.add(
            Category(
                category_id=category_id,
                category="Water supply",
                subcategory="No water",
                responsible_department_id=department_id,
                sla_days=5,
                sensitive=sensitive,
                identity_hiding=identity_hiding,
            )
        )
        await session.commit()
    return category_id, department_id, department_name


async def add_complaint(
    db: Sessions,
    *,
    citizen_id: str,
    status: str = "submitted",
    public_id: str | None = None,
    category_id: str | None = None,
    department_id: str | None = None,
    filed_at: datetime | None = None,
    sensitive: int = 0,
    identity_hidden: int = 0,
    assigned_staff_id: str | None = None,
    closed_at: datetime | None = None,
    text_masked: str = "masked text",
) -> str:
    complaint_id = new_ulid()
    async with db() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id or f"GRV-{new_ulid()[:6]}",
                citizen_id=citizen_id,
                language="en",
                input_mode="text",
                text_original_enc=b"secret",
                text_key_id="v1",
                text_masked=text_masked,
                status=status,
                category_id=category_id,
                department_id=department_id,
                filed_at=filed_at or datetime.now(UTC),
                status_changed_at=filed_at or datetime.now(UTC),
                sensitive=sensitive,
                identity_hidden=identity_hidden,
                assigned_staff_id=assigned_staff_id,
                closed_at=closed_at,
            )
        )
        await session.commit()
    return complaint_id


async def add_event(
    db: Sessions, complaint_id: str, action: str, *, at: datetime, to_status: str | None = None
) -> None:
    async with db() as session:
        session.add(
            ComplaintEvent(
                complaint_id=complaint_id,
                actor_type="system",
                action=action,
                to_status=to_status,
                created_at=at,
                prev_hash=new_ulid(),  # these rows are not part of the chain under test
                hash=new_ulid(),
            )
        )
        await session.commit()


async def add_promise(
    db: Sessions, complaint_id: str, kind: str, *, due_at: datetime, seq: int = 1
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
                prev_hash=new_ulid(),
                hash=new_ulid(),
            )
        )
        await session.commit()
    return promise_id


async def test_list_own_complaints_newest_first_and_paginated(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    other = await add_citizen(db)
    sessions.add("me", citizen)
    sessions.add("other", other)
    category, department, _ = await add_category(db)
    base = NOW - timedelta(days=5)
    ids = []
    for index in range(3):
        ids.append(
            await add_complaint(
                db,
                citizen_id=citizen,
                public_id=f"GRV-90{index + 100}",
                category_id=category,
                department_id=department,
                filed_at=base + timedelta(days=index),
            )
        )
    await add_complaint(
        db, citizen_id=other, public_id="GRV-999999", filed_at=base + timedelta(days=9)
    )

    first = await client.get("/v1/me/complaints", params={"limit": 2}, headers=bearer("me"))
    assert first.status_code == 200
    body = first.json()
    assert [item["public_id"] for item in body["items"]] == ["GRV-90102", "GRV-90101"]
    assert body["items"][0]["category_label"] == "Water supply - No water"
    assert body["items"][0]["status_label"] == "Submitted"
    assert body["next_cursor"]

    second = await client.get(
        "/v1/me/complaints",
        params={"limit": 2, "cursor": body["next_cursor"]},
        headers=bearer("me"),
    )
    assert second.status_code == 200
    assert [item["public_id"] for item in second.json()["items"]] == ["GRV-90100"]
    assert second.json()["next_cursor"] is None

    bad = await client.get(
        "/v1/me/complaints", params={"cursor": "not-a-cursor"}, headers=bearer("me")
    )
    assert bad.status_code == 422

    too_many = await client.get("/v1/me/complaints", params={"limit": 21}, headers=bearer("me"))
    assert too_many.status_code == 422
    assert ids


async def test_list_filters_by_status_and_localizes(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    sessions.add("me", citizen)
    await add_complaint(db, citizen_id=citizen, status="assigned", public_id="GRV-100001")
    await add_complaint(db, citizen_id=citizen, status="closed", public_id="GRV-100002")
    await add_complaint(db, citizen_id=citizen, status="rejected", public_id="GRV-100003")

    opened = await client.get(
        "/v1/me/complaints",
        params={"status_filter": "open"},
        headers={**bearer("me"), "Accept-Language": "mr-IN, mr;q=0.9"},
    )
    assert [i["public_id"] for i in opened.json()["items"]] == ["GRV-100001"]
    assert opened.json()["items"][0]["status_label"] == "अधिकाऱ्याकडे सोपवली"

    closed = await client.get(
        "/v1/me/complaints", params={"status_filter": "closed"}, headers=bearer("me")
    )
    assert {i["public_id"] for i in closed.json()["items"]} == {"GRV-100002", "GRV-100003"}

    all_items = await client.get("/v1/me/complaints", headers=bearer("me"))
    assert len(all_items.json()["items"]) == 3


async def test_read_own_complaint_with_promises_and_timeline(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db, language="hi")
    other = await add_citizen(db)
    sessions.add("me", citizen)
    sessions.add("other", other)
    category, department, department_name = await add_category(db)
    async with db() as session:
        session.add(
            StaffUser(
                staff_id="S1",
                email_hash=new_ulid(),
                email_enc=b"x",
                email_key_id="v1",
                role="officer",
            )
        )
        await session.commit()
    complaint_id = await add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-200001",
        status="resolved_pending_confirmation",
        category_id=category,
        department_id=department,
        assigned_staff_id="S1",
        filed_at=NOW - timedelta(days=2),
    )
    await add_promise(db, complaint_id, "resolution", due_at=NOW + timedelta(days=3))

    # The official timeline comes from real audit events written in order.
    from app.domain.audit import append_event

    async with db() as session:
        first = await append_event(
            session,
            complaint_id=complaint_id,
            actor_type="system",
            action="status_changed",
            from_status="submitted",
            to_status="submitted",
            reason="call 9800000000",
        )
        second = await append_event(
            session,
            complaint_id=complaint_id,
            actor_type="officer",
            action="status_changed",
            from_status="submitted",
            to_status="resolved_pending_confirmation",
        )
        await session.commit()
        second_id = second.event_id

    response = await client.get("/v1/complaints/GRV-200001", headers=bearer("me"))
    assert response.status_code == 200
    body = response.json()
    assert body["public_id"] == "GRV-200001"
    assert body["sealed"] is False
    assert body["assigned"] is True
    assert body["category_label"] == "Water supply - No water"
    assert body["department_name"] == department_name
    assert body["status_label"] == "समाधान हुआ, आपकी पुष्टि बाकी"  # prefers hi
    assert body["promises"] == [
        {
            "kind": "resolution",
            "text": "resolution promise",
            "due_at": body["promises"][0]["due_at"],
            "status": "pending",
        }
    ]
    assert [item["label"] for item in body["timeline"]] == [
        "समाधान हुआ, आपकी पुष्टि बाकी",
        "जमा किया गया",
    ]
    assert body["last_update_at"] >= body["filed_at"]
    assert "9800000000" not in response.text
    assert "masked text" not in response.text and "secret" not in response.text
    assert first.event_id < second_id

    english = await client.get(
        "/v1/complaints/GRV-200001",
        headers={**bearer("me"), "Accept-Language": "en-GB"},
    )
    assert english.json()["status_label"] == "Resolved, awaiting your confirmation"

    hidden = await client.get("/v1/complaints/GRV-200001", headers=bearer("other"))
    assert hidden.status_code == 404


async def test_sealed_complaint_has_generic_category_label(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    sessions.add("me", citizen)
    category, department, _ = await add_category(db, sensitive=1)
    await add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-300001",
        category_id=category,
        department_id=department,
        sensitive=1,
        text_masked="SECRET-MARKER",
    )
    response = await client.get("/v1/complaints/GRV-300001", headers=bearer("me"))
    assert response.status_code == 200
    assert response.json()["sealed"] is True
    assert response.json()["category_label"] == "Sensitive complaint"
    assert "SECRET-MARKER" not in response.text
    assert "Water supply" not in response.text

    listed = await client.get("/v1/me/complaints", headers=bearer("me"))
    assert listed.json()["items"][0]["category_label"] == "Sensitive complaint"


async def test_confirm_dispute_reopens_escalates_and_replays(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    sessions.add("me", citizen)
    complaint_id = await add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-400001",
        status="resolved_pending_confirmation",
        filed_at=NOW - timedelta(days=1),
    )
    headers = post_headers("me", "confirm-key-1")
    body = {"fixed": False, "comment": "Still no water, call 9800000000"}

    first = await client.post("/v1/complaints/GRV-400001/confirm", json=body, headers=headers)
    assert first.status_code == 200
    assert first.json() == {"public_id": "GRV-400001", "new_status": "reopened", "escalated": True}

    replay = await client.post("/v1/complaints/GRV-400001/confirm", json=body, headers=headers)
    assert replay.status_code == 200 and replay.json() == first.json()

    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        assert complaint.status == "escalated" and complaint.reopened_count == 1
        assert complaint.closed_at is None
        feedback = await session.scalar(
            select(func.count()).select_from(Feedback).where(Feedback.complaint_id == complaint_id)
        )
        assert feedback == 1
        stored = await session.scalar(select(Feedback).where(Feedback.complaint_id == complaint_id))
        assert stored is not None and stored.confirmed_resolved == 0
        assert stored.comment == "Still no water, call [PHONE]"
        events = list(
            await session.scalars(
                select(ComplaintEvent)
                .where(ComplaintEvent.complaint_id == complaint_id)
                .order_by(ComplaintEvent.event_id)
            )
        )
        assert [e.to_status for e in events if e.action == "status_changed"] == [
            "reopened",
            "escalated",
        ]
        assert all("9800000000" not in str(e.detail_json) for e in events)
        assert any(e.action == "resolution_disputed" for e in events)


async def test_confirm_fixed_closes_and_settles_promise(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    sessions.add("me", citizen)
    complaint_id = await add_complaint(
        db, citizen_id=citizen, public_id="GRV-410001", status="resolved_pending_confirmation"
    )
    promise_id = await add_promise(db, complaint_id, "resolution", due_at=NOW + timedelta(days=1))

    response = await client.post(
        "/v1/complaints/GRV-410001/confirm",
        json={"fixed": True, "comment": "Fixed now"},
        headers=post_headers("me"),
    )
    assert response.status_code == 200
    assert response.json() == {
        "public_id": "GRV-410001",
        "new_status": "closed",
        "escalated": False,
    }

    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None and complaint.status == "closed"
        assert complaint.closed_at is not None
        promise = await session.get(Promise, promise_id)
        assert promise is not None and promise.status == "kept"
        assert complaint.reopened_count == 0

    # A closed complaint can be disputed within 14 days.
    late = await client.post(
        "/v1/complaints/GRV-410001/confirm",
        json={"fixed": False},
        headers=post_headers("me"),
    )
    assert late.status_code == 200
    assert late.json() == {
        "public_id": "GRV-410001",
        "new_status": "reopened",
        "escalated": True,
    }

    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        assert complaint.status == "escalated"
        assert complaint.closed_at is None
        assert complaint.reopened_count == 1
        events = list(
            await session.scalars(
                select(ComplaintEvent)
                .where(
                    ComplaintEvent.complaint_id == complaint_id,
                    ComplaintEvent.action == "status_changed",
                )
                .order_by(ComplaintEvent.event_id)
            )
        )
        assert [e.to_status for e in events] == ["closed", "reopened", "escalated"]

    again = await client.post(
        "/v1/complaints/GRV-410001/confirm",
        json={"fixed": True},
        headers=post_headers("me"),
    )
    assert again.status_code == 409


async def test_sensitive_complaint_dispute_reopens_and_escalates_never_closes(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    sessions.add("me", citizen)
    complaint_id = await add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-430001",
        status="resolved_pending_confirmation",
        sensitive=1,
    )

    response = await client.post(
        "/v1/complaints/GRV-430001/confirm",
        json={"fixed": False, "comment": "Not fixed yet"},
        headers=post_headers("me"),
    )
    assert response.status_code == 200
    assert response.json() == {
        "public_id": "GRV-430001",
        "new_status": "reopened",
        "escalated": True,
    }

    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        assert complaint.status == "escalated"
        assert complaint.sensitive == 1
        assert complaint.closed_at is None
        events = list(
            await session.scalars(
                select(ComplaintEvent)
                .where(
                    ComplaintEvent.complaint_id == complaint_id,
                    ComplaintEvent.action == "status_changed",
                )
                .order_by(ComplaintEvent.event_id)
            )
        )
        assert [(e.to_status, e.actor_type) for e in events] == [
            ("reopened", "citizen"),
            ("escalated", "system"),
        ]
        assert all(e.to_status != "closed" for e in events)

    # It cannot be quietly closed by confirming afterwards either.
    closed = await client.post(
        "/v1/complaints/GRV-430001/confirm",
        json={"fixed": True},
        headers=post_headers("me"),
    )
    assert closed.status_code == 409


async def test_unknown_public_id_is_not_found_for_every_citizen_endpoint(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    sessions.add("me", citizen)

    read = await client.get("/v1/complaints/GRV-000000", headers=bearer("me"))
    assert read.status_code == 404
    confirm = await client.post(
        "/v1/complaints/GRV-000000/confirm",
        json={"fixed": True},
        headers=post_headers("me"),
    )
    assert confirm.status_code == 404
    message = await client.post(
        "/v1/complaints/GRV-000000/messages",
        json={"note": "Any update?"},
        headers=post_headers("me"),
    )
    assert message.status_code == 404


async def test_non_owner_cannot_replay_the_owners_idempotency_key(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    owner = await add_citizen(db)
    other = await add_citizen(db)
    sessions.add("owner", owner)
    sessions.add("other", other)
    complaint_id = await add_complaint(
        db, citizen_id=owner, public_id="GRV-440001", status="resolved_pending_confirmation"
    )
    key = new_ulid()
    body = {"fixed": True}

    first = await client.post(
        "/v1/complaints/GRV-440001/confirm", json=body, headers=post_headers("owner", key)
    )
    assert first.status_code == 200

    replay = await client.post(
        "/v1/complaints/GRV-440001/confirm", json=body, headers=post_headers("other", key)
    )
    assert replay.status_code == 404

    # Same for messages on an open complaint.
    await add_complaint(db, citizen_id=owner, public_id="GRV-440002", status="in_progress")
    note_key = new_ulid()
    sent = await client.post(
        "/v1/complaints/GRV-440002/messages",
        json={"note": "Owner note"},
        headers=post_headers("owner", note_key),
    )
    assert sent.status_code == 200
    stolen = await client.post(
        "/v1/complaints/GRV-440002/messages",
        json={"note": "Owner note"},
        headers=post_headers("other", note_key),
    )
    assert stolen.status_code == 404

    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None and complaint.status == "closed"


async def test_confirm_rules_scope_and_validation(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    other = await add_citizen(db)
    sessions.add("me", citizen)
    sessions.add("other", other)
    sessions.add("staff", "S1", role="officer")

    await add_complaint(
        db, citizen_id=citizen, public_id="GRV-420001", status="resolved_pending_confirmation"
    )
    await add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-420002",
        status="closed",
        closed_at=NOW - timedelta(days=15),
        filed_at=NOW - timedelta(days=20),
    )
    await add_complaint(db, citizen_id=citizen, public_id="GRV-420003", status="in_progress")

    # Outside the 14 day reopen window.
    old = await client.post(
        "/v1/complaints/GRV-420002/confirm",
        json={"fixed": False},
        headers=post_headers("me"),
    )
    assert old.status_code == 409

    # Not in a confirmable status.
    wrong = await client.post(
        "/v1/complaints/GRV-420003/confirm",
        json={"fixed": False},
        headers=post_headers("me"),
    )
    assert wrong.status_code == 409

    # Missing key, extra fields, wrong type, non-owner, staff.
    no_key = await client.post(
        "/v1/complaints/GRV-420001/confirm", json={"fixed": True}, headers=bearer("me")
    )
    assert no_key.status_code == 422
    extra = await client.post(
        "/v1/complaints/GRV-420001/confirm",
        json={"fixed": True, "rating": 5},
        headers=post_headers("me"),
    )
    assert extra.status_code == 422
    bad_type = await client.post(
        "/v1/complaints/GRV-420001/confirm",
        json={"fixed": "yes"},
        headers=post_headers("me"),
    )
    assert bad_type.status_code == 422
    not_mine = await client.post(
        "/v1/complaints/GRV-420001/confirm",
        json={"fixed": True},
        headers=post_headers("other"),
    )
    assert not_mine.status_code == 404
    staff = await client.post(
        "/v1/complaints/GRV-420001/confirm",
        json={"fixed": True},
        headers=post_headers("staff"),
    )
    assert staff.status_code == 403

    # Same key with a different body is a conflict.
    used = post_headers("me", "confirm-body-check")
    ok = await client.post("/v1/complaints/GRV-420001/confirm", json={"fixed": True}, headers=used)
    assert ok.status_code == 200
    changed = await client.post(
        "/v1/complaints/GRV-420001/confirm", json={"fixed": False}, headers=used
    )
    assert changed.status_code == 409


async def test_message_adds_info_masks_and_moves_awaiting_info(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    other = await add_citizen(db)
    sessions.add("me", citizen)
    sessions.add("other", other)
    sessions.add("staff", "S1", role="officer")
    complaint_id = await add_complaint(
        db, citizen_id=citizen, public_id="GRV-500001", status="awaiting_info"
    )
    closed_id = await add_complaint(db, citizen_id=citizen, public_id="GRV-500002", status="closed")

    headers = post_headers("me", "message-key-1")
    body = {"note": "The pipe is near House no 12, phone 9800000000"}
    first = await client.post("/v1/complaints/GRV-500001/messages", json=body, headers=headers)
    assert first.status_code == 200
    result = first.json()
    assert result["public_id"] == "GRV-500001"
    assert result["status"] == "in_progress"
    assert isinstance(result["event_id"], int)

    replay = await client.post("/v1/complaints/GRV-500001/messages", json=body, headers=headers)
    assert replay.status_code == 200 and replay.json() == result

    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None and complaint.status == "in_progress"
        rows = list(
            await session.scalars(
                select(ComplaintEvent).where(
                    ComplaintEvent.complaint_id == complaint_id,
                    ComplaintEvent.action == "citizen_message",
                )
            )
        )
        assert len(rows) == 1
        assert rows[0].event_id == result["event_id"]
        assert rows[0].reason == "The pipe is near House no [HOUSE], phone [PHONE]"

    # Closed complaint, non-owner, staff, empty and too long notes.
    closed = await client.post(
        "/v1/complaints/GRV-500002/messages",
        json={"note": "More info"},
        headers=post_headers("me"),
    )
    assert closed.status_code == 409
    not_mine = await client.post(
        "/v1/complaints/GRV-500001/messages",
        json={"note": "More info"},
        headers=post_headers("other"),
    )
    assert not_mine.status_code == 404
    staff = await client.post(
        "/v1/complaints/GRV-500001/messages",
        json={"note": "More info"},
        headers=post_headers("staff"),
    )
    assert staff.status_code == 403
    empty = await client.post(
        "/v1/complaints/GRV-500001/messages",
        json={"note": "   "},
        headers=post_headers("me"),
    )
    assert empty.status_code == 422
    too_long = await client.post(
        "/v1/complaints/GRV-500001/messages",
        json={"note": "x" * 1501},
        headers=post_headers("me"),
    )
    assert too_long.status_code == 422
    extra = await client.post(
        "/v1/complaints/GRV-500001/messages",
        json={"note": "ok", "attachment_ids": ["a1"]},
        headers=post_headers("me"),
    )
    assert extra.status_code == 422

    async with db() as session:
        assert (await session.get(Complaint, closed_id)) is not None
        count = await session.scalar(
            select(func.count())
            .select_from(ComplaintEvent)
            .where(
                ComplaintEvent.complaint_id == complaint_id,
                ComplaintEvent.action == "citizen_message",
            )
        )
        assert count == 1


async def test_admin_guard_audit_writes_system_chain(db: Sessions) -> None:
    from app.auth.admin_guard import audit

    invitation_id = new_ulid()
    async with db() as session:
        await audit(
            session,
            "staff_invited",
            "ADMIN",
            "T-ADMIN",
            invitation_id=invitation_id,
            role="officer",
        )
        await session.commit()
    async with db() as session:
        event = await session.scalar(
            select(ComplaintEvent).where(
                ComplaintEvent.complaint_id.is_(None), ComplaintEvent.action == "staff_invited"
            )
        )
    assert event is not None
    assert event.actor_type == "admin" and event.actor_id == "T-ADMIN"
    assert event.detail_json == {"invitation_id": invitation_id, "role": "officer"}


async def test_main_wires_complaints_routes(auth_settings: Settings) -> None:
    settings = auth_settings.model_copy(
        update={
            "api_base_url": "http://localhost:8000",
            "database_url": SecretStr("postgresql+asyncpg://civic:civic@127.0.0.1:1/civic"),
            "redis_broker_url": SecretStr("redis://127.0.0.1:1/0"),
            "redis_cache_url": SecretStr("redis://127.0.0.1:1/1"),
            "cookie_domain": "localhost",
            "cors_origins": ["https://app.civic.test"],
            "sms_adapter": "noop",
            "smtp_url": SecretStr("smtp://127.0.0.1:1"),
            "smtp_from_email": "no-reply@civic.test",
        }
    )
    paths = create_app(settings).openapi()["paths"]
    assert "/v1/me/complaints" in paths
    assert "/v1/complaints/{public_id}" in paths
    assert "/v1/complaints/{public_id}/confirm" in paths
    assert "/v1/complaints/{public_id}/messages" in paths
    assert "/v1/staff/complaints/{complaint_id}/transition" in paths
