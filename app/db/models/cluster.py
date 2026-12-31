"""Complaint duplicate clusters and membership (spec 14.1)."""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class ComplaintCluster(Base):
    __tablename__ = "complaint_clusters"
    __table_args__ = (
        CheckConstraint(
            "status IN ('open','confirmed','rejected','duplicate','escalated','resolved','closed')",
            name="ck_complaint_clusters_status",
        ),
        CheckConstraint("member_count >= 0", name="ck_complaint_clusters_member_count"),
        Index("ix_complaint_clusters_status_department", "status", "department_id"),
    )

    cluster_id: Mapped[str] = mapped_column(Text, primary_key=True)
    category_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("categories.category_id"), index=True
    )
    department_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("departments.department_id"), index=True
    )
    status: Mapped[str] = mapped_column(Text, server_default=text("'open'"))
    member_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    sealed: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    first_seen_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    shared_summary: Mapped[str | None] = mapped_column(Text)
    root_cause_review_flagged: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    root_cause_review_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class ClusterMember(Base):
    __tablename__ = "cluster_members"
    __table_args__ = (
        Index("ix_cluster_members_complaint", "complaint_id"),
        Index(
            "ix_cluster_members_active",
            "cluster_id",
            postgresql_where=text("unmerged_at IS NULL"),
        ),
    )

    cluster_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("complaint_clusters.cluster_id", ondelete="CASCADE"),
        primary_key=True,
    )
    complaint_id: Mapped[str] = mapped_column(
        Text, ForeignKey("complaints.complaint_id"), primary_key=True
    )
    added_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    unmerged_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
