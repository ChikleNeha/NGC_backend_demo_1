"""Assistant conversation core (Phase 5 Slice A)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import assistant as assistant_api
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
    Conversation,
    ConversationTurn,
    Department,
    ToolCall,
)
from app.domain.assistant import chat as assistant_chat
from app.domain.assistant.chat import PlannedToolCall, _execute_planned
from app.domain.assistant.context_builder import (
    SECTION_ORDER,
    ContextBudgetExceeded,
    EvidenceChunk,
    TurnRecord,
    build_context,
)
from app.domain.assistant.messages import catalog_message
from app.domain.assistant.state import (
    ConversationState,
    InvalidTransition,
    assistant_is_silent,
    can_transition,
    close_if_idle,
    confirmation_expired,
    transition,
)
from app.domain.assistant.tools.read_tools import (
    GET_POLICY_INFO,
    LIST_MY_COMPLAINTS,
    LOOKUP_COMPLAINT,
)
from app.domain.assistant.tools.registry import (
    RateLimitPolicy,
    RetryPolicy,
    ToolContext,
    ToolError,
    ToolErrorCode,
    ToolFailure,
    ToolRegistry,
    ToolSpec,
    execute_tool,
    reset_rate_limits,
)
from app.llm.budgets import reset_budget_memory
from app.llm.degraded import reset_degraded_memory
from app.llm.providers.fake import configure_fake, reset_fake
from app.llm.types import ProviderResponse

Sessions = async_sessionmaker[AsyncSession]


# --------------------------------------------------------------------------- helpers


class _DummySession:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _dummy_factory() -> _DummySession:
    return _DummySession()


def _principal(
    subject_id: str, role: str = "citizen", departments: tuple[str, ...] = ()
) -> Principal:
    return Principal(
        session_id=new_ulid(),
        subject_type="citizen" if role == "citizen" else "staff",
        subject_id=subject_id,
        role=role,
        department_ids=departments,
        remember=False,
        device_hash=None,
        step_up_at=None,
        transport="bearer",
    )


def _tool_ctx(principal: Principal | None = None, **overrides: Any) -> ToolContext:
    return ToolContext(
        principal=principal or _principal("citizen-1"),
        conversation_id=overrides.get("conversation_id", "conv-1"),
        turn_id=overrides.get("turn_id", "turn-1"),
        language=overrides.get("language", "en"),
        turn_deadline=time.monotonic() + 25,
        trace_id="trace-1",
    )


class _EchoIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: int


class _EchoOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    echoed: int


def _echo_spec(name: str, *, authorize: Any = None) -> ToolSpec:
    async def handler(session: Any, ctx: ToolContext, args: BaseModel) -> BaseModel:
        assert isinstance(args, _EchoIn)
        return _EchoOut(echoed=args.value)

    return ToolSpec(
        name=name,
        version="v1",
        description="echo",
        input_model=_EchoIn,
        output_model=_EchoOut,
        permissions=("citizen",),
        side_effects=False,
        confirmation_mode="none",
        timeout_ms=1000,
        retry=RetryPolicy(max_retries=0, base_delay_ms=0),
        rate_limit=RateLimitPolicy(max_calls=1000),
        cache="none",
        handler=handler,
        authorize=authorize,
    )


# --------------------------------------------------------------------------- context builder


def test_context_builder_uses_fixed_section_order() -> None:
    ctx = build_context(
        language="mr",
        role="citizen",
        current_message="where is my complaint",
        turns=[TurnRecord(role="user", text_masked="hi")],
        summary="summary",
        tool_specs=[LOOKUP_COMPLAINT, LIST_MY_COMPLAINTS, GET_POLICY_INFO],
        facts={"a": 1},
        evidence=[EvidenceChunk(text="chunk", source_id="src-1", rank=0)],
    )
    assert [section.name for section in ctx.sections] == list(SECTION_ORDER)
    # System prompt -> digest -> tool specs -> summary are concatenated in order.
    system = ctx.system
    prompts = {section.name: section.text for section in ctx.sections}
    assert system.index(prompts["system"]) < system.index(prompts["policy_digest"])
    assert system.index(prompts["policy_digest"]) < system.index(prompts["tool_specs"])
    assert system.endswith(prompts["summary"])
    # Reply language instruction is present.
    assert "Marathi" in prompts["policy_digest"]
    # Current message is wrapped in untrusted delimiters.
    assert "<<<UNTRUSTED_DATA>>>" in prompts["current_message"]
    # Tool specs are filtered by role: staff-only tools (none here) are excluded.
    assert "lookup_complaint" in prompts["tool_specs"]


def test_context_builder_truncation_drops_oldest_turns_then_lowest_chunks() -> None:
    turns = [
        TurnRecord(
            role="user" if i % 2 == 0 else "assistant", text_masked=f"turn-{i} " + "x" * 1000
        )
        for i in range(10)
    ]
    chunks = [
        EvidenceChunk(text="chunk " + "y" * 1300, source_id=f"src-{rank}", rank=rank)
        for rank in range(8)
    ]
    ctx = build_context(
        language="en",
        role="citizen",
        current_message="hello",
        turns=turns,
        tool_specs=[LOOKUP_COMPLAINT],
        evidence=chunks,
    )
    # Oldest turns were dropped; the newest kept.
    assert ctx.dropped_turns > 0
    kept_text = [turn.text_masked for turn in ctx.kept_turns]
    assert turns[-1].text_masked in kept_text
    assert turns[0].text_masked not in kept_text
    assert len(ctx.kept_turns) < 10
    # Lowest-ranked chunks dropped, top-5 limit respected.
    assert len(ctx.kept_chunks) <= 5
    assert ctx.dropped_chunks > 0
    assert all(chunk.rank < 5 for chunk in ctx.kept_chunks)
    # Mandatory sections survive.
    assert ctx.section("system").text
    assert ctx.section("tool_specs").text
    assert ctx.section("current_message").text


def test_context_builder_raises_when_current_message_does_not_fit() -> None:
    with pytest.raises(ContextBudgetExceeded):
        build_context(
            language="en",
            role="citizen",
            current_message="z" * 40000,
            total_budget=100,
        )


# --------------------------------------------------------------------------- state machine


def test_conversation_state_transitions() -> None:
    assert can_transition("open", "awaiting_clarification")
    assert can_transition("open", "handed_off")
    assert can_transition("handed_off", "closed")
    assert not can_transition("handed_off", "open")
    assert not can_transition("closed", "open")
    assert not can_transition("open", "bogus")

    now = datetime.now(UTC)
    convo = Conversation(
        id="c1",
        subject_id="cit-1",
        state="open",
        language="en",
        summary_turn_count=0,
        created_at=now,
        updated_at=now,
    )
    transition(convo, "handed_off", now)
    assert convo.state == ConversationState.HANDED_OFF.value
    assert assistant_is_silent(convo.state)
    with pytest.raises(InvalidTransition):
        transition(convo, "open", now)
    transition(convo, "closed", now)
    assert convo.closed_at == now


def test_idle_close_and_confirmation_expiry() -> None:
    now = datetime.now(UTC)
    convo = Conversation(
        id="c2",
        subject_id="cit-1",
        state="awaiting_confirmation",
        language="en",
        summary_turn_count=0,
        created_at=now,
        updated_at=now - timedelta(hours=25),
    )
    assert close_if_idle(convo, now) is True
    assert convo.state == ConversationState.CLOSED.value
    assert convo.closed_at == now

    fresh = Conversation(
        id="c3",
        subject_id="cit-1",
        state="open",
        language="en",
        summary_turn_count=0,
        created_at=now,
        updated_at=now - timedelta(hours=23),
    )
    assert close_if_idle(fresh, now) is False

    assert confirmation_expired(now - timedelta(minutes=11), now) is True
    assert confirmation_expired(now - timedelta(minutes=9), now) is False


# --------------------------------------------------------------------------- tool wrapper


async def test_tool_wrapper_authorizes_before_validating() -> None:
    async def deny(session: Any, ctx: ToolContext, raw: Any) -> None:
        raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)

    spec = _echo_spec("test_auth_first", authorize=deny)
    # Input is invalid (missing required field), but authorization runs first.
    envelope, record = await execute_tool(spec, {}, _tool_ctx(), session_factory=_dummy_factory)
    assert not envelope.ok
    # FORBIDDEN is mapped to NOT_FOUND for reads so existence is not leaked.
    assert envelope.error.code == ToolErrorCode.NOT_FOUND
    assert record.status == "error"


async def test_tool_wrapper_validates_after_authorization() -> None:
    async def allow(session: Any, ctx: ToolContext, raw: Any) -> None:
        return None

    spec = _echo_spec("test_validate_second", authorize=allow)
    envelope, _ = await execute_tool(spec, {}, _tool_ctx(), session_factory=_dummy_factory)
    assert not envelope.ok
    assert envelope.error.code == ToolErrorCode.VALIDATION_ERROR

    # Extra fields are forbidden.
    envelope, _ = await execute_tool(
        spec, {"value": 1, "extra": 2}, _tool_ctx(), session_factory=_dummy_factory
    )
    assert isinstance(envelope, ToolFailure)
    assert envelope.error.code == ToolErrorCode.VALIDATION_ERROR

    envelope, record = await execute_tool(
        spec, {"value": 7}, _tool_ctx(), session_factory=_dummy_factory
    )
    assert envelope.ok and envelope.data == {"echoed": 7}
    assert record.status == "ok"


async def test_tool_output_is_cut_to_16kb() -> None:
    class _BigOut(BaseModel):
        model_config = ConfigDict(extra="forbid")
        text: str

    class _BigIn(BaseModel):
        model_config = ConfigDict(extra="forbid")

    async def handler(session: Any, ctx: ToolContext, args: BaseModel) -> BaseModel:
        return _BigOut(text="a" * 40000)

    spec = ToolSpec(
        name="test_big",
        version="v1",
        description="big",
        input_model=_BigIn,
        output_model=_BigOut,
        permissions=("citizen",),
        side_effects=False,
        confirmation_mode="none",
        timeout_ms=1000,
        retry=RetryPolicy(max_retries=0, base_delay_ms=0),
        rate_limit=RateLimitPolicy(max_calls=1000),
        cache="none",
        handler=handler,
    )
    envelope, _ = await execute_tool(spec, {}, _tool_ctx(), session_factory=_dummy_factory)
    assert envelope.ok
    assert envelope.meta.truncated is True
    encoded = json.dumps(envelope.data)
    assert len(encoded.encode("utf-8")) <= 16 * 1024 + 128


async def test_concurrent_read_fanout_is_limited_to_three(auth_settings: Settings) -> None:
    active = 0
    max_active = 0

    async def handler(session: Any, ctx: ToolContext, args: BaseModel) -> BaseModel:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.05)
        active -= 1
        return _EchoOut(echoed=1)

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="slow_read",
            version="v1",
            description="slow read",
            input_model=_EchoIn,
            output_model=_EchoOut,
            permissions=("citizen",),
            side_effects=False,
            confirmation_mode="none",
            timeout_ms=1000,
            retry=RetryPolicy(max_retries=0, base_delay_ms=0),
            rate_limit=RateLimitPolicy(max_calls=1000),
            cache="none",
            handler=handler,
        )
    )
    monkey = pytest.MonkeyPatch()
    monkey.setattr(assistant_chat, "registry", lambda: registry)
    try:
        planned = [
            PlannedToolCall(name="slow_read", arguments={"value": index}) for index in range(5)
        ]
        results = await _execute_planned(
            planned,
            principal=_principal("citizen-1"),
            conversation_id="conv-1",
            turn_id="turn-1",
            language="en",
            turn_deadline=time.monotonic() + 25,
            trace_id="trace-1",
            session_factory=_dummy_factory,  # type: ignore[arg-type]
            settings=auth_settings,
        )
    finally:
        monkey.undo()
    assert len(results) == 3  # at most 3 tool calls per turn
    assert all(envelope.ok for _name, envelope, _record in results)
    assert max_active >= 2  # reads ran in parallel


# --------------------------------------------------------------------------- DB-backed tools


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
    sensitive: int = 0,
    text_masked: str = "raw complaint text",
) -> None:
    async with db() as session:
        session.add(
            Complaint(
                complaint_id=new_ulid(),
                public_id=public_id,
                citizen_id=citizen_id,
                language="en",
                input_mode="text",
                text_original_enc=b"secret",
                text_key_id="v1",
                text_masked=text_masked,
                status="submitted",
                category_id=category_id,
                department_id=department_id,
                filed_at=datetime.now(UTC),
                status_changed_at=datetime.now(UTC),
                sensitive=sensitive,
            )
        )
        await session.commit()


async def test_sealed_complaint_tool_returns_generic_label_and_no_text(db: Sessions) -> None:
    reset_rate_limits()
    owner = await _add_citizen(db)
    other = await _add_citizen(db)
    category_id, department_id = await _add_category(db, sensitive=1)
    await _add_complaint(
        db,
        citizen_id=owner,
        public_id="GRV-400001",
        category_id=category_id,
        department_id=department_id,
        sensitive=1,
        text_masked="secret sealed complaint detail",
    )
    envelope, _ = await execute_tool(
        LOOKUP_COMPLAINT,
        {"public_id": "GRV-400001"},
        _tool_ctx(_principal(owner)),
        session_factory=db,
    )
    assert envelope.ok
    assert envelope.data["sealed"] is True
    assert envelope.data["category_label"] == "Sensitive complaint"
    assert "secret sealed" not in json.dumps(envelope.data)

    # Another citizen gets NOT_FOUND, never existence.
    denied, _ = await execute_tool(
        LOOKUP_COMPLAINT,
        {"public_id": "GRV-400001"},
        _tool_ctx(_principal(other)),
        session_factory=db,
    )
    assert not denied.ok
    assert denied.error.code == ToolErrorCode.NOT_FOUND


async def test_list_my_complaints_tool_only_lists_own(db: Sessions) -> None:
    reset_rate_limits()
    owner = await _add_citizen(db)
    other = await _add_citizen(db)
    category_id, department_id = await _add_category(db)
    await _add_complaint(
        db,
        citizen_id=owner,
        public_id="GRV-400002",
        category_id=category_id,
        department_id=department_id,
    )
    await _add_complaint(
        db,
        citizen_id=other,
        public_id="GRV-400003",
        category_id=category_id,
        department_id=department_id,
    )
    envelope, _ = await execute_tool(
        LIST_MY_COMPLAINTS, {"limit": 5}, _tool_ctx(_principal(owner)), session_factory=db
    )
    assert envelope.ok
    ids = [item["public_id"] for item in envelope.data["items"]]
    assert ids == ["GRV-400002"]


async def test_get_policy_info_hides_sensitive_flag_from_citizen(db: Sessions) -> None:
    reset_rate_limits()
    category_id, _department_id = await _add_category(db, sensitive=1)
    envelope, _ = await execute_tool(
        GET_POLICY_INFO,
        {"category_id": category_id},
        _tool_ctx(_principal(await _add_citizen(db))),
        session_factory=db,
    )
    assert envelope.ok
    assert envelope.data["sensitive"] is None
    assert envelope.data["sla_days"] == 5


# --------------------------------------------------------------------------- API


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


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": new_ulid()}


@pytest.fixture(autouse=True)
def _reset_llm_state() -> Iterator[None]:
    reset_fake()
    reset_degraded_memory()
    reset_budget_memory()
    reset_rate_limits()
    yield
    reset_fake()
    reset_degraded_memory()
    reset_budget_memory()
    reset_rate_limits()


async def test_chat_persists_masked_text_and_never_raw(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await _add_citizen(db)
    sessions.add("me", citizen)
    raw = "call me on +91 98765 43210 and my name is Ramesh"
    configure_fake(
        generate=lambda request: ProviderResponse(
            text=json.dumps(
                {"reply": "Thanks, I see the number +91 98765 43210.", "tool_calls": []}
            )
        )
    )
    response = await client.post("/v1/assistant/chat", json={"message": raw}, headers=bearer("me"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ai_generated"] is True
    assert "98765 43210" not in body["reply"]

    async with db() as session:
        turns = list(
            await session.scalars(
                select(ConversationTurn).where(
                    ConversationTurn.conversation_id == body["conversation_id"]
                )
            )
        )
    assert len(turns) == 2
    all_text = " ".join(turn.text_masked for turn in turns)
    assert "98765 43210" not in all_text
    assert "[PHONE]" in all_text
    assert "Ramesh" not in all_text


async def test_chat_executes_tool_call_and_returns_summary(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await _add_citizen(db)
    sessions.add("me", citizen)
    category_id, department_id = await _add_category(db)
    await _add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-500001",
        category_id=category_id,
        department_id=department_id,
    )

    def generate(request: Any) -> ProviderResponse:
        title = (request.response_schema or {}).get("title")
        if title == "AssistantPlan":
            return ProviderResponse(
                text=json.dumps(
                    {
                        "reply": "Let me check.",
                        "tool_calls": [
                            {
                                "name": "lookup_complaint",
                                "arguments": {"public_id": "GRV-500001"},
                            }
                        ],
                    }
                )
            )
        return ProviderResponse(text=json.dumps({"reply": "Your complaint is submitted."}))

    configure_fake(generate=generate)
    response = await client.post(
        "/v1/assistant/chat",
        json={"message": "what is the status of GRV-500001"},
        headers=bearer("me"),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["tool_calls"] == [{"name": "lookup_complaint", "ok": True}]
    assert body["reply"] == "Your complaint is submitted."

    async with db() as session:
        calls = list(await session.scalars(select(ToolCall)))
    assert len(calls) == 1
    assert calls[0].tool_name == "lookup_complaint"
    assert calls[0].status == "ok"


async def test_degraded_mode_returns_localized_template(
    client: AsyncClient, db: Sessions, sessions: FakeSessions, auth_settings: Settings
) -> None:
    citizen = await _add_citizen(db, language="mr")
    sessions.add("me", citizen)
    settings = auth_settings.model_copy(update={"llm_provider_order": ["fake"]})
    from app.llm.degraded import default_degraded

    await default_degraded(settings).record("all_fallbacks_failed", "assistant_chat")

    def explode(request: Any) -> ProviderResponse:
        raise AssertionError("the model must not be called in degraded mode")

    configure_fake(generate=explode)
    response = await client.post(
        "/v1/assistant/chat", json={"message": "hello"}, headers=bearer("me")
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["reply"] == catalog_message("unavailable", "mr")
    assert body["tool_calls"] == []
    assert body["ai_generated"] is True


async def test_get_and_delete_conversation_owner_only(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    owner = await _add_citizen(db)
    other = await _add_citizen(db)
    sessions.add("me", owner)
    sessions.add("other", other)
    configure_fake(
        generate=lambda request: ProviderResponse(
            text=json.dumps({"reply": "ok", "tool_calls": []})
        )
    )
    created = await client.post(
        "/v1/assistant/chat", json={"message": "hi there"}, headers=bearer("me")
    )
    assert created.status_code == 200
    conversation_id = created.json()["conversation_id"]

    fetched = await client.get(
        f"/v1/assistant/conversations/{conversation_id}", headers={"Authorization": "Bearer me"}
    )
    assert fetched.status_code == 200, fetched.text
    conversation = fetched.json()
    assert conversation["state"] == "open"
    assert len(conversation["turns"]) == 2

    denied = await client.get(
        f"/v1/assistant/conversations/{conversation_id}",
        headers={"Authorization": "Bearer other"},
    )
    assert denied.status_code == 404

    deleted = await client.delete(
        f"/v1/assistant/conversations/{conversation_id}",
        headers={
            "Authorization": "Bearer me",
            "Idempotency-Key": new_ulid(),
        },
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"deleted": True}
    async with db() as session:
        remaining = await session.scalar(
            select(func.count()).select_from(Conversation).where(Conversation.id == conversation_id)
        )
        turns = await session.scalar(
            select(func.count())
            .select_from(ConversationTurn)
            .where(ConversationTurn.conversation_id == conversation_id)
        )
    assert remaining == 0
    assert turns == 0
