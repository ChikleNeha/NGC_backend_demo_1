"""Complaint tables: intake, complaints, audit, promises and review (spec 13, 14)."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.models.search import HalfVector
from app.domain.state_machine import Status

TIMESTAMP = DateTime(timezone=True)
STATUS_LIST = ",".join(f"'{s.value}'" for s in Status)
OPEN_COMPLAINT = text("status NOT IN ('closed','rejected')")


class IntakeSession(Base):
    __tablename__ = "intake_sessions"
    __table_args__ = (
        CheckConstraint("language IN ('en','mr','hi')"),
        CheckConstraint("status IN ('open','submitted','abandoned')"),
    )

    session_id: Mapped[str] = mapped_column(Text, primary_key=True)
    citizen_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("citizens.citizen_id"), index=True
    )
    anon_token_hash: Mapped[str | None] = mapped_column(Text, unique=True)
    language: Mapped[str] = mapped_column(Text)
    filed_for_other: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    # The free text description is encrypted. draft_json holds only structured fields.
    description_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    description_key_id: Mapped[str | None] = mapped_column(Text)
    draft_json: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'open'"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP)


class StatusTransition(Base):
    __tablename__ = "status_transitions"
    __table_args__ = (CheckConstraint("actor_type IN ('agent','officer','citizen','system')"),)

    from_status: Mapped[str] = mapped_column(Text, primary_key=True)
    to_status: Mapped[str] = mapped_column(Text, primary_key=True)
    actor_type: Mapped[str] = mapped_column(Text, primary_key=True)
    requires_reason: Mapped[int] = mapped_column(Integer, server_default=text("0"))


class Complaint(Base):
    __tablename__ = "complaints"
    __table_args__ = (
        CheckConstraint("language IN ('en','mr','hi')"),
        CheckConstraint("input_mode IN ('voice','text','assisted')"),
        CheckConstraint(f"status IN ({STATUS_LIST})"),
        CheckConstraint("data_origin IN ('live','synthetic_demo')"),
        Index("ix_complaints_status_department", "status", "department_id"),
        Index("ix_complaints_place", "taluka", "locality", "filed_at"),
        Index("ix_complaints_sla_open", "sla_due_at", postgresql_where=OPEN_COMPLAINT),
        Index(
            "ix_complaints_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "halfvec_cosine_ops"},
            postgresql_with={"m": 16, "ef_construction": 64},
        ),
        Index("ix_complaints_tsv_gin", "tsv", postgresql_using="gin"),
        Index(
            "ix_complaints_text_masked_trgm",
            "text_masked",
            postgresql_using="gin",
            postgresql_ops={"text_masked": "gin_trgm_ops"},
        ),
    )

    complaint_id: Mapped[str] = mapped_column(Text, primary_key=True)
    public_id: Mapped[str] = mapped_column(Text, unique=True)
    citizen_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("citizens.citizen_id"), index=True
    )
    filed_by_helper: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    helper_consent_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    handle: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str] = mapped_column(Text)
    input_mode: Mapped[str] = mapped_column(Text)
    text_original_enc: Mapped[bytes] = mapped_column(LargeBinary)
    text_key_id: Mapped[str] = mapped_column(Text)
    text_masked: Mapped[str] = mapped_column(Text)
    summary_ai: Mapped[str | None] = mapped_column(Text)
    category_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("categories.category_id"), index=True
    )
    department_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("departments.department_id"), index=True
    )
    taluka: Mapped[str | None] = mapped_column(Text)
    locality: Mapped[str | None] = mapped_column(Text)
    sensitive: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    identity_hidden: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    urgency: Mapped[str | None] = mapped_column(Text)
    classifier_confidence: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(Text)
    status_changed_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    assigned_staff_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("staff_users.staff_id"), index=True
    )
    discreet_messages: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    sla_due_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    filed_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    resolved_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    closed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    # Resolution note is stored encrypted (and masked before encryption), never raw.
    resolution_note_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    resolution_note_key_id: Mapped[str | None] = mapped_column(Text)
    reopened_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    data_origin: Mapped[str] = mapped_column(Text, server_default=text("'live'"))
    policy_version_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("policy_versions.policy_version_id"), index=True
    )
    escalation_level: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    escalation_due_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    human_intervention_required: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # Search/index columns (spec 11.1). Embedding is of masked text only.
    embedding: Mapped[str | None] = mapped_column(HalfVector(), nullable=True)
    embedding_hash: Mapped[str | None] = mapped_column(Text)
    embedding_model: Mapped[str | None] = mapped_column(Text)
    tsv: Mapped[Any] = mapped_column(
        TSVECTOR,
        Computed(
            "to_tsvector(CASE WHEN language = 'en' THEN 'english'::regconfig"
            " ELSE 'simple'::regconfig END, coalesce(text_masked, ''))",
            persisted=True,
        ),
    )


class ComplaintEvent(Base):
    """Append only, hash chained per complaint. NULL complaint_id is its own chain."""

    __tablename__ = "complaint_events"
    __table_args__ = (
        CheckConstraint("actor_type IN ('agent','officer','admin','citizen','system')"),
        # Stops two writers from forking a chain.
        UniqueConstraint("complaint_id", "prev_hash", postgresql_nulls_not_distinct=True),
        Index("ix_complaint_events_complaint", "complaint_id", "event_id"),
    )

    event_id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    complaint_id: Mapped[str | None] = mapped_column(Text, ForeignKey("complaints.complaint_id"))
    actor_type: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    from_status: Mapped[str | None] = mapped_column(Text)
    to_status: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    detail_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    trace_id: Mapped[str | None] = mapped_column(Text)
    agent_name: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Float)
    policy_rule: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP)  # set by code, it is hashed
    prev_hash: Mapped[str] = mapped_column(Text)
    hash: Mapped[str] = mapped_column(Text)


class Promise(Base):
    __tablename__ = "promises"
    __table_args__ = (
        CheckConstraint("kind IN ('assignment','first_update','resolution')"),
        CheckConstraint(
            "status IN ('pending','kept','broken','superseded')",
            name="ck_promises_status",
        ),
        UniqueConstraint("complaint_id", "seq"),
        UniqueConstraint("complaint_id", "prev_hash"),
        Index("ix_promises_due", "status", "due_at"),
    )

    promise_id: Mapped[str] = mapped_column(Text, primary_key=True)
    seq: Mapped[int] = mapped_column(Integer)
    complaint_id: Mapped[str] = mapped_column(Text, ForeignKey("complaints.complaint_id"))
    kind: Mapped[str] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    due_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    status: Mapped[str] = mapped_column(Text, server_default="pending")
    resolved_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP)  # set by code
    prev_hash: Mapped[str] = mapped_column(Text)
    hash: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)


class ReviewItem(Base):
    __tablename__ = "review_items"
    __table_args__ = (
        CheckConstraint("confidence_label IN ('low','medium','high')"),
        CheckConstraint("status IN ('open','approved','edited','overridden')"),
        CheckConstraint(
            "status <> 'overridden' OR "
            "(decision_reason IS NOT NULL AND length(decision_reason) >= 5)"
        ),
        Index("ix_review_items_open", "created_at", postgresql_where=text("status = 'open'")),
    )

    review_id: Mapped[str] = mapped_column(Text, primary_key=True)
    complaint_id: Mapped[str] = mapped_column(
        Text, ForeignKey("complaints.complaint_id"), index=True
    )
    rule: Mapped[str] = mapped_column(Text)
    suggestion_json: Mapped[dict[str, Any]] = mapped_column(JSONB)
    confidence_label: Mapped[str | None] = mapped_column(Text)
    evidence_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(Text, server_default="open")
    decided_by: Mapped[str | None] = mapped_column(
        Text, ForeignKey("staff_users.staff_id"), index=True
    )
    decided_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    decision_reason: Mapped[str | None] = mapped_column(Text)
    graph_thread_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class Feedback(Base):
    __tablename__ = "feedback"
    __table_args__ = (CheckConstraint("rating BETWEEN 1 AND 5"),)

    feedback_id: Mapped[str] = mapped_column(Text, primary_key=True)
    complaint_id: Mapped[str] = mapped_column(
        Text, ForeignKey("complaints.complaint_id"), index=True
    )
    confirmed_resolved: Mapped[int] = mapped_column(Integer)
    rating: Mapped[int | None] = mapped_column(Integer)
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())


class WorkOrder(Base):
    __tablename__ = "work_orders"
    __table_args__ = (
        CheckConstraint(
            "status IN ('blocked','ready','in_progress','done','cancelled','superseded')",
            name="ck_work_orders_status",
        ),
        UniqueConstraint("complaint_id", "task_key", name="uq_work_orders_complaint_task_key"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    task_key: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    due_at: Mapped[datetime | None] = mapped_column(TIMESTAMP, index=True)
    last_progress_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    is_required: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    loop_blocked: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    complaint_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("complaints.complaint_id"), index=True
    )
    department_id: Mapped[str] = mapped_column(
        Text, ForeignKey("departments.department_id"), index=True
    )
    assignee_staff_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("staff_users.staff_id"), index=True
    )
    status: Mapped[str] = mapped_column(Text, server_default=text("'ready'"))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP, server_default=func.now())
    policy_version_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("policy_versions.policy_version_id"), index=True
    )


class HistoricalDetail(Base):
    __tablename__ = "historical_details"

    complaint_id: Mapped[str] = mapped_column(
        Text, ForeignKey("complaints.complaint_id"), primary_key=True
    )
    resolution_text: Mapped[str | None] = mapped_column(Text)
    citizen_feedback: Mapped[str | None] = mapped_column(Text)
    resolution_actor: Mapped[str | None] = mapped_column(Text)
    ai_auto_closed: Mapped[int] = mapped_column(Integer, server_default=text("0"))
