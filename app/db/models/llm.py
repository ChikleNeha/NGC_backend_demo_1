"""LLM usage accounting (spec 7.4). One row per provider call, including failures."""

from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class LLMUsage(Base):
    __tablename__ = "llm_usage"
    __table_args__ = (
        Index("ix_llm_usage_route_created", "route", "created_at"),
        Index("ix_llm_usage_complaint", "complaint_id"),
        Index("ix_llm_usage_actor_created", "actor_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    trace_id: Mapped[str | None] = mapped_column(Text)
    route: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    provider: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    actor_role: Mapped[str | None] = mapped_column(Text, nullable=True)
    tokens_in: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    tokens_out: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    tokens_cached: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    latency_ms: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    cost_estimate: Mapped[float] = mapped_column(Float, server_default=text("0"))
    cache_status: Mapped[str] = mapped_column(Text, server_default=text("'miss'"))
    outcome: Mapped[str] = mapped_column(Text, server_default=text("'ok'"))
    prompt_version: Mapped[str | None] = mapped_column(Text)
    complaint_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("complaints.complaint_id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=text("now()"))
