"""Shared extension foundations: the demo clock row and trigger-once keys (A2)."""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, SmallInteger, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class DemoClock(Base):
    __tablename__ = "demo_clock"
    __table_args__ = (CheckConstraint("id = 1"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    offset_seconds: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    updated_by: Mapped[str | None] = mapped_column(Text)


class AutomationTrigger(Base):
    __tablename__ = "automation_triggers"

    dedupe_key: Mapped[str] = mapped_column(Text, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP)
