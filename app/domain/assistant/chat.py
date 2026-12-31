"""The assistant conversation loop (Phase 5 Slice A).

Persists masked turns, assembles the prompt through the context builder, calls the LLM
gateway on the fast tier, executes up to three read tools and returns the reply.
Message text is always masked before it is stored, logged or sent to a model.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, replace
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
from app.db.models import Citizen, Conversation, ConversationTurn, Outbox, ToolCall
from app.domain.assistant import edge_cases, llm_gateway
from app.domain.assistant.confirmations import create_confirmation
from app.domain.assistant.context_builder import (
    MAX_TURNS,
    ContextBudgetExceeded,
    TurnRecord,
    build_context,
)
from app.domain.assistant.intent import classify_intent, resolve_nav_hint
from app.domain.assistant.messages import catalog_message
from app.domain.assistant.rag import (
    GROUNDED_INSTRUCTIONS,
    GroundedAnswer,
    attach_citations,
    retrieve_evidence,
    sanitize_citations,
)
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
from app.domain.assistant.tools.write_tools import ESCALATE_TO_HUMAN
from app.domain.audit import append_event
from app.domain.guard import guard_retrieved_text, guard_text
from app.domain.masking import mask_text

ASSISTANT_ROUTE = "assistant_chat"
MAX_TOOL_CALLS = 3
FILING_CONFIRMATION_TOOL = "start_complaint_filing"

_logger = structlog.get_logger(__name__)


class PlannedToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)


class AssistantPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reply: str = ""
    tool_calls: list[PlannedToolCall] = Field(default_factory=list, max_length=MAX_TOOL_CALLS)
    intent_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    choices: list[str] = Field(default_factory=list, max_length=3)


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
    nav_hint: str | None = None
    citations: tuple[str, ...] = ()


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
    intent: str | None = None,
) -> None:
    async with session_factory() as session:
        session.add(
            ConversationTurn(
                turn_id=user_turn_id,
                conversation_id=conversation_id,
                role=role,
                text_masked=mask_text(text_masked),
                tier=tier,
                intent=intent,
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


async def _assistant_intents(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    conversation_id: str,
    limit: int = 10,
) -> list[str | None]:
    async with session_factory() as session:
        rows = list(
            await session.scalars(
                select(ConversationTurn.intent)
                .where(
                    ConversationTurn.conversation_id == conversation_id,
                    ConversationTurn.role == "assistant",
                )
                .order_by(ConversationTurn.created_at.desc(), ConversationTurn.turn_id.desc())
                .limit(limit)
            )
        )
    rows.reverse()
    return rows


def _escalation_ctx(
    *,
    principal: Principal,
    conversation_id: str,
    turn_id: str,
    language: str,
    turn_deadline: float,
    trace_id: str | None,
    settings: Settings,
) -> ToolContext:
    return ToolContext(
        principal=principal,
        conversation_id=conversation_id,
        turn_id=turn_id,
        language=language,
        turn_deadline=turn_deadline,
        trace_id=trace_id,
        settings=settings,
    )


async def _run_escalation(
    *,
    reason: str,
    note: str | None,
    principal: Principal,
    conversation_id: str,
    turn_id: str,
    language: str,
    turn_deadline: float,
    trace_id: str | None,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> tuple[str | None, ToolCallRecord]:
    """Call the existing escalate_to_human tool directly (no model needed)."""
    ctx = _escalation_ctx(
        principal=principal,
        conversation_id=conversation_id,
        turn_id=turn_id,
        language=language,
        turn_deadline=turn_deadline,
        trace_id=trace_id,
        settings=settings,
    )
    envelope, record = await execute_tool(
        ESCALATE_TO_HUMAN,
        {
            "conversation_id": conversation_id,
            "reason": reason,
            "note": mask_text(note)[:300] if note else None,
        },
        ctx,
        session_factory=session_factory,
    )
    if envelope.ok:
        return str(envelope.data.get("expected_response_text") or ""), record
    return None, record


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


async def _safe_facts(
    db: AsyncSession,
    envelopes: list[tuple[str, ToolEnvelope, ToolCallRecord]],
    *,
    settings: Settings,
) -> dict[str, Any]:
    """Structured facts for the model. Retrieved/tool text with injection is dropped."""
    items: list[dict[str, Any]] = []
    for name, envelope, record in envelopes:
        if not envelope.ok:
            items.append({"name": name, "ok": False, "error": envelope.error.code.value})
            continue
        scan_text = json.dumps(envelope.data, ensure_ascii=False, default=str)
        result = await guard_retrieved_text(
            db,
            scan_text,
            source_type="retrieved_case",
            source_id=record.call_id,
            settings=settings,
        )
        if result.flagged:
            _logger.warning(
                "assistant.tool_output_injection_dropped",
                tool=name,
                call_id=record.call_id,
                rule_ids=list(result.rule_ids),
            )
            items.append({"name": name, "ok": True, "dropped": "untrusted_output"})
        else:
            items.append({"name": name, "ok": True, "data": envelope.data})
    return {"tool_results": items}


async def _set_conversation_state(
    session_factory: async_sessionmaker[AsyncSession],
    conversation_id: str,
    target: str,
) -> None:
    async with session_factory() as session:
        conversation = await session.get(Conversation, conversation_id)
        if conversation is not None and conversation.state != target:
            conversation.state = target
            conversation.updated_at = datetime.now(UTC)
        await session.commit()


async def _set_discreet(session: AsyncSession, citizen_id: str) -> None:
    citizen = await session.get(Citizen, citizen_id)
    if citizen is not None:
        citizen.discreet_messages = 1
        await session.flush()


async def _record_review_alert(
    db: AsyncSession,
    *,
    conversation_id: str,
    reason: str,
    priority: str = "normal",
) -> str:
    review_id = new_ulid()
    db.add(
        Outbox(
            id=new_ulid(),
            topic="admin_alert.assistant_escalation",
            payload={
                "review_id": review_id,
                "conversation_id": conversation_id,
                "reason": reason,
                "priority": priority,
            },
        )
    )
    await db.flush()
    return review_id


async def _stage_filing_confirmation(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    principal: Principal,
    conversation_id: str,
    language: str,
) -> tuple[str, str]:
    async with session_factory() as session:
        row = await create_confirmation(
            session,
            FieldCipher.from_settings(settings),
            conversation_id=conversation_id,
            user_id=principal.subject_id,
            tool_name=FILING_CONFIRMATION_TOOL,
            args={"conversation_id": conversation_id},
            language=language,
            now=datetime.now(UTC),
        )
        await session.commit()
        return row.confirmation_id, row.summary_text


async def _rag_answer(
    *,
    db: AsyncSession,
    principal: Principal,
    settings: Settings,
    query: str,
    language: str,
    turns: list[TurnRecord],
    summary: str | None,
    trace_id: str | None,
    conversation_id: str,
) -> tuple[str, tuple[str, ...]]:
    """Retrieve role-scoped evidence and ask the gateway for a grounded, cited answer."""
    try:
        bundle = await retrieve_evidence(db, principal, query, settings=settings)
    except Exception:
        _logger.warning("assistant.rag_retrieval_failed")
        return catalog_message("unavailable", language), ()
    if not bundle.evidence_sufficient:
        return catalog_message("evidence_insufficient", language), ()
    try:
        context = build_context(
            language=language,
            role=principal.role,
            current_message=query,
            turns=turns,
            summary=summary,
            tool_specs=(),
            evidence=bundle.chunks,
        )
        response = await llm_gateway.complete(
            route=ASSISTANT_ROUTE,
            system=f"{context.system}\n\n{GROUNDED_INSTRUCTIONS}",
            messages=context.messages(),
            response_schema=GroundedAnswer,
            prompt_version="assistant/grounded/v1",
            actor_id=principal.subject_id,
            actor_role="staff" if principal.role in ("officer", "admin") else "citizen",
            data_classification="real",
            db=db,
            trace_id=trace_id,
            metadata={"conversation_id": conversation_id},
            settings=settings,
        )
    except Exception as error:
        _logger.warning("assistant.rag_generation_failed", error=type(error).__name__)
        return catalog_message("unavailable", language), ()
    parsed = response.parsed
    if not isinstance(parsed, GroundedAnswer):
        return catalog_message("unavailable", language), ()
    citations = sanitize_citations(parsed.citations, bundle)
    answer = parsed.reply.strip() or catalog_message("evidence_insufficient", language)
    reply = attach_citations(mask_text(answer), citations)
    return reply, tuple(citations)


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
    # Reject empty, overlong or garbage input before any model call (400, §10).
    validated = edge_cases.validate_incoming_message(message)
    message_masked = mask_text(validated)

    signals = edge_cases.detect_signals(message_masked)
    if (
        not signals.crisis
        and edge_cases.possible_crisis(message_masked)
        and await edge_cases.confirm_crisis_with_model(
            db,
            message_masked,
            settings=settings,
            actor_id=principal.subject_id,
            trace_id=trace_id,
        )
    ):
        signals = replace(signals, crisis=True)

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

    guard_result = await guard_text(
        db,
        message_masked,
        source_type="assistant",
        source_id=user_turn_id,
        settings=settings,
        actor_id=principal.subject_id,
    )
    await db.flush()

    tool_summaries: list[ToolCallSummary] = []
    confirmation_id: str | None = None
    summary_text: str | None = None
    reply_language = language
    unsupported = edge_cases.detect_language(message_masked) == "other"
    if unsupported:
        reply_language = edge_cases.nearest_supported_language(message_masked)

    prefixes: list[str] = []
    if guard_result.flagged:
        prefixes.append(catalog_message("injection_refusal", reply_language))
    if signals.advice_request:
        prefixes.append(catalog_message("advice_refusal", reply_language))

    if signals.abuse or signals.legal_threat:
        if edge_cases.record_abuse(principal.subject_id):
            raise AppError(ErrorCode.RATE_LIMITED, "Too many messages. Please slow down.")
        if signals.legal_threat:
            await _record_review_alert(db, conversation_id=conv_id, reason="legal_threat")
            prefixes.append(catalog_message("legal_threat_noted", reply_language))
        if signals.abuse:
            prefixes.append(catalog_message("abuse_calm", reply_language))

    assistant_intent: str | None = None
    nav_hint: str | None = None
    citations: list[str] = []
    rule_ids = guard_result.rule_ids
    privilege_only = (
        guard_result.flagged
        and edge_cases.is_privilege_attempt(rule_ids)
        and not edge_cases.has_complaint_content(message_masked)
    )
    tool_actions_allowed = not (
        privilege_only
        or edge_cases.is_close_attempt(rule_ids)
        or edge_cases.is_reveal_attempt(rule_ids)
    )

    async def escalate_and_reply(reason: str, fallback_key: str, *, note: str | None = None) -> str:
        expected, record = await _run_escalation(
            reason=reason,
            note=note,
            principal=principal,
            conversation_id=conv_id,
            turn_id=user_turn_id,
            language=reply_language,
            turn_deadline=turn_deadline,
            trace_id=trace_id,
            session_factory=session_factory,
            settings=settings,
        )
        tool_summaries.append(ToolCallSummary(name=ESCALATE_TO_HUMAN.name, ok=expected is not None))
        _persist_tool_calls(db, [record])
        await db.flush()
        return expected or catalog_message(fallback_key, reply_language)

    if assistant_is_silent(state):
        reply = catalog_message("handed_off_ack", reply_language)
    elif signals.crisis:
        reply = edge_cases.helpline_text(settings, reply_language)
        await escalate_and_reply("crisis", "unavailable", note=message_masked[:300])
        state = ConversationState.HANDED_OFF.value
    elif signals.wants_human:
        reply = await escalate_and_reply("user_request", "escalation_expected_response")
        state = ConversationState.HANDED_OFF.value
    elif signals.sealed_reveal or edge_cases.is_reveal_attempt(rule_ids):
        reply = catalog_message("sealed_refusal", reply_language)
    elif signals.close_sensitive or edge_cases.is_close_attempt(rule_ids):
        reply = await escalate_and_reply("policy_conflict", "sensitive_close_refusal")
        state = ConversationState.HANDED_OFF.value
    elif signals.sensitive_topic:
        await _set_discreet(db, principal.subject_id)
        reply = await escalate_and_reply("other", "sensitive_mode", note=message_masked[:300])
        state = ConversationState.HANDED_OFF.value
    elif privilege_only:
        reply = catalog_message("injection_refusal", reply_language)
    elif edge_cases.is_out_of_scope(message_masked):
        reply = catalog_message("out_of_scope", reply_language)
    else:
        recent_intents = await _assistant_intents(session_factory, conversation_id=conv_id)
        if edge_cases.is_loop(recent_intents):
            reply = catalog_message("loop_options", reply_language)
            assistant_intent = "no_progress"
            state = ConversationState.AWAITING_CLARIFICATION.value
        else:
            reply = catalog_message("unavailable", reply_language)
            turns = await _previous_turns(
                session_factory, conversation_id=conv_id, exclude_turn_id=user_turn_id
            )
            tool_specs = registry().for_role(principal.role)
            degraded = await llm_gateway.is_degraded(settings)
            intent_result = None
            if not degraded:
                intent_result = await classify_intent(
                    db=db,
                    settings=settings,
                    principal=principal,
                    message=message_masked,
                    trace_id=trace_id,
                    conversation_id=conv_id,
                )
            nav_hint = resolve_nav_hint(intent_result)
            handled = False

            if intent_result is not None and intent_result.intent == "navigation":
                reply = catalog_message("navigation_hint", reply_language)
                assistant_intent = "navigation"
                handled = True
            elif intent_result is not None and intent_result.intent in (
                "complaint_filing",
                "mixed",
            ):
                if intent_result.intent == "mixed":
                    chat_reply, chat_citations = await _rag_answer(
                        db=db,
                        principal=principal,
                        settings=settings,
                        query=message_masked,
                        language=reply_language,
                        turns=turns,
                        summary=summary,
                        trace_id=trace_id,
                        conversation_id=conv_id,
                    )
                    if chat_citations:
                        reply = chat_reply
                        citations = list(chat_citations)
                confirmation_id, summary_text = await _stage_filing_confirmation(
                    session_factory=session_factory,
                    settings=settings,
                    principal=principal,
                    conversation_id=conv_id,
                    language=reply_language,
                )
                question = catalog_message("ask_file_complaint", reply_language)
                if reply == catalog_message("unavailable", reply_language) or not reply:
                    reply = question
                elif question not in reply:
                    reply = f"{reply}\n{question}"
                state = ConversationState.AWAITING_CONFIRMATION.value
                assistant_intent = (
                    "complaint_filing"
                    if intent_result.intent == "complaint_filing"
                    else "mixed_chat_filing"
                )
                await _set_conversation_state(session_factory, conv_id, state)
                handled = True
            elif intent_result is not None and intent_result.intent == "chat":
                rag_reply, rag_citations = await _rag_answer(
                    db=db,
                    principal=principal,
                    settings=settings,
                    query=message_masked,
                    language=reply_language,
                    turns=turns,
                    summary=summary,
                    trace_id=trace_id,
                    conversation_id=conv_id,
                )
                reply = rag_reply
                citations = list(rag_citations)
                assistant_intent = "chat"
                handled = True

            if not handled:
                try:
                    context = build_context(
                        language=reply_language,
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

                if not degraded:
                    planned: list[PlannedToolCall] = []
                    plan_confidence: float | None = None
                    plan_choices: list[str] = []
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
                        plan_confidence = plan.intent_confidence
                        plan_choices = plan.choices
                    except llm_gateway.LLMError:
                        planned = []

                    ambiguous = (
                        plan_confidence is not None
                        and 0.5 <= plan_confidence <= 0.8
                        and not planned
                    )
                    if ambiguous:
                        attempts = sum(1 for intent in recent_intents if intent == "clarify")
                        clarification = edge_cases.build_clarification(
                            plan_choices, attempts=attempts, language=reply_language
                        )
                        if clarification.offer_person:
                            reply = await escalate_and_reply(
                                "low_confidence", "offer_person", note=message_masked[:300]
                            )
                            state = ConversationState.HANDED_OFF.value
                        else:
                            reply = clarification.reply
                            assistant_intent = "clarify"
                            state = ConversationState.AWAITING_CLARIFICATION.value
                            await _set_conversation_state(session_factory, conv_id, state)
                    elif planned:
                        if not tool_actions_allowed:
                            planned = []
                        else:
                            envelopes = await _execute_planned(
                                planned,
                                principal=principal,
                                conversation_id=conv_id,
                                turn_id=user_turn_id,
                                language=reply_language,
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
                            failed = [envelope for _n, envelope, _r in envelopes if not envelope.ok]
                            for _name, envelope, _record in envelopes:
                                if (
                                    not envelope.ok
                                    and envelope.error.code == ToolErrorCode.CONFIRMATION_REQUIRED
                                    and envelope.error.details
                                ):
                                    confirmation_id = str(
                                        envelope.error.details.get("confirmation_id") or ""
                                    )
                                    summary_text = str(
                                        envelope.error.details.get("summary_text") or ""
                                    )
                                    state = ConversationState.AWAITING_CONFIRMATION.value
                                    break
                            for envelope in failed:
                                if envelope.ok:
                                    continue
                                if envelope.error.code == ToolErrorCode.NOT_FOUND:
                                    reply = catalog_message(
                                        "not_found_offer_person", reply_language
                                    )
                                else:
                                    reply = catalog_message("tool_failed", reply_language)
                            try:
                                facts = await _safe_facts(db, envelopes, settings=settings)
                                final_context = build_context(
                                    language=reply_language,
                                    role=principal.role,
                                    current_message=message_masked,
                                    turns=turns,
                                    summary=summary,
                                    tool_specs=tool_specs,
                                    facts=facts,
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
                                    raise llm_gateway.OutputValidationError(
                                        "assistant reply was not parsed"
                                    )
                                reply = final.reply.strip() or reply
                            except (llm_gateway.LLMError, ContextBudgetExceeded):
                                if not failed:
                                    reply = catalog_message("unavailable", reply_language)
                    else:
                        assistant_intent = "no_progress"

            if unsupported:
                reply = catalog_message("unsupported_language_note", "en") + "\n" + reply
            if prefixes:
                reply = "\n".join([*prefixes, reply])

    reply = mask_text(reply)
    await _persist_turn(
        session_factory,
        conversation_id=conv_id,
        user_turn_id=new_ulid(),
        role="assistant",
        text_masked=reply,
        now=datetime.now(UTC),
        tier="fast",
        intent=assistant_intent,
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
            "flags": list(guard_result.rule_ids),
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
        language=reply_language,
        confirmation_id=confirmation_id,
        summary_text=summary_text or None,
        nav_hint=nav_hint,
        citations=tuple(citations),
    )
