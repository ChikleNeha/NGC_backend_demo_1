"""Silent-citizen durable submission and reminder tables (Extensions E5 / A7)."""

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class ClientSubmission(Base):
    __tablename__ = "client_submissions"
    __table_args__ = (UniqueConstraint("complaint_id", name="uq_client_submissions_complaint"),)

    citizen_id: Mapped[str] = mapped_column(
        Text, ForeignKey("citizens.citizen_id"), primary_key=True
    )
    client_submission_id: Mapped[str] = mapped_column(Text, primary_key=True)
    complaint_id: Mapped[str] = mapped_column(Text, ForeignKey("complaints.complaint_id"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class ReplyReminder(Base):
    __tablename__ = "reply_reminders"
    __table_args__ = (
        CheckConstraint("reminder_no IN (1,2)", name="ck_reply_reminders_no"),
        CheckConstraint(
            "status IN ('pending','sent','cancelled')",
            name="ck_reply_reminders_status",
        ),
        UniqueConstraint("complaint_id", "reminder_no", name="uq_reply_reminders_complaint_no"),
        Index("ix_reply_reminders_due", "status", "due_at"),
        Index("ix_reply_reminders_complaint", "complaint_id"),
    )

    reminder_id: Mapped[str] = mapped_column(Text, primary_key=True)
    complaint_id: Mapped[str] = mapped_column(Text, ForeignKey("complaints.complaint_id"))
    reminder_no: Mapped[int] = mapped_column(SmallInteger)
    due_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    status: Mapped[str] = mapped_column(Text, server_default=text("'pending'"))
    sent_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
