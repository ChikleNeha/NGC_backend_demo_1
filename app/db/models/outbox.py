"""Delivery and operations tables: outbox, notifications, idempotency, ingest jobs."""

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class Outbox(Base):
    __tablename__ = "outbox"
    __table_args__ = (
        CheckConstraint("status IN ('queued','sent','failed','dead')"),
        Index(
            "ix_outbox_unsent",
            "available_at",
            postgresql_where=text("status IN ('queued','failed')"),
        ),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    topic: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)  # IDs only, never complaint text
    status: Mapped[str] = mapped_column(Text, server_default="queued")
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    available_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    # Held by a worker while it owns the row. Sweeper and tasks clear it when done.
    lease_until: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    lease_owner: Mapped[str | None] = mapped_column(Text)


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint("channel IN ('sms','email','push')"),
        CheckConstraint("recipient_type IN ('citizen','staff')"),
        CheckConstraint("status IN ('queued','sent','failed','dead')"),
        Index("ix_notifications_queued", "created_at", postgresql_where=text("status = 'queued'")),
    )

    notification_id: Mapped[str] = mapped_column(Text, primary_key=True)
    complaint_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("complaints.complaint_id"), index=True
    )
    channel: Mapped[str] = mapped_column(Text)
    recipient_type: Mapped[str] = mapped_column(Text)
    recipient_id: Mapped[str] = mapped_column(Text)
    template_key: Mapped[str] = mapped_column(Text)
    language: Mapped[str] = mapped_column(Text)
    discreet: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="queued")
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    provider_ref: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (Index("ix_idempotency_keys_created_at", "created_at"),)

    subject_key: Mapped[str] = mapped_column(Text, primary_key=True)
    endpoint: Mapped[str] = mapped_column(Text, primary_key=True)
    idem_key: Mapped[str] = mapped_column(Text, primary_key=True)
    request_hash: Mapped[str] = mapped_column(Text)
    status_code: Mapped[int | None] = mapped_column(Integer)  # NULL while in progress
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class IngestJob(Base):
    __tablename__ = "ingest_jobs"
    __table_args__ = (CheckConstraint("file_kind IN ('categories','departments','history')"),)

    job_id: Mapped[str] = mapped_column(Text, primary_key=True)
    file_kind: Mapped[str] = mapped_column(Text)
    filename: Mapped[str] = mapped_column(Text)
    rows_ok: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    rows_rejected: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    errors_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    created_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("staff_users.staff_id"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
