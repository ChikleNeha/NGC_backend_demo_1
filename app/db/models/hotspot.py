"""Recurring hotspot incidents and possible root-cause proposals (Ext6 / A9)."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class Incident(Base):
    __tablename__ = "incidents"
    __table_args__ = (
        CheckConstraint("status IN ('open','resolved')", name="ck_incidents_status"),
        Index("ix_incidents_key", "category_id", "taluka", "locality_norm"),
        Index("ix_incidents_status", "status"),
    )

    incident_id: Mapped[str] = mapped_column(Text, primary_key=True)
    category_id: Mapped[str] = mapped_column(Text, ForeignKey("categories.category_id"))
    taluka: Mapped[str] = mapped_column(Text)
    locality_norm: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=text("'open'"))
    opened_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    closed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    data_origin: Mapped[str] = mapped_column(Text, server_default=text("'live'"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class IncidentComplaint(Base):
    __tablename__ = "incident_complaints"

    incident_id: Mapped[str] = mapped_column(
        Text, ForeignKey("incidents.incident_id", ondelete="CASCADE"), primary_key=True
    )
    complaint_id: Mapped[str] = mapped_column(
        Text, ForeignKey("complaints.complaint_id"), primary_key=True
    )


class HotspotProposal(Base):
    __tablename__ = "hotspot_proposals"
    __table_args__ = (
        CheckConstraint(
            "status IN ('open','accepted','rejected')", name="ck_hotspot_proposals_status"
        ),
        Index("ix_hotspot_proposals_status", "status", "created_at"),
        Index("ix_hotspot_proposals_place", "taluka", "locality_norm"),
    )

    proposal_id: Mapped[str] = mapped_column(Text, primary_key=True)
    category_id: Mapped[str] = mapped_column(Text, ForeignKey("categories.category_id"))
    related_category_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    taluka: Mapped[str] = mapped_column(Text)
    locality_norm: Mapped[str | None] = mapped_column(Text)
    incident_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    case_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)
    recurrence_count: Mapped[int] = mapped_column(Integer)
    window_days: Mapped[int] = mapped_column(Integer)
    suggestion: Mapped[str] = mapped_column(Text)
    uncertainty: Mapped[str] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=text("'open'"))
    data_origin: Mapped[str] = mapped_column(Text, server_default=text("'live'"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    decided_by: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    decision_reason: Mapped[str | None] = mapped_column(Text)
