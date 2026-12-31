"""Evidence verification records (Ext 4).

Only metadata is stored: hashes, verdict, flags and the vision description.
Image bytes are never persisted here.
"""

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class EvidenceItem(Base):
    __tablename__ = "evidence_items"
    __table_args__ = (
        CheckConstraint("role IN ('before','after','single')"),
        CheckConstraint("verdict IN ('PLAUSIBLE','INSUFFICIENT_EVIDENCE','NEEDS_REVIEW')"),
        CheckConstraint("decision IS NULL OR decision IN ('accepted','rejected')"),
        Index("ix_evidence_items_sha256", "sha256"),
        Index("ix_evidence_items_phash", "phash"),
        Index("ix_evidence_items_complaint", "complaint_id"),
    )

    evidence_id: Mapped[str] = mapped_column(Text, primary_key=True)
    complaint_id: Mapped[str] = mapped_column(Text, ForeignKey("complaints.complaint_id"))
    role: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(Text)
    phash: Mapped[str] = mapped_column(Text)
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    captured_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    verdict: Mapped[str] = mapped_column(Text)
    flags_json: Mapped[list[dict[str, object]] | None] = mapped_column(JSONB)
    vision_json: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    sealed: Mapped[int] = mapped_column(Integer, server_default="0")
    decision: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
