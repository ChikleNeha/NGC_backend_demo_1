"""Sealed complaint reveal grants (spec 5.8, schema.sql)."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class SealedAccess(Base):
    __tablename__ = "sealed_access"
    __table_args__ = (
        CheckConstraint("length(reason) >= 5", name="ck_sealed_access_reason_length"),
        CheckConstraint("scope IN ('text','identity')", name="ck_sealed_access_scope"),
        CheckConstraint(
            "status IN ('pending_approval','active','denied','expired')",
            name="ck_sealed_access_status",
        ),
        CheckConstraint(
            "second_approver_id IS NULL OR second_approver_id <> staff_id",
            name="ck_sealed_access_second_approver_distinct",
        ),
        CheckConstraint(
            "scope = 'text' OR status <> 'active' OR second_approver_id IS NOT NULL",
            name="ck_sealed_access_identity_approval",
        ),
        Index("ix_sealed_access_complaint", "complaint_id"),
        Index("ix_sealed_access_staff", "staff_id"),
    )

    access_id: Mapped[str] = mapped_column(Text, primary_key=True)
    complaint_id: Mapped[str] = mapped_column(
        Text, ForeignKey("complaints.complaint_id"), nullable=False
    )
    staff_id: Mapped[str] = mapped_column(Text, ForeignKey("staff_users.staff_id"), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'text'"))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'active'"))
    second_approver_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("staff_users.staff_id"), nullable=True
    )
    approved_at: Mapped[datetime | None] = mapped_column(TIMESTAMP, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP, nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP, nullable=False)
