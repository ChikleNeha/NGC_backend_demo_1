"""The assistant conversation loop (Phase 5 Slice A).

Persists masked turns, assembles the prompt through the context builder, calls the LLM
gateway on the fast tier, executes up to three read tools and returns the reply.
Message text is always masked before it is stored, logged or sent to a model.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import FieldCipher, new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import Citizen, Conversation, ConversationTurn, ToolCall
from app.domain.assistant import llm_gateway
from app.domain.assistant.confirmations import create_confirmation
from app.domain.assistant.context_builder import (
    MAX_TURNS,
    ContextBudgetExceeded,
    TurnRecord,
    build_context,
)
from app.domain.assistant.messages import catalog_message
from app.domain.assistant.state import (
    ConversationState,
    assistant_is_silent,
    close_if_idle,
)
from app.domain.assistant.tools import registry
from app.domain.assistant.tools.registry import (
    SAFE_MESSAGES,
    TURN_BUDGET_SECONDS,
    ToolCallRecord,
    ToolContext,
    ToolEnvelope,
    ToolErrorCode,
    ToolErrorInfo,
    ToolFailure,
    execute_tool,
    mask_payload,
)
from app.domain.audit import append_event
from app.domain.masking import mask_text

ASSISTANT_ROUTE = "assistant_chat"
MAX_TOOL_CALLS = 3

_logger = structlog.get_logger(__name__)


class PlannedToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)


class AssistantPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reply: str = ""
    tool_calls: list[PlannedToolCall] = Field(default_factory=list, max_length=MAX_TOOL_CALLS)


class AssistantReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reply: str


@dataclass(frozen=True)
class ToolCallSummary:
    name: str
    ok: bool


@dataclass(frozen=True)
class ChatResult:
    conversation_id: str
    reply: str
    state: str
    tool_calls: list[ToolCallSummary]
    language: str
    confirmation_id: str | None = None
    summary_text: str | None = None


async def _citizen_language(session: AsyncSession, citizen_id: str) -> str:
    value = await session.scalar(
        select(Citizen.preferred_language).where(Citizen.citizen_id == citizen_id)
    )
    return value if value in ("en", "mr", "hi") else "en"


async def _open_conversation(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    principal: Principal,
    conversation_id: str | None,
    now: datetime,
) -> tuple[str, str, str, str | None]:
    """Load or start the conversation and persist the user turn. Returns ids + state."""
    async with session_factory() as session:
        conversation: Conversation | None = None
        if conversation_id is not None:
            existing = await session.get(Conversation, conversation_id)
            if existing is None or existing.subject_id != principal.subject_id:
                raise AppError(ErrorCode.NOT_FOUND)
            close_if_idle(existing, now)
            await session.flush()
            if existing.state != ConversationState.CLOSED.value:
                conversation = existing
        if conversation is None:
            language = await _citizen_language(session, principal.subject_id)
            conversation = Conversation(
                id=new_ulid(),
                subject_id=principal.subject_id,
                state=ConversationState.OPEN.value,
                language=language,
                summary_turn_count=0,
                created_at=now,
                updated_at=now,
            )
            session.add(conversation)
        conv_id = conversation.id
        language = conversation.language
        state = conversation.state
        summary = conversation.summary_text
        conversation.updated_at = now
        await session.commit()
    return conv_id, language, state, summary


async def _persist_turn(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    conversation_id: str,
    user_turn_id: str,
    role: str,
    text_masked: str,
    now: datetime,
    tier: str | None = None,
) -> None:
    async with session_factory() as session:
        session.add(
            ConversationTurn(
                turn_id=user_turn_id,
                conversation_id=conversation_id,
                role=role,
                text_masked=mask_text(text_masked),
                tier=tier,
                created_at=now,
            )
        )
        conversation = await session.get(Conversation, conversation_id)
        if conversation is not None:
            conversation.updated_at = now
            if role == "assistant":
                conversation.summary_turn_count = (conversation.summary_turn_count or 0) + 1
        await session.commit()


async def _previous_turns(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    conversation_id: str,
    exclude_turn_id: str,
) -> list[TurnRecord]:
    async with session_factory() as session:
        rows = list(
            await session.scalars(
                select(ConversationTurn)
                .where(
                    ConversationTurn.conversation_id == conversation_id,
                    ConversationTurn.turn_id != exclude_turn_id,
                )
                .order_by(ConversationTurn.created_at.desc(), ConversationTurn.turn_id.desc())
                .limit(MAX_TURNS * 2)
            )
        )
    rows.reverse()
    return [TurnRecord(role=row.role, text_masked=row.text_masked) for row in rows]


async def _complete(
    *,
    db: AsyncSession,
    settings: Settings,
    principal: Principal,
    context: Any,
    schema: type[BaseModel],
    trace_id: str | None,
    conversation_id: str,
) -> BaseModel:
    response = await llm_gateway.complete(
        route=ASSISTANT_ROUTE,
        system=context.system,
        messages=context.messages(),
        response_schema=schema,
        prompt_version=context.prompt_version,
        actor_id=principal.subject_id,
        actor_role="citizen",
        data_classification="real",
        db=db,
        trace_id=trace_id,
        metadata={"conversation_id": conversation_id},
        settings=settings,
    )
    parsed = response.parsed
    if isinstance(parsed, schema):
        return parsed
    raise llm_gateway.OutputValidationError("assistant output was not parsed")


def _unknown_tool_envelope(name: str, ctx: ToolContext) -> tuple[ToolEnvelope, ToolCallRecord]:
    envelope = ToolFailure(
        error=ToolErrorInfo(
            code=ToolErrorCode.VALIDATION_ERROR,
            message=SAFE_MESSAGES[ToolErrorCode.VALIDATION_ERROR],
            retryable=False,
        ),
        trace_id=ctx.trace_id,
    )
    record = ToolCallRecord(
        call_id=new_ulid(),
        conversation_id=ctx.conversation_id,
        turn_id=ctx.turn_id,
        tool_name=name[:64],
        args_masked={},
        result_masked={"code": ToolErrorCode.VALIDATION_ERROR.value},
        status="error",
        duration_ms=0,
        error_code=ToolErrorCode.VALIDATION_ERROR.value,
        created_at=datetime.now(UTC),
    )
    return envelope, record


async def _stage_write_confirmation(
    call: PlannedToolCall,
    spec: Any,
    ctx: ToolContext,
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[str, ToolEnvelope, ToolCallRecord]:
    """Validate a proposed write and stage a pending confirmation; never execute it."""
    try:
        validated = spec.input_model.model_validate(dict(call.arguments))
    except Exception:
        envelope, record = _unknown_tool_envelope(call.name, ctx)
        return spec.name, envelope, record
    args = validated.model_dump(mode="json")
    async with session_factory() as session:
        row = await create_confirmation(
            session,
            FieldCipher.from_settings(settings),
            conversation_id=ctx.conversation_id,
            user_id=ctx.principal.subject_id,
            tool_name=spec.name,
            args=args,
            language=ctx.language,
            now=datetime.now(UTC),
        )
        await session.commit()
        confirmation_id = row.confirmation_id
        summary_text = row.summary_text
    envelope = ToolFailure(
        error=ToolErrorInfo(
            code=ToolErrorCode.CONFIRMATION_REQUIRED,
            message=SAFE_MESSAGES[ToolErrorCode.CONFIRMATION_REQUIRED],
            retryable=False,
            details={"confirmation_id": confirmation_id, "summary_text": summary_text},
        ),
        trace_id=ctx.trace_id,
    )
    record = ToolCallRecord(
        call_id=new_ulid(),
        conversation_id=ctx.conversation_id,
        turn_id=ctx.turn_id,
        tool_name=spec.name,
        args_masked=mask_payload(args),
        result_masked={"code": ToolErrorCode.CONFIRMATION_REQUIRED.value},
        status="error",
        duration_ms=0,
        error_code=ToolErrorCode.CONFIRMATION_REQUIRED.value,
        created_at=datetime.now(UTC),
    )
    return spec.name, envelope, record


async def _execute_planned(
    planned: list[PlannedToolCall],
    *,
    principal: Principal,
    conversation_id: str,
    turn_id: str,
    language: str,
    turn_deadline: float,
    trace_id: str | None,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> list[tuple[str, ToolEnvelope, ToolCallRecord]]:
    specs = registry()
    ctx = ToolContext(
        principal=principal,
        conversation_id=conversation_id,
        turn_id=turn_id,
        language=language,
        turn_deadline=turn_deadline,
        trace_id=trace_id,
        settings=settings,
    )

    calls = planned[:MAX_TOOL_CALLS]
    has_write = any(specs.has(call.name) and specs.get(call.name).side_effects for call in calls)

    async def run_one(call: PlannedToolCall) -> tuple[str, ToolEnvelope, ToolCallRecord]:
        if not specs.has(call.name):
            envelope, record = _unknown_tool_envelope(call.name, ctx)
            return call.name, envelope, record
        spec = specs.get(call.name)
        if principal.role not in spec.permissions:
            envelope, record = _unknown_tool_envelope(call.name, ctx)
            return call.name, envelope, record
        if spec.side_effects and spec.confirmation_mode == "required":
            return await _stage_write_confirmation(
                call, spec, ctx, settings=settings, session_factory=session_factory
            )
        envelope, record = await execute_tool(
            spec, call.arguments, ctx, session_factory=session_factory
        )
        return spec.name, envelope, record

    if has_write:
        # Writes never run in parallel with anything else.
        return [await run_one(call) for call in calls]
    # All planned calls in this slice are reads, so they may run in parallel.
    return list(await asyncio.gather(*(run_one(call) for call in calls)))


def _persist_tool_calls(db: AsyncSession, records: list[ToolCallRecord]) -> None:
    for record in records:
        db.add(
            ToolCall(
                call_id=record.call_id,
                conversation_id=record.conversation_id,
                turn_id=record.turn_id,
                tool_name=record.tool_name,
                args_masked=record.args_masked,
                result_masked=record.result_masked,
                status=record.status,
                duration_ms=record.duration_ms,
                error_code=record.error_code,
                created_at=record.created_at,
            )
        )


def _facts(envelopes: list[tuple[str, ToolEnvelope, ToolCallRecord]]) -> dict[str, Any]:
    return {
        "tool_results": [
            {
                "name": name,
                "ok": envelope.ok,
                **(
                    {"data": envelope.data} if envelope.ok else {"error": envelope.error.code.value}
                ),
            }
            for name, envelope, _record in envelopes
        ]
    }


async def run_chat(
    *,
    db: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    principal: Principal,
    settings: Settings,
    conversation_id: str | None,
    message: str,
    trace_id: str | None,
) -> ChatResult:
    """Run one assistant turn. `message` is raw text; it is masked before any use."""
    started = time.monotonic()
    turn_deadline = started + TURN_BUDGET_SECONDS
    now = datetime.now(UTC)
    message_masked = mask_text(message)

    conv_id, language, state, summary = await _open_conversation(
        session_factory,
        principal=principal,
        conversation_id=conversation_id,
        now=now,
    )
    user_turn_id = new_ulid()
    await _persist_turn(
        session_factory,
        conversation_id=conv_id,
        user_turn_id=user_turn_id,
        role="user",
        text_masked=message_masked,
        now=now,
    )

    tool_summaries: list[ToolCallSummary] = []
    confirmation_id: str | None = None
    summary_text: str | None = None
    if assistant_is_silent(state):
        reply = catalog_message("handed_off_ack", language)
    else:
        turns = await _previous_turns(
            session_factory, conversation_id=conv_id, exclude_turn_id=user_turn_id
        )
        tool_specs = registry().for_role(principal.role)
        try:
            context = build_context(
                language=language,
                role=principal.role,
                current_message=message_masked,
                turns=turns,
                summary=summary,
                tool_specs=tool_specs,
            )
        except ContextBudgetExceeded:
            raise AppError(
                ErrorCode.VALIDATION_ERROR, "Your message is too long. Please shorten it."
            ) from None

        reply = catalog_message("unavailable", language)
        degraded = await llm_gateway.is_degraded(settings)
        if not degraded:
            planned: list[PlannedToolCall] = []
            try:
                plan = await _complete(
                    db=db,
                    settings=settings,
                    principal=principal,
                    context=context,
                    schema=AssistantPlan,
                    trace_id=trace_id,
                    conversation_id=conv_id,
                )
                if not isinstance(plan, AssistantPlan):
                    raise llm_gateway.OutputValidationError("assistant plan was not parsed")
                reply = plan.reply.strip() or reply
                planned = plan.tool_calls[:MAX_TOOL_CALLS]
            except llm_gateway.LLMError:
                planned = []

            if planned:
                envelopes = await _execute_planned(
                    planned,
                    principal=principal,
                    conversation_id=conv_id,
                    turn_id=user_turn_id,
                    language=language,
                    turn_deadline=turn_deadline,
                    trace_id=trace_id,
                    session_factory=session_factory,
                    settings=settings,
                )
                _persist_tool_calls(db, [record for _n, _e, record in envelopes])
                await db.flush()
                tool_summaries = [
                    ToolCallSummary(name=name, ok=envelope.ok)
                    for name, envelope, _record in envelopes
                ]
                for _name, envelope, _record in envelopes:
                    if (
                        not envelope.ok
                        and envelope.error.code == ToolErrorCode.CONFIRMATION_REQUIRED
                        and envelope.error.details
                    ):
                        confirmation_id = str(envelope.error.details.get("confirmation_id") or "")
                        summary_text = str(envelope.error.details.get("summary_text") or "")
                        state = ConversationState.AWAITING_CONFIRMATION.value
                        break
                try:
                    final_context = build_context(
                        language=language,
                        role=principal.role,
                        current_message=message_masked,
                        turns=turns,
                        summary=summary,
                        tool_specs=tool_specs,
                        facts=_facts(envelopes),
                    )
                    final = await _complete(
                        db=db,
                        settings=settings,
                        principal=principal,
                        context=final_context,
                        schema=AssistantReply,
                        trace_id=trace_id,
                        conversation_id=conv_id,
                    )
                    if not isinstance(final, AssistantReply):
                        raise llm_gateway.OutputValidationError("assistant reply was not parsed")
                    reply = final.reply.strip() or reply
                except (llm_gateway.LLMError, ContextBudgetExceeded):
                    reply = catalog_message("unavailable", language)

    reply = mask_text(reply)
    await _persist_turn(
        session_factory,
        conversation_id=conv_id,
        user_turn_id=new_ulid(),
        role="assistant",
        text_masked=reply,
        now=datetime.now(UTC),
        tier="fast",
    )
    await append_event(
        db,
        complaint_id=None,
        actor_type="citizen",
        actor_id=principal.subject_id,
        action="assistant_turn",
        detail={
            "conversation_id": conv_id,
            "state": state,
            "tool_count": len(tool_summaries),
            "tool_names": [item.name for item in tool_summaries],
        },
        trace_id=trace_id,
    )
    _logger.info(
        "assistant.turn",
        conversation_id=conv_id,
        state=state,
        tool_calls=len(tool_summaries),
    )
    return ChatResult(
        conversation_id=conv_id,
        reply=reply,
        state=state,
        tool_calls=tool_summaries,
        language=language,
        confirmation_id=confirmation_id,
        summary_text=summary_text or None,
    )
