"""Pending confirmations for assistant write tools (spec 8.5, 9.1).

A confirmation binds a proposed tool call to the conversation, the citizen and an
exact argument hash. It is single use and expires after ten minutes. Arguments are
stored encrypted with FieldCipher; summary text is rendered by code in the citizen's
language from a deterministic catalog, never by the model.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import FieldCipher, new_ulid
from app.db.models import Conversation, PendingConfirmation
from app.domain.assistant.messages import resolve_language
from app.domain.assistant.state import (
    CONFIRMATION_TTL,
    ConversationState,
    confirmation_expired,
    transition,
)
from app.domain.masking import mask_text

SUMMARY_TEMPLATES: dict[str, dict[str, str]] = {
    "submit_complaint": {
        "en": "File your complaint from the saved draft.",
        "mr": "जतन केलेल्या मसुद्यातून तुमची तक्रार दाखल करा.",
        "hi": "सहेजे गए ड्राफ़्ट से अपनी शिकायत दर्ज करें।",
    },
    "submit_complaint_other": {
        "en": "File the complaint on behalf of another person (consent confirmed).",
        "mr": "दुसऱ्या व्यक्तीच्या वतीने तक्रार दाखल करा (संमती दिली आहे).",
        "hi": "किसी अन्य व्यक्ति की ओर से शिकायत दर्ज करें (सहमति दी गई)।",
    },
    "add_complaint_info": {
        "en": "Add information to complaint {public_id}.",
        "mr": "तक्रार {public_id} मध्ये माहिती जोडा.",
        "hi": "शिकायत {public_id} में जानकारी जोड़ें।",
    },
    "confirm_resolution_fixed": {
        "en": "Confirm that complaint {public_id} is fixed and close it.",
        "mr": "तक्रार {public_id} निश्चित झाल्याची पुष्टी करा आणि ती बंद करा.",
        "hi": "पुष्टि करें कि शिकायत {public_id} ठीक हो गई है और इसे बंद करें।",
    },
    "confirm_resolution_dispute": {
        "en": "Report that complaint {public_id} is not fixed and reopen it.",
        "mr": "तक्रार {public_id} निश्चित झाली नाही असे नोंदवा आणि ती पुन्हा उघडा.",
        "hi": "बताएं कि शिकायत {public_id} ठीक नहीं हुई है और इसे फिर से खोलें।",
    },
    "update_preferences": {
        "en": "Update your assistant preferences.",
        "mr": "तुमची सहाय्यक प्राधान्ये अद्यतनित करा.",
        "hi": "अपनी सहायक प्राथमिकताएँ अपडेट करें।",
    },
    "escalate_to_human": {
        "en": "Ask for a person to review this conversation.",
        "mr": "या संभाषणाचे पुनरावलोकन करण्यासाठी व्यक्तीची विनंती करा.",
        "hi": "इस बातचीत की समीक्षा के लिए किसी व्यक्ति से अनुरोध करें।",
    },
    "start_complaint_filing": {
        "en": "Do you want to file a complaint?",
        "mr": "तुम्हाला तक्रार दाखल करायची आहे का?",
        "hi": "क्या आप शिकायत दर्ज करना चाहते हैं?",
    },
    "apply_cluster_action": {
        "en": "Apply {action} to duplicate cluster {cluster_id}.",
        "mr": "डुप्लिकेट क्लस्टर {cluster_id} वर {action} लागू करा.",
        "hi": "डुप्लिकेट क्लस्टर {cluster_id} पर {action} लागू करें।",
    },
}


def args_hash_of(args: Mapping[str, Any] | BaseModel) -> str:
    """Deterministic hash of the exact arguments of a proposed call."""
    payload = args.model_dump(mode="json") if isinstance(args, BaseModel) else dict(args)
    encoded = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def _args_context(confirmation_id: str) -> str:
    return f"pending_confirmations.args:{confirmation_id}"


def render_summary(
    tool_name: str,
    args: Mapping[str, Any],
    language: str | None,
) -> str:
    """Deterministic localized summary shown before a write is confirmed."""
    resolved = resolve_language(language)
    public_id = str(args.get("public_id", "")).strip()
    cluster_id = str(args.get("cluster_id", "")).strip()
    action = str(args.get("action", "")).strip()
    key = tool_name
    if tool_name == "submit_complaint" and args.get("filed_for_other"):
        key = "submit_complaint_other"
    elif tool_name == "confirm_resolution":
        key = "confirm_resolution_fixed" if args.get("fixed") else "confirm_resolution_dispute"
    templates = SUMMARY_TEMPLATES.get(key)
    if templates is None:
        return "Confirm this action."
    text = templates.get(resolved, templates["en"]).format(
        public_id=public_id, cluster_id=cluster_id, action=action
    )
    return mask_text(text)


async def _set_state(
    db: AsyncSession, conversation_id: str, target: str, now: datetime
) -> Conversation:
    conversation = await db.get(Conversation, conversation_id)
    if conversation is None:
        raise AppError(ErrorCode.NOT_FOUND)
    if conversation.state != target:
        try:
            transition(conversation, target, now)
        except ValueError:
            if target != ConversationState.OPEN.value:
                raise AppError(ErrorCode.CONFLICT, "The conversation is closed.") from None
    return conversation


async def expire_confirmations(
    db: AsyncSession,
    now: datetime,
    *,
    conversation_id: str | None = None,
    user_id: str | None = None,
) -> int:
    """Lazily expire pending confirmations on read/write and reopen conversations."""
    query = select(PendingConfirmation).where(
        PendingConfirmation.status == "pending",
        or_(
            PendingConfirmation.expires_at <= now,
            PendingConfirmation.created_at <= now - CONFIRMATION_TTL,
        ),
    )
    if conversation_id is not None:
        query = query.where(PendingConfirmation.conversation_id == conversation_id)
    if user_id is not None:
        query = query.where(PendingConfirmation.user_id == user_id)
    rows = list(await db.scalars(query.with_for_update()))
    for row in rows:
        if not (row.expires_at <= now or confirmation_expired(row.created_at, now)):
            continue
        row.status = "expired"
        row.consumed_at = now
        await _set_state(db, row.conversation_id, ConversationState.OPEN.value, now)
    if rows:
        await db.flush()
    return len(rows)


async def create_confirmation(
    db: AsyncSession,
    cipher: FieldCipher,
    *,
    conversation_id: str,
    user_id: str,
    tool_name: str,
    args: Mapping[str, Any],
    language: str | None,
    now: datetime | None = None,
) -> PendingConfirmation:
    timestamp = now or datetime.now(UTC)
    conversation = await db.get(Conversation, conversation_id)
    if conversation is None or conversation.subject_id != user_id:
        raise AppError(ErrorCode.NOT_FOUND)
    confirmation_id = new_ulid()
    encrypted = cipher.encrypt(
        json.dumps(dict(args), ensure_ascii=False, separators=(",", ":"), sort_keys=True),
        _args_context(confirmation_id),
    )
    row = PendingConfirmation(
        confirmation_id=confirmation_id,
        conversation_id=conversation_id,
        user_id=user_id,
        tool_name=tool_name,
        args_hash=args_hash_of(args),
        args_enc=encrypted.blob,
        args_key_id=encrypted.key_id,
        summary_text=render_summary(tool_name, args, language or conversation.language),
        expires_at=timestamp + CONFIRMATION_TTL,
        status="pending",
        created_at=timestamp,
    )
    db.add(row)
    await _set_state(db, conversation_id, ConversationState.AWAITING_CONFIRMATION.value, timestamp)
    await db.flush()
    return row


async def list_confirmations(
    db: AsyncSession,
    *,
    conversation_id: str,
    user_id: str,
    now: datetime | None = None,
    pending_only: bool = True,
) -> list[PendingConfirmation]:
    timestamp = now or datetime.now(UTC)
    await expire_confirmations(db, timestamp, conversation_id=conversation_id, user_id=user_id)
    query = select(PendingConfirmation).where(
        PendingConfirmation.conversation_id == conversation_id,
        PendingConfirmation.user_id == user_id,
    )
    if pending_only:
        query = query.where(PendingConfirmation.status == "pending")
    query = query.order_by(PendingConfirmation.created_at, PendingConfirmation.confirmation_id)
    return list(await db.scalars(query))


async def get_confirmation(
    db: AsyncSession,
    confirmation_id: str,
    *,
    user_id: str,
    now: datetime | None = None,
) -> PendingConfirmation:
    timestamp = now or datetime.now(UTC)
    await expire_confirmations(db, timestamp, user_id=user_id)
    row = await db.get(PendingConfirmation, confirmation_id)
    if row is None or row.user_id != user_id:
        raise AppError(ErrorCode.NOT_FOUND)
    return row


def decrypt_args(cipher: FieldCipher, row: PendingConfirmation) -> dict[str, Any]:
    raw = cipher.decrypt(row.args_key_id, row.args_enc, _args_context(row.confirmation_id))
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise AppError(ErrorCode.CONFLICT, "The confirmation arguments were not valid.")
    return parsed


async def validate_for_execution(
    db: AsyncSession,
    *,
    confirmation_id: str,
    user_id: str,
    tool_name: str,
    args_hash: str,
    now: datetime | None = None,
) -> PendingConfirmation:
    """Check same id, same user, same tool and matching args hash before a write."""
    timestamp = now or datetime.now(UTC)
    await expire_confirmations(db, timestamp, user_id=user_id)
    row = await db.get(PendingConfirmation, confirmation_id)
    if row is None or row.user_id != user_id or row.tool_name != tool_name:
        raise AppError(ErrorCode.NOT_FOUND)
    if row.status != "pending":
        raise AppError(ErrorCode.CONFLICT, "This confirmation is no longer valid.")
    if row.expires_at <= timestamp or confirmation_expired(row.created_at, timestamp):
        row.status = "expired"
        row.consumed_at = timestamp
        await _set_state(db, row.conversation_id, ConversationState.OPEN.value, timestamp)
        await db.flush()
        raise AppError(ErrorCode.CONFLICT, "This confirmation has expired.")
    if row.args_hash != args_hash:
        raise AppError(ErrorCode.CONFLICT, "The confirmation does not match this action.")
    return row


async def consume_confirmation(
    db: AsyncSession, confirmation_id: str, *, now: datetime | None = None
) -> PendingConfirmation:
    """Mark a validated pending confirmation confirmed exactly once."""
    timestamp = now or datetime.now(UTC)
    row = await db.get(PendingConfirmation, confirmation_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND)
    if row.status != "pending":
        raise AppError(ErrorCode.CONFLICT, "This confirmation was already used.")
    row.status = "confirmed"
    row.consumed_at = timestamp
    await _set_state(db, row.conversation_id, ConversationState.OPEN.value, timestamp)
    await db.flush()
    return row


async def decide_confirmation(
    db: AsyncSession,
    cipher: FieldCipher,
    confirmation_id: str,
    *,
    user_id: str,
    decision: str,
    now: datetime | None = None,
    expected_args_hash: str | None = None,
) -> tuple[PendingConfirmation, dict[str, Any] | None]:
    """Confirm (returns decrypted args to execute) or cancel a pending confirmation."""
    timestamp = now or datetime.now(UTC)
    row = await get_confirmation(db, confirmation_id, user_id=user_id, now=timestamp)
    if row.status != "pending":
        raise AppError(ErrorCode.CONFLICT, "This confirmation is no longer valid.")
    if row.expires_at <= timestamp or confirmation_expired(row.created_at, timestamp):
        row.status = "expired"
        row.consumed_at = timestamp
        await _set_state(db, row.conversation_id, ConversationState.OPEN.value, timestamp)
        await db.flush()
        raise AppError(ErrorCode.CONFLICT, "This confirmation has expired.")
    if decision == "cancelled":
        row.status = "cancelled"
        row.consumed_at = timestamp
        await _set_state(db, row.conversation_id, ConversationState.OPEN.value, timestamp)
        await db.flush()
        return row, None
    if decision != "confirmed":
        raise AppError(ErrorCode.VALIDATION_ERROR, "Unknown confirmation decision.")
    args = decrypt_args(cipher, row)
    if expected_args_hash is not None and row.args_hash != expected_args_hash:
        raise AppError(ErrorCode.CONFLICT, "The confirmation does not match this action.")
    return row, args
