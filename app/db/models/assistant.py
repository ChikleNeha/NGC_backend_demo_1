"""Assistant conversation tables: conversations, masked turns and tool calls (spec 8)."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)

CONVERSATION_STATES = (
    "'open','awaiting_clarification','awaiting_confirmation','handed_off','closed'"
)


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        CheckConstraint(f"state IN ({CONVERSATION_STATES})", name="ck_conversations_state"),
        CheckConstraint("language IN ('en','mr','hi')", name="ck_conversations_language"),
        Index("ix_conversations_subject_updated", "subject_id", "updated_at"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    subject_id: Mapped[str] = mapped_column(
        Text, ForeignKey("citizens.citizen_id", ondelete="CASCADE"), index=True
    )
    state: Mapped[str] = mapped_column(Text, server_default=text("'open'"))
    language: Mapped[str] = mapped_column(Text, server_default=text("'en'"))
    summary_text: Mapped[str | None] = mapped_column(Text)
    summary_turn_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class ConversationTurn(Base):
    __tablename__ = "conversation_turns"
    __table_args__ = (
        CheckConstraint("role IN ('user','assistant')", name="ck_conversation_turns_role"),
        Index("ix_conversation_turns_conversation", "conversation_id", "created_at"),
    )

    turn_id: Mapped[str] = mapped_column(Text, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.id", ondelete="CASCADE")
    )
    role: Mapped[str] = mapped_column(Text)
    # Masked text only. Raw user text is never stored here.
    text_masked: Mapped[str] = mapped_column(Text)
    intent: Mapped[str | None] = mapped_column(Text)
    tier: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class PendingConfirmation(Base):
    __tablename__ = "pending_confirmations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','confirmed','cancelled','expired')",
            name="ck_pending_confirmations_status",
        ),
        Index("ix_pending_confirmations_conversation", "conversation_id", "created_at"),
        Index("ix_pending_confirmations_user_status", "user_id", "status"),
    )

    confirmation_id: Mapped[str] = mapped_column(Text, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.id", ondelete="CASCADE")
    )
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("citizens.citizen_id", ondelete="CASCADE")
    )
    tool_name: Mapped[str] = mapped_column(Text)
    args_hash: Mapped[str] = mapped_column(Text)
    # Arguments are always encrypted with FieldCipher; never stored as plaintext.
    args_enc: Mapped[bytes] = mapped_column(LargeBinary)
    args_key_id: Mapped[str] = mapped_column(Text)
    summary_text: Mapped[str] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    status: Mapped[str] = mapped_column(Text, server_default=text("'pending'"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    consumed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class ToolCall(Base):
    __tablename__ = "tool_calls"
    __table_args__ = (
        CheckConstraint("status IN ('ok','error')", name="ck_tool_calls_status"),
        Index("ix_tool_calls_conversation", "conversation_id", "created_at"),
        Index("ix_tool_calls_turn", "turn_id"),
    )

    call_id: Mapped[str] = mapped_column(Text, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversations.id", ondelete="CASCADE")
    )
    turn_id: Mapped[str] = mapped_column(
        Text, ForeignKey("conversation_turns.turn_id", ondelete="CASCADE")
    )
    tool_name: Mapped[str] = mapped_column(Text)
    args_masked: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    result_masked: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(Text)
    duration_ms: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    error_code: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
