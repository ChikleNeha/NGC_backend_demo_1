"""Security flags for adversarial input detection (Extensions E2 / addendum A4)."""

from datetime import datetime

from sqlalchemy import REAL, Boolean, CheckConstraint, DateTime, Index, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)
SOURCE_TYPES = (
    "intake",
    "complaint",
    "assistant",
    "retrieved_case",
    "evidence",
    "filename",
)


class SecurityFlag(Base):
    __tablename__ = "security_flags"
    __table_args__ = (
        CheckConstraint(
            "source_type IN (" + ",".join(f"'{value}'" for value in SOURCE_TYPES) + ")"
        ),
        Index("ix_security_flags_source", "source_type", "source_id"),
    )

    flag_id: Mapped[str] = mapped_column(Text, primary_key=True)
    source_type: Mapped[str] = mapped_column(Text)
    source_id: Mapped[str | None] = mapped_column(Text)
    rule_id: Mapped[str] = mapped_column(Text)
    score: Mapped[float] = mapped_column(REAL)
    text_hash: Mapped[str] = mapped_column(Text)
    confirmed_by_model: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP)
