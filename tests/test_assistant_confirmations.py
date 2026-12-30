"""Assistant write tools and pending confirmations (Phase 5 Slice B)."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import assistant as assistant_api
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
    Complaint,
    Conversation,
    Department,
    IntakeSession,
    Outbox,
    PendingConfirmation,
    ToolCall,
)
from app.domain.assistant.confirmations import (
    args_hash_of,
    create_confirmation,
    decide_confirmation,
    list_confirmations,
    render_summary,
)
from app.domain.assistant.state import ConversationState
from app.domain.assistant.tools.registry import (
    ToolContext,
    ToolErrorCode,
    execute_tool,
    reset_rate_limits,
)
from app.domain.assistant.tools.write_tools import (
    ADD_COMPLAINT_INFO,
    CONFIRM_RESOLUTION,
    ESCALATE_TO_HUMAN,
    SUBMIT_COMPLAINT,
    UPDATE_PREFERENCES,
)
from app.llm.budgets import reset_budget_memory
from app.llm.degraded import reset_degraded_memory
from app.llm.providers.fake import configure_fake, reset_fake
from app.llm.types import ProviderResponse

Sessions = async_sessionmaker[AsyncSession]


# --------------------------------------------------------------------------- helpers


def _principal(subject_id: str, role: str = "citizen") -> Principal:
    return Principal(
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


def _ctx(
    principal: Principal, *, confirmation_id: str | None = None, settings: Settings
) -> ToolContext:
    return ToolContext(
        principal=principal,
        conversation_id="conv-1",
        turn_id="turn-1",
        language="en",
        turn_deadline=time.monotonic() + 25,
        trace_id="trace-1",
        confirmation_id=confirmation_id,
        settings=settings,
    )


async def _add_citizen(db: Sessions, language: str = "en") -> str:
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


async def _add_category(db: Sessions, *, sensitive: int = 0) -> tuple[str, str]:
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
                sensitive=sensitive,
            )
        )
        await session.commit()
    return category_id, department_id


async def _add_complaint(
    db: Sessions,
    *,
    citizen_id: str,
    public_id: str,
    category_id: str,
    department_id: str,
    status: str = "submitted",
    sensitive: int = 0,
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
                text_masked="raw complaint text",
                status=status,
                status_changed_at=datetime.now(UTC),
                category_id=category_id,
                department_id=department_id,
                filed_at=datetime.now(UTC),
                sensitive=sensitive,
                discreet_messages=1,
            )
        )
        await session.commit()
    return complaint_id


async def _add_conversation(db: Sessions, citizen_id: str) -> str:
    conversation_id = new_ulid()
    async with db() as session:
        session.add(
            Conversation(
                id=conversation_id,
                subject_id=citizen_id,
                state=ConversationState.OPEN.value,
                language="en",
                summary_turn_count=0,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        await session.commit()
    return conversation_id


async def _add_intake_draft(
    db: Sessions, citizen_id: str, settings: Settings, *, description: str = "No water for 3 days"
) -> str:
    session_id = new_ulid()
    cipher = FieldCipher.from_settings(settings)
    encrypted = cipher.encrypt(description, f"intake_sessions.description:{session_id}")
    async with db() as session:
        session.add(
            IntakeSession(
                session_id=session_id,
                citizen_id=citizen_id,
                language="en",
                filed_for_other=0,
                description_enc=encrypted.blob,
                description_key_id=encrypted.key_id,
                draft_json={"taluka": "Pune", "locality": "Kothrud"},
                status="open",
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        )
        await session.commit()
    return session_id


async def _make_confirmation(
    db: Sessions,
    settings: Settings,
    *,
    conversation_id: str,
    user_id: str,
    tool_name: str,
    args: dict[str, Any],
    language: str = "en",
) -> str:
    from app.domain.assistant.tools.registry import get_tool

    validated = get_tool(tool_name).input_model.model_validate(args).model_dump(mode="json")
    async with db() as session:
        row = await create_confirmation(
            session,
            FieldCipher.from_settings(settings),
            conversation_id=conversation_id,
            user_id=user_id,
            tool_name=tool_name,
            args=validated,
            language=language,
        )
        await session.commit()
        return row.confirmation_id


@pytest.fixture(autouse=True)
def _reset_state() -> Iterator[None]:
    reset_fake()
    reset_degraded_memory()
    reset_budget_memory()
    reset_rate_limits()
    yield
    reset_fake()
    reset_degraded_memory()
    reset_budget_memory()
    reset_rate_limits()


# --------------------------------------------------------------------------- confirmations domain


async def test_create_and_single_use_confirm(db: Sessions, auth_settings: Settings) -> None:
    citizen = await _add_citizen(db)
    conversation_id = await _add_conversation(db, citizen)
    async with db() as session:
        row = await create_confirmation(
            session,
            FieldCipher.from_settings(auth_settings),
            conversation_id=conversation_id,
            user_id=citizen,
            tool_name="update_preferences",
            args={"language": "mr"},
            language="en",
        )
        await session.commit()
        confirmation_id = row.confirmation_id
        assert row.args_hash == args_hash_of({"language": "mr"})
        assert row.summary_text == render_summary("update_preferences", {"language": "mr"}, "en")
        assert row.status == "pending"
        conversation = await session.get(Conversation, conversation_id)
        assert conversation is not None
        assert conversation.state == ConversationState.AWAITING_CONFIRMATION.value

    async with db() as session:
        row, args = await decide_confirmation(
            session,
            FieldCipher.from_settings(auth_settings),
            confirmation_id,
            user_id=citizen,
            decision="confirmed",
        )
        await session.commit()
        assert args == {"language": "mr"}
        assert row.status == "pending"  # consumption happens when the write runs

    # Mark consumed and confirm a second decision is rejected.
    async with db() as session:
        from app.domain.assistant.confirmations import consume_confirmation

        await consume_confirmation(session, confirmation_id)
        await session.commit()

    async with db() as session:
        with pytest.raises(AppError) as error:
            await decide_confirmation(
                session,
                FieldCipher.from_settings(auth_settings),
                confirmation_id,
                user_id=citizen,
                decision="confirmed",
            )
        assert error.value.code == ErrorCode.CONFLICT


async def test_args_hash_mismatch_is_rejected(db: Sessions, auth_settings: Settings) -> None:
    citizen = await _add_citizen(db)
    conversation_id = await _add_conversation(db, citizen)
    confirmation_id = await _make_confirmation(
        db,
        auth_settings,
        conversation_id=conversation_id,
        user_id=citizen,
        tool_name="update_preferences",
        args={"language": "mr"},
    )
    # Execute the tool with different args but the same confirmation id.
    envelope, _ = await execute_tool(
        UPDATE_PREFERENCES,
        {"language": "hi"},
        _ctx(_principal(citizen), confirmation_id=confirmation_id, settings=auth_settings),
        session_factory=db,
    )
    assert not envelope.ok
    assert envelope.error.code == ToolErrorCode.CONFIRMATION_REQUIRED

    async with db() as session:
        row = await session.get(PendingConfirmation, confirmation_id)
        assert row is not None
        assert row.status == "pending"  # never consumed by a mismatched call


async def test_expired_confirmation_cannot_be_confirmed(
    db: Sessions, auth_settings: Settings
) -> None:
    citizen = await _add_citizen(db)
    conversation_id = await _add_conversation(db, citizen)
    past = datetime.now(UTC) - timedelta(minutes=15)
    async with db() as session:
        row = await create_confirmation(
            session,
            FieldCipher.from_settings(auth_settings),
            conversation_id=conversation_id,
            user_id=citizen,
            tool_name="update_preferences",
            args={"language": "mr"},
            language="en",
            now=past,
        )
        await session.commit()
        confirmation_id = row.confirmation_id

    async with db() as session:
        pending = await list_confirmations(
            session, conversation_id=conversation_id, user_id=citizen
        )
        await session.commit()
        assert pending == []
        expired = await session.get(PendingConfirmation, confirmation_id)
        assert expired is not None
        assert expired.status == "expired"
        conversation = await session.get(Conversation, conversation_id)
        assert conversation is not None
        assert conversation.state == ConversationState.OPEN.value

    async with db() as session:
        with pytest.raises(AppError) as error:
            await decide_confirmation(
                session,
                FieldCipher.from_settings(auth_settings),
                confirmation_id,
                user_id=citizen,
                decision="confirmed",
            )
        assert error.value.code == ErrorCode.CONFLICT


async def test_confirmation_owner_only(db: Sessions, auth_settings: Settings) -> None:
    owner = await _add_citizen(db)
    other = await _add_citizen(db)
    conversation_id = await _add_conversation(db, owner)
    confirmation_id = await _make_confirmation(
        db,
        auth_settings,
        conversation_id=conversation_id,
        user_id=owner,
        tool_name="update_preferences",
        args={"language": "mr"},
    )
    async with db() as session:
        with pytest.raises(AppError) as error:
            await decide_confirmation(
                session,
                FieldCipher.from_settings(auth_settings),
                confirmation_id,
                user_id=other,
                decision="confirmed",
            )
        assert error.value.code == ErrorCode.NOT_FOUND


async def test_args_are_encrypted_and_never_plaintext(
    db: Sessions, auth_settings: Settings
) -> None:
    citizen = await _add_citizen(db)
    conversation_id = await _add_conversation(db, citizen)
    secret = "call me on +91 98765 43210 and my name is Ramesh"
    confirmation_id = await _make_confirmation(
        db,
        auth_settings,
        conversation_id=conversation_id,
        user_id=citizen,
        tool_name="escalate_to_human",
        args={"conversation_id": conversation_id, "reason": "other", "note": secret},
    )
    async with db() as session:
        row = await session.get(PendingConfirmation, confirmation_id)
        assert row is not None
        blob = row.args_enc
        assert secret.encode() not in blob
        assert b"98765" not in blob
        assert b"Ramesh" not in blob


# --------------------------------------------------------------------------- write tools


async def test_update_preferences_happy_and_sensitive_stays_discreet(
    db: Sessions, auth_settings: Settings
) -> None:
    citizen = await _add_citizen(db)
    conversation_id = await _add_conversation(db, citizen)
    category_id, department_id = await _add_category(db, sensitive=1)
    complaint_id = await _add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-600001",
        category_id=category_id,
        department_id=department_id,
        sensitive=1,
    )
    confirmation_id = await _make_confirmation(
        db,
        auth_settings,
        conversation_id=conversation_id,
        user_id=citizen,
        tool_name="update_preferences",
        args={"language": "mr", "discreet_messages": False},
    )
    envelope, _ = await execute_tool(
        UPDATE_PREFERENCES,
        {"language": "mr", "discreet_messages": False},
        _ctx(_principal(citizen), confirmation_id=confirmation_id, settings=auth_settings),
        session_factory=db,
    )
    assert envelope.ok, envelope
    assert envelope.data["language"] == "mr"
    assert envelope.data["discreet_messages"] is False
    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        assert complaint.discreet_messages == 1  # sensitive stays discreet


async def test_add_complaint_info_owner_only_and_moves_status(
    db: Sessions, auth_settings: Settings
) -> None:
    owner = await _add_citizen(db)
    other = await _add_citizen(db)
    category_id, department_id = await _add_category(db)
    complaint_id = await _add_complaint(
        db,
        citizen_id=owner,
        public_id="GRV-600002",
        category_id=category_id,
        department_id=department_id,
        status="awaiting_info",
    )
    conversation_id = await _add_conversation(db, owner)
    args = {"public_id": "GRV-600002", "note": "The leak is bigger now"}
    confirmation_id = await _make_confirmation(
        db,
        auth_settings,
        conversation_id=conversation_id,
        user_id=owner,
        tool_name="add_complaint_info",
        args=args,
    )
    envelope, _ = await execute_tool(
        ADD_COMPLAINT_INFO,
        args,
        _ctx(_principal(owner), confirmation_id=confirmation_id, settings=auth_settings),
        session_factory=db,
    )
    assert envelope.ok, envelope
    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        assert complaint.status == "in_progress"

    # Non-owner gets NOT_FOUND.
    other_confirmation = await _make_confirmation(
        db,
        auth_settings,
        conversation_id=await _add_conversation(db, other),
        user_id=other,
        tool_name="add_complaint_info",
        args=args,
    )
    envelope, _ = await execute_tool(
        ADD_COMPLAINT_INFO,
        args,
        _ctx(_principal(other), confirmation_id=other_confirmation, settings=auth_settings),
        session_factory=db,
    )
    assert not envelope.ok
    assert envelope.error.code == ToolErrorCode.NOT_FOUND


async def test_confirm_resolution_close_and_dispute(db: Sessions, auth_settings: Settings) -> None:
    citizen = await _add_citizen(db)
    category_id, department_id = await _add_category(db)
    complaint_id = await _add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-600003",
        category_id=category_id,
        department_id=department_id,
        status="resolved_pending_confirmation",
    )
    conversation_id = await _add_conversation(db, citizen)
    close_args = {"public_id": "GRV-600003", "fixed": True}
    confirmation_id = await _make_confirmation(
        db,
        auth_settings,
        conversation_id=conversation_id,
        user_id=citizen,
        tool_name="confirm_resolution",
        args=close_args,
    )
    envelope, _ = await execute_tool(
        CONFIRM_RESOLUTION,
        close_args,
        _ctx(_principal(citizen), confirmation_id=confirmation_id, settings=auth_settings),
        session_factory=db,
    )
    assert envelope.ok, envelope
    assert envelope.data["new_status"] == "closed"
    assert envelope.data["escalated"] is False

    # Dispute: closed -> reopened + escalated.
    dispute_args = {"public_id": "GRV-600003", "fixed": False}
    dispute_confirmation = await _make_confirmation(
        db,
        auth_settings,
        conversation_id=conversation_id,
        user_id=citizen,
        tool_name="confirm_resolution",
        args=dispute_args,
    )
    envelope, _ = await execute_tool(
        CONFIRM_RESOLUTION,
        dispute_args,
        _ctx(_principal(citizen), confirmation_id=dispute_confirmation, settings=auth_settings),
        session_factory=db,
    )
    assert envelope.ok, envelope
    assert envelope.data["new_status"] == "reopened"
    assert envelope.data["escalated"] is True
    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        assert complaint.status == "escalated"


async def test_confirm_resolution_wrong_status_conflict(
    db: Sessions, auth_settings: Settings
) -> None:
    citizen = await _add_citizen(db)
    category_id, department_id = await _add_category(db)
    await _add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-600004",
        category_id=category_id,
        department_id=department_id,
        status="in_progress",
    )
    conversation_id = await _add_conversation(db, citizen)
    args = {"public_id": "GRV-600004", "fixed": True}
    confirmation_id = await _make_confirmation(
        db,
        auth_settings,
        conversation_id=conversation_id,
        user_id=citizen,
        tool_name="confirm_resolution",
        args=args,
    )
    envelope, _ = await execute_tool(
        CONFIRM_RESOLUTION,
        args,
        _ctx(_principal(citizen), confirmation_id=confirmation_id, settings=auth_settings),
        session_factory=db,
    )
    assert not envelope.ok
    assert envelope.error.code == ToolErrorCode.CONFLICT


async def test_submit_complaint_happy_path(db: Sessions, auth_settings: Settings) -> None:
    citizen = await _add_citizen(db)
    conversation_id = await _add_conversation(db, citizen)
    session_id = await _add_intake_draft(db, citizen, auth_settings)
    args = {"session_id": session_id, "consent_confirmed": False}
    confirmation_id = await _make_confirmation(
        db,
        auth_settings,
        conversation_id=conversation_id,
        user_id=citizen,
        tool_name="submit_complaint",
        args=args,
    )
    envelope, _ = await execute_tool(
        SUBMIT_COMPLAINT,
        args,
        _ctx(_principal(citizen), confirmation_id=confirmation_id, settings=auth_settings),
        session_factory=db,
    )
    assert envelope.ok, envelope
    assert envelope.data["public_id"].startswith("GRV-")
    assert envelope.data["notification_queued"] is True


async def test_submit_complaint_rate_limit(db: Sessions, auth_settings: Settings) -> None:
    citizen = await _add_citizen(db)
    conversation_id = await _add_conversation(db, citizen)
    # Missing sessions fail with NOT_FOUND but still count toward the rate limit.
    for attempt in range(5):
        args = {"session_id": f"missing-{attempt}"}
        confirmation_id = await _make_confirmation(
            db,
            auth_settings,
            conversation_id=conversation_id,
            user_id=citizen,
            tool_name="submit_complaint",
            args=args,
        )
        envelope, _ = await execute_tool(
            SUBMIT_COMPLAINT,
            args,
            _ctx(_principal(citizen), confirmation_id=confirmation_id, settings=auth_settings),
            session_factory=db,
        )
        assert not envelope.ok
        assert envelope.error.code == ToolErrorCode.NOT_FOUND
    args = {"session_id": "sixth"}
    confirmation_id = await _make_confirmation(
        db,
        auth_settings,
        conversation_id=conversation_id,
        user_id=citizen,
        tool_name="submit_complaint",
        args=args,
    )
    envelope, _ = await execute_tool(
        SUBMIT_COMPLAINT,
        args,
        _ctx(_principal(citizen), confirmation_id=confirmation_id, settings=auth_settings),
        session_factory=db,
    )
    assert not envelope.ok
    assert envelope.error.code == ToolErrorCode.RATE_LIMITED


async def test_escalate_to_human_crisis_priority_and_state(
    db: Sessions, auth_settings: Settings
) -> None:
    citizen = await _add_citizen(db)
    conversation_id = await _add_conversation(db, citizen)
    args = {"conversation_id": conversation_id, "reason": "crisis", "note": "urgent"}
    envelope, _ = await execute_tool(
        ESCALATE_TO_HUMAN,
        args,
        _ctx(_principal(citizen), settings=auth_settings),
        session_factory=db,
    )
    assert envelope.ok, envelope
    assert envelope.data["handoff_status"] == ConversationState.HANDED_OFF.value
    async with db() as session:
        conversation = await session.get(Conversation, conversation_id)
        assert conversation is not None
        assert conversation.state == ConversationState.HANDED_OFF.value
        rows = [
            row
            for row in await session.scalars(select(Outbox))
            if row.payload.get("conversation_id") == conversation_id
        ]
        assert len(rows) == 1
        assert rows[0].payload["priority"] == "critical"


# --------------------------------------------------------------------------- chat staging + API


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(self, token: str, subject_id: str, role: str = "citizen") -> None:
        self.principals[token] = _principal(subject_id, role)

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
    settings = auth_settings.model_copy(update={"llm_provider_order": ["fake"]})
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(assistant_api.router)
    app.state.session_factory = db
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=RateLimiter(auth_redis),  # type: ignore[arg-type]
        settings=settings,
    )

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with db() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


def _bearer(token: str, key: str | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": key or new_ulid()}


async def test_chat_proposes_write_and_confirm_executes_once(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await _add_citizen(db)
    sessions.add("me", citizen)

    def generate(request: Any) -> ProviderResponse:
        title = (request.response_schema or {}).get("title")
        if title == "AssistantPlan":
            return ProviderResponse(
                text=json.dumps(
                    {
                        "reply": "Do you want me to update your language?",
                        "tool_calls": [
                            {
                                "name": "update_preferences",
                                "arguments": {"language": "mr"},
                            }
                        ],
                    }
                )
            )
        return ProviderResponse(text=json.dumps({"reply": "Please confirm."}))

    configure_fake(generate=generate)
    chat = await client.post(
        "/v1/assistant/chat",
        json={"message": "please change my language"},
        headers=_bearer("me"),
    )
    assert chat.status_code == 200, chat.text
    body = chat.json()
    assert body["confirmation_id"]
    assert body["summary_text"]
    assert body["state"] == ConversationState.AWAITING_CONFIRMATION.value
    confirmation_id = body["confirmation_id"]

    # Nothing executed yet: preferences unchanged.
    async with db() as session:
        citizen_row = await session.get(Citizen, citizen)
        assert citizen_row is not None
        assert citizen_row.preferred_language == "en"

    key = new_ulid()
    confirmed = await client.post(
        f"/v1/assistant/confirmations/{confirmation_id}/confirm",
        headers=_bearer("me", key),
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["result"]["language"] == "mr"

    async with db() as session:
        citizen_row = await session.get(Citizen, citizen)
        assert citizen_row is not None
        assert citizen_row.preferred_language == "mr"

    # Idempotent replay returns the stored response.
    replay = await client.post(
        f"/v1/assistant/confirmations/{confirmation_id}/confirm",
        headers=_bearer("me", key),
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == confirmed.json()

    # A fresh key is rejected (single use).
    again = await client.post(
        f"/v1/assistant/confirmations/{confirmation_id}/confirm",
        headers=_bearer("me"),
    )
    assert again.status_code == 409


async def test_cancel_confirmation_never_executes(
    client: AsyncClient,
    db: Sessions,
    sessions: FakeSessions,
    auth_settings: Settings,
) -> None:
    citizen = await _add_citizen(db)
    sessions.add("me", citizen)
    conversation_id = await _add_conversation(db, citizen)
    confirmation_id = await _make_confirmation(
        db,
        auth_settings,
        conversation_id=conversation_id,
        user_id=citizen,
        tool_name="update_preferences",
        args={"language": "mr"},
    )
    cancelled = await client.post(
        f"/v1/assistant/confirmations/{confirmation_id}/cancel",
        headers=_bearer("me"),
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    async with db() as session:
        citizen_row = await session.get(Citizen, citizen)
        assert citizen_row is not None
        assert citizen_row.preferred_language == "en"


async def test_confirmation_endpoint_is_owner_only(
    client: AsyncClient,
    db: Sessions,
    sessions: FakeSessions,
    auth_settings: Settings,
) -> None:
    owner = await _add_citizen(db)
    other = await _add_citizen(db)
    sessions.add("me", owner)
    sessions.add("other", other)
    conversation_id = await _add_conversation(db, owner)
    confirmation_id = await _make_confirmation(
        db,
        auth_settings,
        conversation_id=conversation_id,
        user_id=owner,
        tool_name="update_preferences",
        args={"language": "mr"},
    )
    denied = await client.post(
        f"/v1/assistant/confirmations/{confirmation_id}/confirm",
        headers=_bearer("other"),
    )
    assert denied.status_code == 404


async def test_masked_args_never_stored_plaintext_in_tool_calls(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await _add_citizen(db)
    sessions.add("me", citizen)
    raw = "please call me on +91 98765 43210"
    configure_fake(
        generate=lambda request: ProviderResponse(
            text=json.dumps(
                {
                    "reply": "Update preferences?",
                    "tool_calls": [{"name": "update_preferences", "arguments": {"language": "hi"}}],
                }
            )
        )
    )
    response = await client.post("/v1/assistant/chat", json={"message": raw}, headers=_bearer("me"))
    assert response.status_code == 200, response.text
    async with db() as session:
        calls = list(await session.scalars(select(ToolCall)))
        assert len(calls) == 1
        assert "98765" not in json.dumps(calls[0].args_masked)
