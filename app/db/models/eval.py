"""Evaluation cases, runs and results (doc/schema.sql, spec 17)."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class EvalCase(Base):
    __tablename__ = "eval_cases"

    case_id: Mapped[str] = mapped_column(Text, primary_key=True)
    language: Mapped[str] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    expected_category_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("categories.category_id")
    )
    expected_sensitive: Mapped[int] = mapped_column(Integer)
    tag: Mapped[str | None] = mapped_column(Text)


class EvalRun(Base):
    __tablename__ = "eval_runs"

    run_id: Mapped[str] = mapped_column(Text, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    model: Mapped[str | None] = mapped_column(Text)
    metrics_json: Mapped[str | None] = mapped_column(Text)


class EvalResult(Base):
    __tablename__ = "eval_results"

    run_id: Mapped[str] = mapped_column(Text, ForeignKey("eval_runs.run_id"), primary_key=True)
    case_id: Mapped[str] = mapped_column(Text, ForeignKey("eval_cases.case_id"), primary_key=True)
    predicted_category_id: Mapped[str | None] = mapped_column(Text)
    predicted_sensitive: Mapped[int | None] = mapped_column(Integer)
    correct: Mapped[int] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    trace_id: Mapped[str | None] = mapped_column(Text)
