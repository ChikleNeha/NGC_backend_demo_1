"""Escalation assignments and events (Extensions E7 / addendum A5)."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class EscalationAssignment(Base):
    __tablename__ = "escalation_assignments"
    __table_args__ = (CheckConstraint("level IN (0,1,2)", name="ck_escalation_assignments_level"),)

    department_id: Mapped[str] = mapped_column(
        Text, ForeignKey("departments.department_id"), primary_key=True
    )
    level: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    staff_id: Mapped[str] = mapped_column(Text, ForeignKey("staff_users.staff_id"))


class EscalationEvent(Base):
    __tablename__ = "escalation_events"
    __table_args__ = (
        CheckConstraint(
            "trigger_type IN ('dispute','sla_missed','level_deadline_missed')",
            name="ck_escalation_events_trigger_type",
        ),
        UniqueConstraint("trigger_key", name="uq_escalation_events_trigger_key"),
        Index("ix_escalation_events_complaint_id", "complaint_id"),
    )

    event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    complaint_id: Mapped[str] = mapped_column(Text, ForeignKey("complaints.complaint_id"))
    trigger_type: Mapped[str] = mapped_column(Text)
    trigger_key: Mapped[str] = mapped_column(Text)
    level_from: Mapped[int] = mapped_column(Integer)
    level_to: Mapped[int | None] = mapped_column(Integer)
    owner_staff_id: Mapped[str | None] = mapped_column(Text, ForeignKey("staff_users.staff_id"))
    due_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    detail_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP)
