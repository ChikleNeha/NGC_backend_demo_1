"""Transparent code-only risk scores (spec 14.2)."""

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Float, ForeignKey, Index, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class RiskScore(Base):
    __tablename__ = "risk_scores"
    __table_args__ = (
        CheckConstraint("kind IN ('sla_breach','recurrence')", name="ck_risk_scores_kind"),
        CheckConstraint("score >= 0 AND score <= 1", name="ck_risk_scores_score"),
        CheckConstraint("level IN ('low','medium','high')", name="ck_risk_scores_level"),
        Index("ix_risk_scores_kind_level", "kind", "level"),
    )

    complaint_id: Mapped[str] = mapped_column(
        Text, ForeignKey("complaints.complaint_id"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    score: Mapped[float] = mapped_column(Float)
    level: Mapped[str] = mapped_column(Text)
    factors_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    computed_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
