"""Citizen assistant endpoints (Phase 5 Slice A, spec 8, 9.1).

POST   /v1/assistant/chat
GET    /v1/assistant/conversations/{id}
DELETE /v1/assistant/conversations/{id}
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.idempotency import claim
from app.api.staff_complaints import get_db
from app.auth.crypto import FieldCipher, new_ulid
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.db.models import Conversation, ConversationTurn, ToolCall
from app.domain.assistant.chat import FILING_CONFIRMATION_TOOL, run_chat
from app.domain.assistant.confirmations import (
    args_hash_of,
    consume_confirmation,
    decide_confirmation,
    list_confirmations,
)
from app.domain.assistant.messages import catalog_message, spoken_text
from app.domain.assistant.tools.registry import (
    ToolContext,
    ToolEnvelope,
    ToolErrorCode,
    execute_tool,
    registry,
)
from app.domain.audit import append_event
from app.domain.intake import start_session

router = APIRouter(prefix="/v1/assistant", tags=["assistant"])

Chatter = Annotated[Principal, Depends(require(Permission.FILE_COMPLAINT))]
Owner = Annotated[Principal, Depends(require(Permission.READ_OWN_COMPLAINTS))]

Message = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=16000),
]


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str | None = None
    message: Message


class ToolCallSummaryOut(BaseModel):
    name: str
    ok: bool


class ChatOut(BaseModel):
    conversation_id: str
    reply: str
    state: str
    tool_calls: list[ToolCallSummaryOut]
    ai_generated: bool = True
    confirmation_id: str | None = None
    summary_text: str | None = None
    language: str = "en"
    spoken_text: str | None = None
    nav_hint: str | None = None
    citations: list[str] = Field(default_factory=list)


class PendingConfirmationOut(BaseModel):
    confirmation_id: str
    conversation_id: str
    tool_name: str
    summary_text: str
    status: str
    expires_at: datetime


class ConfirmationResultOut(BaseModel):
    confirmation_id: str
    tool_name: str
    status: str
    result: dict[str, Any]


class ConfirmationCancelOut(BaseModel):
    confirmation_id: str
    status: str


class TurnOut(BaseModel):
    role: str
    text_masked: str
    intent: str | None
    tier: str | None
    created_at: datetime


class ToolCallOut(BaseModel):
    tool_name: str
    status: str
    duration_ms: int
    error_code: str | None
    created_at: datetime
    args_masked: dict[str, object] = Field(default_factory=dict)
    result_masked: dict[str, object] | None = None


class ConversationOut(BaseModel):
    id: str
    state: str
    language: str
    summary_text: str | None
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None
    turns: list[TurnOut]
    tool_calls: list[ToolCallOut]


class DeleteOut(BaseModel):
    deleted: bool


def _session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "session_factory", None
    )
    if factory is None:
        raise AppError(ErrorCode.DEPENDENCY_UNAVAILABLE)
    return factory


async def _own_conversation(
    db: AsyncSession, conversation_id: str, citizen_id: str
) -> Conversation:
    conversation = await db.get(Conversation, conversation_id)
    if conversation is None or conversation.subject_id != citizen_id:
        raise AppError(ErrorCode.NOT_FOUND)
    return conversation


@router.post("/chat", response_model=ChatOut)
async def chat(
    body: ChatIn,
    request: Request,
    principal: Chatter,
    db: Annotated[AsyncSession, Depends(get_db)],
    auth: Auth,
) -> Response:
    """Send one message to the assistant and get a reply."""
    entry = await claim(db, request, auth.settings, principal, "assistant.chat", body)
    if entry.replay is not None:
        return entry.replay

    factory = _session_factory(request)
    result = await run_chat(
        db=db,
        session_factory=factory,
        principal=principal,
        settings=auth.settings,
        conversation_id=body.conversation_id,
        message=body.message,
        trace_id=getattr(request.state, "trace_id", None),
    )
    out = ChatOut(
        conversation_id=result.conversation_id,
        reply=result.reply,
        state=result.state,
        tool_calls=[ToolCallSummaryOut(name=item.name, ok=item.ok) for item in result.tool_calls],
        ai_generated=True,
        confirmation_id=result.confirmation_id,
        summary_text=result.summary_text,
        language=result.language,
        spoken_text=spoken_text(result.reply),
        nav_hint=result.nav_hint,
        citations=list(result.citations),
    )
    return await entry.finish(200, out)


@router.get("/conversations/{conversation_id}", response_model=ConversationOut)
async def get_conversation(
    conversation_id: str,
    principal: Owner,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ConversationOut:
    """Return the caller's own conversation with masked turns only."""
    conversation = await _own_conversation(db, conversation_id, principal.subject_id)
    turns = list(
        await db.scalars(
            select(ConversationTurn)
            .where(ConversationTurn.conversation_id == conversation.id)
            .order_by(ConversationTurn.created_at, ConversationTurn.turn_id)
        )
    )
    calls = list(
        await db.scalars(
            select(ToolCall)
            .where(ToolCall.conversation_id == conversation.id)
            .order_by(ToolCall.created_at, ToolCall.call_id)
        )
    )
    return ConversationOut(
        id=conversation.id,
        state=conversation.state,
        language=conversation.language,
        summary_text=conversation.summary_text,
        created_at=conversation.created_at,
        updated_at=conversation.updated_at,
        closed_at=conversation.closed_at,
        turns=[
            TurnOut(
                role=turn.role,
                text_masked=turn.text_masked,
                intent=turn.intent,
                tier=turn.tier,
                created_at=turn.created_at,
            )
            for turn in turns
        ],
        tool_calls=[
            ToolCallOut(
                tool_name=call.tool_name,
                status=call.status,
                duration_ms=call.duration_ms,
                error_code=call.error_code,
                created_at=call.created_at,
                args_masked=call.args_masked or {},
                result_masked=call.result_masked,
            )
            for call in calls
        ],
    )


def _raise_for_envelope(envelope: ToolEnvelope) -> None:
    if envelope.ok:
        return
    mapping = {
        ToolErrorCode.VALIDATION_ERROR: ErrorCode.VALIDATION_ERROR,
        ToolErrorCode.NOT_FOUND: ErrorCode.NOT_FOUND,
        ToolErrorCode.FORBIDDEN: ErrorCode.FORBIDDEN,
        ToolErrorCode.CONFLICT: ErrorCode.CONFLICT,
        ToolErrorCode.CONFIRMATION_REQUIRED: ErrorCode.CONFLICT,
        ToolErrorCode.POLICY_BLOCKED: ErrorCode.CONFLICT,
        ToolErrorCode.RATE_LIMITED: ErrorCode.RATE_LIMITED,
        ToolErrorCode.TOOL_TIMEOUT: ErrorCode.DEPENDENCY_UNAVAILABLE,
        ToolErrorCode.UPSTREAM_UNAVAILABLE: ErrorCode.DEPENDENCY_UNAVAILABLE,
        ToolErrorCode.CIRCUIT_OPEN: ErrorCode.DEPENDENCY_UNAVAILABLE,
    }
    raise AppError(
        mapping.get(envelope.error.code, ErrorCode.INTERNAL_ERROR),
        envelope.error.message,
    )


@router.get(
    "/conversations/{conversation_id}/confirmations",
    response_model=list[PendingConfirmationOut],
)
async def get_confirmations(
    conversation_id: str,
    principal: Owner,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[PendingConfirmationOut]:
    """List the caller's pending confirmations, lazily expiring stale ones."""
    conversation = await _own_conversation(db, conversation_id, principal.subject_id)
    rows = await list_confirmations(
        db,
        conversation_id=conversation.id,
        user_id=principal.subject_id,
        now=datetime.now(UTC),
    )
    await db.commit()
    return [
        PendingConfirmationOut(
            confirmation_id=row.confirmation_id,
            conversation_id=row.conversation_id,
            tool_name=row.tool_name,
            summary_text=row.summary_text,
            status=row.status,
            expires_at=row.expires_at,
        )
        for row in rows
    ]


@router.post("/confirmations/{confirmation_id}/confirm", response_model=ConfirmationResultOut)
async def confirm_pending(
    confirmation_id: str,
    request: Request,
    principal: Owner,
    db: Annotated[AsyncSession, Depends(get_db)],
    auth: Auth,
) -> Response:
    """Execute one pending write exactly once (owner only, single use, expiry checked)."""
    entry = await claim(
        db, request, auth.settings, principal, "assistant.confirmation.confirm", None
    )
    if entry.replay is not None:
        return entry.replay
    cipher = FieldCipher.from_settings(auth.settings)
    now = datetime.now(UTC)
    row, args = await decide_confirmation(
        db,
        cipher,
        confirmation_id,
        user_id=principal.subject_id,
        decision="confirmed",
        now=now,
    )
    if args is None or row.args_hash != args_hash_of(args):
        raise AppError(ErrorCode.CONFLICT, "The confirmation does not match this action.")
    if row.tool_name == FILING_CONFIRMATION_TOOL:
        language = await _conversation_language(db, row.conversation_id)
        intake, _token = await start_session(
            db,
            language=language,
            filed_for_other=False,
            citizen_id=principal.subject_id,
        )
        await consume_confirmation(db, row.confirmation_id, now=now)
        await db.commit()
        out = ConfirmationResultOut(
            confirmation_id=row.confirmation_id,
            tool_name=row.tool_name,
            status="confirmed",
            result={
                "filing": True,
                "session_id": intake.session_id,
                "next_route": "new_complaint",
                "spoken_text": catalog_message("filing_started", language),
            },
        )
        return await entry.finish(200, out)
    specs = registry()
    if not specs.has(row.tool_name):
        raise AppError(ErrorCode.NOT_FOUND)
    spec = specs.get(row.tool_name)
    if principal.role not in spec.permissions:
        raise AppError(ErrorCode.FORBIDDEN)
    ctx = ToolContext(
        principal=principal,
        conversation_id=row.conversation_id,
        turn_id=new_ulid(),
        language=await _conversation_language(db, row.conversation_id),
        turn_deadline=time.monotonic() + 25.0,
        trace_id=getattr(request.state, "trace_id", None),
        confirmation_id=row.confirmation_id,
        settings=auth.settings,
    )
    envelope, _record = await execute_tool(
        spec,
        args,
        ctx,
        session_factory=_session_factory(request),
        session=db,
    )
    _raise_for_envelope(envelope)
    if not envelope.ok:
        raise AppError(ErrorCode.INTERNAL_ERROR)
    out = ConfirmationResultOut(
        confirmation_id=row.confirmation_id,
        tool_name=row.tool_name,
        status="confirmed",
        result=envelope.data,
    )
    return await entry.finish(200, out)


@router.post("/confirmations/{confirmation_id}/cancel", response_model=ConfirmationCancelOut)
async def cancel_pending(
    confirmation_id: str,
    request: Request,
    principal: Owner,
    db: Annotated[AsyncSession, Depends(get_db)],
    auth: Auth,
) -> Response:
    """Cancel one pending confirmation without executing it."""
    entry = await claim(
        db, request, auth.settings, principal, "assistant.confirmation.cancel", None
    )
    if entry.replay is not None:
        return entry.replay
    cipher = FieldCipher.from_settings(auth.settings)
    row, _args = await decide_confirmation(
        db,
        cipher,
        confirmation_id,
        user_id=principal.subject_id,
        decision="cancelled",
        now=datetime.now(UTC),
    )
    out = ConfirmationCancelOut(confirmation_id=row.confirmation_id, status="cancelled")
    return await entry.finish(200, out)


async def _conversation_language(db: AsyncSession, conversation_id: str) -> str:
    value = await db.scalar(select(Conversation.language).where(Conversation.id == conversation_id))
    return value if value in ("en", "mr", "hi") else "en"


@router.delete("/conversations/{conversation_id}", response_model=DeleteOut)
async def delete_conversation(
    conversation_id: str,
    request: Request,
    principal: Owner,
    db: Annotated[AsyncSession, Depends(get_db)],
    auth: Auth,
) -> Response:
    """Data-deletion request (spec 8.1): remove the conversation and its masked turns."""
    entry = await claim(
        db, request, auth.settings, principal, "assistant.conversation.delete", None
    )
    if entry.replay is not None:
        return entry.replay
    conversation = await _own_conversation(db, conversation_id, principal.subject_id)
    await db.delete(conversation)
    await append_event(
        db,
        complaint_id=None,
        actor_type="citizen",
        actor_id=principal.subject_id,
        action="assistant_conversation_deleted",
        detail={"conversation_id": conversation_id},
        trace_id=getattr(request.state, "trace_id", None),
    )
    return await entry.finish(200, DeleteOut(deleted=True))
