"""Staff assistant tools (§9.2): summarize_case, draft_reply, get_decision_trace."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import staff_assistant as staff_assistant_api
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.rate_limit import RateLimiter
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import AiOutput, Category, Citizen, Complaint, Department, StaffUser
from app.domain.assistant.tools.registry import (
    ToolContext,
    ToolErrorCode,
    execute_tool,
    reset_rate_limits,
)
from app.domain.assistant.tools.staff_tools import (
    DRAFT_REPLY,
    GET_DECISION_TRACE,
    SUMMARIZE_CASE,
)
from app.domain.audit import append_event
from app.llm.budgets import reset_budget_memory
from app.llm.degraded import reset_degraded_memory
from app.llm.providers.fake import configure_fake, reset_fake
from app.llm.types import ProviderResponse

Sessions = async_sessionmaker[AsyncSession]


def _principal(
    subject_id: str, role: str = "officer", departments: tuple[str, ...] = ()
) -> Principal:
    return Principal(
        session_id=new_ulid(),
        subject_type="staff" if role != "citizen" else "citizen",
        subject_id=subject_id,
        role=role,
        department_ids=departments,
        remember=False,
        device_hash=None,
        step_up_at=None,
        transport="bearer",
    )


def _ctx(principal: Principal, settings: Settings, language: str = "en") -> ToolContext:
    return ToolContext(
        principal=principal,
        conversation_id="staff-1",
        turn_id="turn-1",
        language=language,
        turn_deadline=time.monotonic() + 25,
        trace_id="trace-1",
        settings=settings,
    )


async def _add_officer(db: Sessions, department_id: str) -> str:
    staff_id = new_ulid()
    async with db() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=staff_id,
                email_enc=b"x",
                email_key_id="v1",
                role="officer",
                name="Duty Officer",
                active=1,
            )
        )
        await session.commit()
    return staff_id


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
                category="Water Supply",
                subcategory="Pipeline leakage",
                responsible_department_id=department_id,
                sla_days=3,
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
    text_masked: str = "The pipeline is leaking near the market",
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
                text_masked=text_masked,
                status="submitted",
                category_id=category_id,
                department_id=department_id,
                filed_at=datetime.now(UTC),
                status_changed_at=datetime.now(UTC),
                sensitive=sensitive,
                discreet_messages=1,
            )
        )
        await session.commit()
    return complaint_id


def _llm_json(request: Any) -> ProviderResponse:
    title = (request.response_schema or {}).get("title")
    if title == "_SummaryLLM":
        return ProviderResponse(
            text=json.dumps({"summary_text": "Leaking pipeline reported in the market area."})
        )
    if title == "_DraftLLM":
        return ProviderResponse(
            text=json.dumps(
                {
                    "draft_text": "We have noted your pipeline leak and are working on it.",
                    "reading_level_note": "plain language",
                }
            )
        )
    return ProviderResponse(text="{}")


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


# --------------------------------------------------------------------------- summarize_case


async def test_summarize_case_returns_ai_generated_summary(
    db: Sessions, auth_settings: Settings
) -> None:
    citizen = await _add_citizen(db)
    category_id, department_id = await _add_category(db)
    await _add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-810001",
        category_id=category_id,
        department_id=department_id,
    )
    officer = _principal(await _add_officer(db, department_id), departments=(department_id,))
    configure_fake(generate=_llm_json)
    envelope, _ = await execute_tool(
        SUMMARIZE_CASE,
        {"public_id": "GRV-810001"},
        _ctx(officer, auth_settings),
        session_factory=db,
    )
    assert envelope.ok, envelope
    assert envelope.data["ai_generated"] is True
    assert "pipeline" in envelope.data["summary_text"].lower()
    assert envelope.data["source_ids"] == ["complaint:GRV-810001"]


async def test_summarize_case_sealed_is_policy_blocked(
    db: Sessions, auth_settings: Settings
) -> None:
    citizen = await _add_citizen(db)
    category_id, department_id = await _add_category(db, sensitive=1)
    await _add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-810002",
        category_id=category_id,
        department_id=department_id,
        sensitive=1,
    )
    officer = _principal(await _add_officer(db, department_id), departments=(department_id,))
    configure_fake(generate=_llm_json)
    envelope, _ = await execute_tool(
        SUMMARIZE_CASE,
        {"public_id": "GRV-810002"},
        _ctx(officer, auth_settings),
        session_factory=db,
    )
    assert not envelope.ok
    assert envelope.error.code == ToolErrorCode.POLICY_BLOCKED


async def test_summarize_case_out_of_department_scope_denied(
    db: Sessions, auth_settings: Settings
) -> None:
    citizen = await _add_citizen(db)
    category_id, department_id = await _add_category(db)
    await _add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-810003",
        category_id=category_id,
        department_id=department_id,
    )
    other_officer = _principal(await _add_officer(db, department_id), departments=("other",))
    envelope, _ = await execute_tool(
        SUMMARIZE_CASE,
        {"public_id": "GRV-810003"},
        _ctx(other_officer, auth_settings),
        session_factory=db,
    )
    assert not envelope.ok
    assert envelope.error.code in (ToolErrorCode.NOT_FOUND, ToolErrorCode.FORBIDDEN)


async def test_citizen_cannot_use_staff_tools(db: Sessions, auth_settings: Settings) -> None:
    citizen = await _add_citizen(db)
    category_id, department_id = await _add_category(db)
    await _add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-810004",
        category_id=category_id,
        department_id=department_id,
    )
    principal = _principal(citizen, role="citizen")
    configure_fake(generate=_llm_json)
    envelope, _ = await execute_tool(
        SUMMARIZE_CASE,
        {"public_id": "GRV-810004"},
        _ctx(principal, auth_settings),
        session_factory=db,
    )
    assert not envelope.ok
    assert envelope.error.code in (ToolErrorCode.FORBIDDEN, ToolErrorCode.NOT_FOUND)


# --------------------------------------------------------------------------- draft_reply


async def test_draft_reply_saves_ai_draft_output(db: Sessions, auth_settings: Settings) -> None:
    citizen = await _add_citizen(db)
    category_id, department_id = await _add_category(db)
    complaint_id = await _add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-820001",
        category_id=category_id,
        department_id=department_id,
    )
    officer = _principal(await _add_officer(db, department_id), departments=(department_id,))
    configure_fake(generate=_llm_json)
    envelope, _ = await execute_tool(
        DRAFT_REPLY,
        {"public_id": "GRV-820001", "tone": "simple", "key_points": ["engineer assigned"]},
        _ctx(officer, auth_settings),
        session_factory=db,
    )
    assert envelope.ok, envelope
    assert envelope.data["ai_draft"] is True
    assert envelope.data["draft_text"]
    async with db() as session:
        rows = list(await session.scalars(select(AiOutput)))
    assert len(rows) == 1
    assert rows[0].complaint_id == complaint_id
    assert rows[0].ai_label == "ai_draft"
    assert rows[0].tool_name == "draft_reply"


async def test_draft_reply_sensitive_returns_policy_blocked(
    db: Sessions, auth_settings: Settings
) -> None:
    citizen = await _add_citizen(db)
    category_id, department_id = await _add_category(db, sensitive=1)
    await _add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-820002",
        category_id=category_id,
        department_id=department_id,
        sensitive=1,
    )
    officer = _principal(await _add_officer(db, department_id), departments=(department_id,))
    configure_fake(generate=_llm_json)
    envelope, _ = await execute_tool(
        DRAFT_REPLY,
        {"public_id": "GRV-820002"},
        _ctx(officer, auth_settings),
        session_factory=db,
    )
    assert not envelope.ok
    assert envelope.error.code == ToolErrorCode.POLICY_BLOCKED


# --------------------------------------------------------------------------- get_decision_trace


async def test_decision_trace_returns_steps_and_hides_trace_url_from_officer(
    db: Sessions, auth_settings: Settings
) -> None:
    citizen = await _add_citizen(db)
    category_id, department_id = await _add_category(db)
    complaint_id = await _add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-830001",
        category_id=category_id,
        department_id=department_id,
    )
    async with db() as session:
        await append_event(
            session,
            complaint_id=complaint_id,
            actor_type="system",
            action="status_changed",
            to_status="triaged",
            policy_rule="rule_route",
        )
        await session.commit()
    officer = _principal(await _add_officer(db, department_id), departments=(department_id,))
    envelope, _ = await execute_tool(
        GET_DECISION_TRACE,
        {"public_id": "GRV-830001"},
        _ctx(officer, auth_settings),
        session_factory=db,
    )
    assert envelope.ok, envelope
    assert envelope.data["steps"]
    assert "rule_route" in envelope.data["policy_rule_ids"]
    assert envelope.data["trace_url"] is None

    admin = _principal(new_ulid(), role="admin")
    admin_env, _ = await execute_tool(
        GET_DECISION_TRACE,
        {"public_id": "GRV-830001"},
        _ctx(admin, auth_settings),
        session_factory=db,
    )
    assert admin_env.ok
    assert admin_env.data["trace_url"]


# --------------------------------------------------------------------------- API + masking


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(self, token: str, principal: Principal) -> None:
        self.principals[token] = principal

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
    app.include_router(staff_assistant_api.router)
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
    app.state.sessions = sessions
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


async def test_staff_assistant_endpoint_and_mask(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await _add_citizen(db)
    category_id, department_id = await _add_category(db)
    await _add_complaint(
        db,
        citizen_id=citizen,
        public_id="GRV-840001",
        category_id=category_id,
        department_id=department_id,
        text_masked="call me on +91 98765 43210 about the leak",
    )
    officer = _principal(await _add_officer(db, department_id), departments=(department_id,))
    sessions.add("tok", officer)
    configure_fake(generate=_llm_json)
    response = await client.post(
        "/v1/staff/assistant/tools/summarize_case",
        json={"arguments": {"public_id": "GRV-840001"}},
        headers={"Authorization": "Bearer tok"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["data"]["ai_generated"] is True
    assert "98765" not in json.dumps(body)
