"""Policy snapshot tables, field answers and information requests (Extensions E1 / A3)."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

TIMESTAMP = DateTime(timezone=True)


class PolicyVersion(Base):
    __tablename__ = "policy_versions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active','superseded','rejected')",
            name="ck_policy_versions_status",
        ),
        Index("ix_policy_versions_version", "version"),
        Index(
            "uq_policy_versions_one_active",
            "status",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index(
            "uq_policy_versions_version",
            "version",
            unique=True,
            postgresql_where=text("status <> 'rejected'"),
        ),
        Index(
            "uq_policy_versions_content_hash",
            "content_hash",
            unique=True,
            postgresql_where=text("status <> 'rejected'"),
        ),
    )

    policy_version_id: Mapped[str] = mapped_column(Text, primary_key=True)
    version: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    errors_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    activated_by: Mapped[str | None] = mapped_column(Text)
    activated_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP)


class PolicyDepartment(Base):
    __tablename__ = "policy_departments"

    policy_version_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("policy_versions.policy_version_id", ondelete="CASCADE"),
        primary_key=True,
    )
    department_id: Mapped[str] = mapped_column(Text, primary_key=True)
    department_name: Mapped[str] = mapped_column(Text)
    service_scope: Mapped[str | None] = mapped_column(Text)
    jurisdiction_type: Mapped[str | None] = mapped_column(Text)
    jurisdiction_mapping: Mapped[str | None] = mapped_column(Text)
    contact_email_demo: Mapped[str | None] = mapped_column(Text)
    contact_channel: Mapped[str | None] = mapped_column(Text)
    mock_webhook_id: Mapped[str | None] = mapped_column(Text)
    is_real_contact: Mapped[bool] = mapped_column(Boolean)
    notes: Mapped[str | None] = mapped_column(Text)


class PolicyCategory(Base):
    __tablename__ = "policy_categories"
    __table_args__ = (
        CheckConstraint("sla_days > 0", name="ck_policy_categories_sla"),
        CheckConstraint(
            "(NOT sensitive AND NOT identity_hiding) OR (NOT auto_resolution_allowed)",
            name="ck_policy_categories_safe_closure",
        ),
    )

    policy_version_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("policy_versions.policy_version_id", ondelete="CASCADE"),
        primary_key=True,
    )
    category_id: Mapped[str] = mapped_column(Text, primary_key=True)
    category: Mapped[str] = mapped_column(Text)
    subcategory: Mapped[str | None] = mapped_column(Text)
    responsible_department_id: Mapped[str] = mapped_column(Text)
    responsible_department: Mapped[str | None] = mapped_column(Text)
    default_assignee: Mapped[str | None] = mapped_column(Text)
    sla_days: Mapped[int] = mapped_column(Integer)
    sensitive: Mapped[bool] = mapped_column(Boolean)
    identity_hiding: Mapped[bool] = mapped_column(Boolean)
    default_priority: Mapped[str | None] = mapped_column(Text)
    auto_resolution_allowed: Mapped[bool] = mapped_column(Boolean)
    policy_note: Mapped[str | None] = mapped_column(Text)
    required_fields: Mapped[list[str]] = mapped_column(ARRAY(Text))
    evidence_mode: Mapped[str | None] = mapped_column(Text)
    escalation_hours: Mapped[str | None] = mapped_column(Text)


class PolicyLocalRule(Base):
    __tablename__ = "policy_local_rules"
    __table_args__ = (CheckConstraint("sla_days > 0", name="ck_policy_local_rules_sla"),)

    policy_version_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("policy_versions.policy_version_id", ondelete="CASCADE"),
        primary_key=True,
    )
    category_id: Mapped[str] = mapped_column(Text, primary_key=True)
    taluka: Mapped[str] = mapped_column(Text, primary_key=True)
    department_id: Mapped[str] = mapped_column(Text)
    sla_days: Mapped[int] = mapped_column(Integer)
    require_review: Mapped[bool] = mapped_column(Boolean)


class PolicyAutonomy(Base):
    """Per department/category autonomy dial attached to a policy snapshot (spec 14.3)."""

    __tablename__ = "policy_autonomy"
    __table_args__ = (
        CheckConstraint("level BETWEEN 0 AND 2", name="ck_policy_autonomy_level"),
        CheckConstraint("ceiling BETWEEN 0 AND 2", name="ck_policy_autonomy_ceiling"),
        CheckConstraint("level <= ceiling", name="ck_policy_autonomy_ceiling_bound"),
    )

    policy_version_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("policy_versions.policy_version_id", ondelete="CASCADE"),
        primary_key=True,
    )
    department_id: Mapped[str] = mapped_column(Text, primary_key=True)
    category_id: Mapped[str] = mapped_column(Text, primary_key=True)
    level: Mapped[int] = mapped_column(Integer)
    ceiling: Mapped[int] = mapped_column(Integer)
    rule_id: Mapped[str] = mapped_column(Text)
    updated_by: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    last_evaluated_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    last_evaluated_review_id: Mapped[str | None] = mapped_column(Text)


class PolicyField(Base):
    __tablename__ = "policy_fields"
    __table_args__ = (
        CheckConstraint(
            "type IN ('text','integer','boolean','enum')",
            name="ck_policy_fields_type",
        ),
    )

    policy_version_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("policy_versions.policy_version_id", ondelete="CASCADE"),
        primary_key=True,
    )
    field_id: Mapped[str] = mapped_column(Text, primary_key=True)
    prompt: Mapped[str] = mapped_column(Text)
    type: Mapped[str] = mapped_column(Text)
    constraint: Mapped[str | None] = mapped_column(Text)


class InformationRequest(Base):
    __tablename__ = "information_requests"
    __table_args__ = (
        CheckConstraint(
            "reason IN ('missing_required','invalid_answer','policy_change')",
            name="ck_information_requests_reason",
        ),
        CheckConstraint(
            "status IN ('open','answered','cancelled')",
            name="ck_information_requests_status",
        ),
    )

    request_id: Mapped[str] = mapped_column(Text, primary_key=True)
    complaint_id: Mapped[str] = mapped_column(
        Text, ForeignKey("complaints.complaint_id"), index=True
    )
    policy_version_id: Mapped[str] = mapped_column(
        Text, ForeignKey("policy_versions.policy_version_id"), index=True
    )
    field_ids: Mapped[list[str]] = mapped_column(JSONB)
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    answered_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)


class FieldAnswer(Base):
    __tablename__ = "field_answers"
    __table_args__ = (
        CheckConstraint("owner_type IN ('intake','complaint')", name="ck_field_answers_owner_type"),
    )

    owner_type: Mapped[str] = mapped_column(Text, primary_key=True)
    owner_id: Mapped[str] = mapped_column(Text, primary_key=True)
    field_id: Mapped[str] = mapped_column(Text, primary_key=True)
    value_enc: Mapped[bytes] = mapped_column(LargeBinary)
    key_id: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
