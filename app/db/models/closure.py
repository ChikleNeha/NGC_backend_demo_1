"""Closure verifier, confirmation reminders and Fix Watcher links (spec 14.5)."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class ClosureVerification(Base):
    __tablename__ = "closure_verifications"
    __table_args__ = (
        CheckConstraint("status IN ('passed','failed')", name="ck_closure_verifications_status"),
        UniqueConstraint(
            "complaint_id", "attempt_key", name="uq_closure_verifications_complaint_attempt"
        ),
        Index("ix_closure_verifications_complaint", "complaint_id"),
    )

    verification_id: Mapped[str] = mapped_column(Text, primary_key=True)
    complaint_id: Mapped[str] = mapped_column(Text, ForeignKey("complaints.complaint_id"))
    attempt_key: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    reasons_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    model_checked: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    model_outcome: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class ConfirmationReminder(Base):
    __tablename__ = "confirmation_reminders"
    __table_args__ = (
        CheckConstraint("stage > 0", name="ck_confirmation_reminders_stage"),
        UniqueConstraint("complaint_id", "stage", name="uq_confirmation_reminders_complaint_stage"),
        Index("ix_confirmation_reminders_complaint", "complaint_id"),
    )

    reminder_id: Mapped[str] = mapped_column(Text, primary_key=True)
    complaint_id: Mapped[str] = mapped_column(Text, ForeignKey("complaints.complaint_id"))
    stage: Mapped[int] = mapped_column(Integer)
    outbox_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class FixWatchLink(Base):
    __tablename__ = "fix_watch_links"
    __table_args__ = (
        CheckConstraint("complaint_id <> earlier_complaint_id", name="ck_fix_watch_links_distinct"),
        UniqueConstraint("complaint_id", "earlier_complaint_id", name="uq_fix_watch_links_pair"),
        Index("ix_fix_watch_links_earlier", "earlier_complaint_id"),
        Index("ix_fix_watch_links_complaint", "complaint_id"),
    )

    link_id: Mapped[str] = mapped_column(Text, primary_key=True)
    complaint_id: Mapped[str] = mapped_column(Text, ForeignKey("complaints.complaint_id"))
    earlier_complaint_id: Mapped[str] = mapped_column(Text, ForeignKey("complaints.complaint_id"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
