"""Complaint core: intake, complaints, audit, promises, review, outbox (spec 13, 14).

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | None = None
depends_on: str | None = None

STATUSES = (
    "'draft','submitted','triaged','assigned','in_progress','awaiting_info',"
    "'resolved_pending_confirmation','closed','escalated','reopened','rejected',"
    "'flagged_for_review'"
)

# (from, to, actor, requires_reason). A copy on purpose: migrations must not change with app code.
TRANSITIONS = [
    ("draft", "submitted", "citizen", 0),
    ("draft", "submitted", "system", 0),
    ("submitted", "triaged", "agent", 0),
    ("submitted", "triaged", "system", 0),
    ("submitted", "flagged_for_review", "agent", 0),
    ("submitted", "flagged_for_review", "system", 0),
    ("triaged", "assigned", "agent", 0),
    ("triaged", "assigned", "officer", 0),
    ("triaged", "assigned", "system", 0),
    ("triaged", "flagged_for_review", "agent", 0),
    ("triaged", "flagged_for_review", "system", 0),
    ("flagged_for_review", "assigned", "officer", 0),
    ("flagged_for_review", "rejected", "officer", 1),
    ("assigned", "in_progress", "officer", 0),
    ("assigned", "escalated", "system", 0),
    ("in_progress", "awaiting_info", "officer", 0),
    ("in_progress", "resolved_pending_confirmation", "officer", 0),
    ("in_progress", "escalated", "system", 0),
    ("awaiting_info", "in_progress", "citizen", 0),
    ("awaiting_info", "in_progress", "officer", 0),
    ("resolved_pending_confirmation", "closed", "citizen", 0),
    ("resolved_pending_confirmation", "closed", "officer", 1),
    ("resolved_pending_confirmation", "reopened", "citizen", 0),
    ("closed", "reopened", "citizen", 0),
    ("reopened", "in_progress", "officer", 0),
    ("reopened", "escalated", "system", 0),
    ("escalated", "in_progress", "officer", 0),
]

FUNCTIONS = [
    """
    CREATE FUNCTION forbid_audit_change() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'audit log is append only' USING ERRCODE = 'check_violation';
    END;
    $$
    """,
    """
    CREATE FUNCTION forbid_agent_close_sensitive() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF EXISTS (
            SELECT 1 FROM complaints
            WHERE complaint_id = NEW.complaint_id AND sensitive = 1
        ) THEN
            RAISE EXCEPTION 'sensitive complaints cannot be closed by an agent or the system'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    # Remembers, for this transaction only, that a person's close event was written.
    """
    CREATE FUNCTION mark_human_close() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        PERFORM set_config(
            'cc.human_closed',
            coalesce(current_setting('cc.human_closed', true), '')
                || ',' || NEW.complaint_id || ',',
            true
        );
        RETURN NEW;
    END;
    $$
    """,
    """
    CREATE FUNCTION guard_sensitive_close() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF position(
            ',' || NEW.complaint_id || ','
            IN coalesce(current_setting('cc.human_closed', true), '')
        ) = 0 THEN
            RAISE EXCEPTION 'closing a sensitive complaint needs a human audit event'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NULL;
    END;
    $$
    """,
]

TRIGGERS = [
    "CREATE TRIGGER ev_no_change BEFORE UPDATE OR DELETE ON complaint_events "
    "FOR EACH ROW EXECUTE FUNCTION forbid_audit_change()",
    "CREATE TRIGGER ev_no_agent_close_sensitive BEFORE INSERT ON complaint_events "
    "FOR EACH ROW WHEN (NEW.to_status = 'closed' AND NEW.actor_type IN ('agent','system')) "
    "EXECUTE FUNCTION forbid_agent_close_sensitive()",
    "CREATE TRIGGER ev_mark_human_close AFTER INSERT ON complaint_events "
    "FOR EACH ROW WHEN (NEW.complaint_id IS NOT NULL AND NEW.to_status = 'closed' "
    "AND NEW.actor_type IN ('officer','admin','citizen')) "
    "EXECUTE FUNCTION mark_human_close()",
    # Deferred, so the event may be written before or after the update.
    "CREATE CONSTRAINT TRIGGER complaints_sensitive_close AFTER UPDATE ON complaints "
    "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
    "WHEN (NEW.status = 'closed' AND OLD.status <> 'closed' "
    "AND (NEW.sensitive = 1 OR OLD.sensitive = 1)) "
    "EXECUTE FUNCTION guard_sensitive_close()",
]


def _text(name: str, *args: object, null: bool = False, **kw: object) -> sa.Column:
    return sa.Column(name, sa.Text, *args, nullable=null, **kw)


def _int(name: str, default: int | None = None, null: bool = False) -> sa.Column:
    server_default = None if default is None else sa.text(str(default))
    return sa.Column(name, sa.Integer, nullable=null, server_default=server_default)


def _time(name: str, now: bool = False, null: bool = False) -> sa.Column:
    default = sa.func.now() if now else None
    return sa.Column(name, sa.DateTime(timezone=True), nullable=null, server_default=default)


def _fk(name: str, target: str, null: bool = False, **kw: object) -> sa.Column:
    return sa.Column(name, sa.Text, sa.ForeignKey(target), nullable=null, **kw)


def _index(table: str, *columns: str) -> None:
    for column in columns:
        op.create_index(f"ix_{table}_{column}", table, [column])


def upgrade() -> None:
    op.create_table(
        "intake_sessions",
        _text("session_id", primary_key=True),
        _fk("citizen_id", "citizens.citizen_id", null=True),
        _text("anon_token_hash", null=True, unique=True),
        _text("language"),
        _int("filed_for_other", 0),
        sa.Column("description_enc", sa.LargeBinary),
        _text("description_key_id", null=True),
        sa.Column("draft_json", JSONB, nullable=False, server_default=sa.text("'{}'")),
        _text("status", server_default=sa.text("'open'")),
        _time("created_at", now=True),
        _time("expires_at"),
        sa.CheckConstraint("language IN ('en','mr','hi')"),
        sa.CheckConstraint("status IN ('open','submitted','abandoned')"),
    )
    _index("intake_sessions", "citizen_id")

    transitions = op.create_table(
        "status_transitions",
        _text("from_status", primary_key=True),
        _text("to_status", primary_key=True),
        _text("actor_type", primary_key=True),
        _int("requires_reason", 0),
        sa.CheckConstraint("actor_type IN ('agent','officer','citizen','system')"),
    )
    keys = ("from_status", "to_status", "actor_type", "requires_reason")
    op.bulk_insert(transitions, [dict(zip(keys, row, strict=True)) for row in TRANSITIONS])

    op.create_table(
        "complaints",
        _text("complaint_id", primary_key=True),
        _text("public_id", unique=True),
        _fk("citizen_id", "citizens.citizen_id", null=True),
        _int("filed_by_helper", 0),
        _time("helper_consent_at", null=True),
        _text("handle", null=True),
        _text("language"),
        _text("input_mode"),
        sa.Column("text_original_enc", sa.LargeBinary, nullable=False),
        _text("text_key_id"),
        _text("text_masked"),
        _text("summary_ai", null=True),
        _fk("category_id", "categories.category_id", null=True),
        _fk("department_id", "departments.department_id", null=True),
        _text("taluka", null=True),
        _text("locality", null=True),
        _int("sensitive", 0),
        _int("identity_hidden", 0),
        _text("urgency", null=True),
        sa.Column("classifier_confidence", sa.Float),
        _text("status"),
        _time("status_changed_at", now=True),
        _fk("assigned_staff_id", "staff_users.staff_id", null=True),
        _int("discreet_messages", 1),
        _time("sla_due_at", null=True),
        _time("filed_at", now=True),
        _time("resolved_at", null=True),
        _time("closed_at", null=True),
        _int("reopened_count", 0),
        _text("data_origin", server_default=sa.text("'live'")),
        sa.CheckConstraint("language IN ('en','mr','hi')"),
        sa.CheckConstraint("input_mode IN ('voice','text','assisted')"),
        sa.CheckConstraint(f"status IN ({STATUSES})"),
        sa.CheckConstraint("data_origin IN ('live','synthetic_demo')"),
    )
    _index("complaints", "citizen_id", "category_id", "department_id", "assigned_staff_id")
    op.create_index("ix_complaints_status_department", "complaints", ["status", "department_id"])
    op.create_index("ix_complaints_place", "complaints", ["taluka", "locality", "filed_at"])
    op.create_index(
        "ix_complaints_sla_open",
        "complaints",
        ["sla_due_at"],
        postgresql_where=sa.text("status NOT IN ('closed','rejected')"),
    )

    op.create_table(
        "complaint_events",
        sa.Column("event_id", sa.BigInteger, sa.Identity(), primary_key=True),
        _fk("complaint_id", "complaints.complaint_id", null=True),
        _text("actor_type"),
        _text("actor_id", null=True),
        _text("action"),
        _text("from_status", null=True),
        _text("to_status", null=True),
        _text("reason", null=True),
        sa.Column("detail_json", JSONB),
        _text("trace_id", null=True),
        _text("agent_name", null=True),
        _text("model", null=True),
        sa.Column("confidence", sa.Float),
        _text("policy_rule", null=True),
        _time("created_at"),
        _text("prev_hash"),
        _text("hash"),
        sa.CheckConstraint("actor_type IN ('agent','officer','admin','citizen','system')"),
        sa.UniqueConstraint("complaint_id", "prev_hash", postgresql_nulls_not_distinct=True),
    )
    op.create_index(
        "ix_complaint_events_complaint", "complaint_events", ["complaint_id", "event_id"]
    )

    op.create_table(
        "promises",
        _text("promise_id", primary_key=True),
        _int("seq"),
        _fk("complaint_id", "complaints.complaint_id"),
        _text("kind"),
        _text("text"),
        _time("due_at"),
        _text("status", server_default="pending"),
        _time("resolved_at", null=True),
        _time("created_at"),
        _text("prev_hash"),
        _text("hash"),
        sa.CheckConstraint("kind IN ('assignment','first_update','resolution')"),
        sa.CheckConstraint("status IN ('pending','kept','broken')"),
        sa.UniqueConstraint("complaint_id", "seq"),
        sa.UniqueConstraint("complaint_id", "prev_hash"),
    )
    op.create_index("ix_promises_due", "promises", ["status", "due_at"])

    op.create_table(
        "review_items",
        _text("review_id", primary_key=True),
        _fk("complaint_id", "complaints.complaint_id"),
        _text("rule"),
        sa.Column("suggestion_json", JSONB, nullable=False),
        _text("confidence_label", null=True),
        sa.Column("evidence_json", JSONB),
        _text("status", server_default="open"),
        _fk("decided_by", "staff_users.staff_id", null=True),
        _time("decided_at", null=True),
        _text("decision_reason", null=True),
        _text("graph_thread_id", null=True),
        _time("created_at", now=True),
        sa.CheckConstraint("confidence_label IN ('low','medium','high')"),
        sa.CheckConstraint("status IN ('open','approved','edited','overridden')"),
        sa.CheckConstraint(
            "status <> 'overridden' OR "
            "(decision_reason IS NOT NULL AND length(decision_reason) >= 5)"
        ),
    )
    _index("review_items", "complaint_id", "decided_by")
    op.create_index(
        "ix_review_items_open",
        "review_items",
        ["created_at"],
        postgresql_where=sa.text("status = 'open'"),
    )

    op.create_table(
        "feedback",
        _text("feedback_id", primary_key=True),
        _fk("complaint_id", "complaints.complaint_id"),
        _int("confirmed_resolved"),
        _int("rating", null=True),
        _text("comment", null=True),
        _time("created_at", now=True),
        sa.CheckConstraint("rating BETWEEN 1 AND 5"),
    )
    _index("feedback", "complaint_id")

    op.create_table(
        "work_orders",
        _text("id", primary_key=True),
        _fk("complaint_id", "complaints.complaint_id"),
        _fk("department_id", "departments.department_id"),
        _fk("assignee_staff_id", "staff_users.staff_id", null=True),
        _text("status", server_default="open"),
        _time("created_at", now=True),
    )
    _index("work_orders", "complaint_id", "department_id", "assignee_staff_id")

    op.create_table(
        "historical_details",
        _fk("complaint_id", "complaints.complaint_id", primary_key=True),
        _text("resolution_text", null=True),
        _text("citizen_feedback", null=True),
        _text("resolution_actor", null=True),
        _int("ai_auto_closed", 0),
    )

    op.create_table(
        "outbox",
        _text("id", primary_key=True),
        _text("topic"),
        sa.Column("payload", JSONB, nullable=False),
        _text("status", server_default="queued"),
        _int("attempts", 0),
        _time("available_at", now=True),
        _time("created_at", now=True),
        sa.CheckConstraint("status IN ('queued','sent','failed','dead')"),
    )
    op.create_index(
        "ix_outbox_unsent",
        "outbox",
        ["available_at"],
        postgresql_where=sa.text("status IN ('queued','failed')"),
    )

    op.create_table(
        "notifications",
        _text("notification_id", primary_key=True),
        _fk("complaint_id", "complaints.complaint_id", null=True),
        _text("channel"),
        _text("recipient_type"),
        _text("recipient_id"),
        _text("template_key"),
        _text("language"),
        _int("discreet", 1),
        _text("body"),
        _text("status", server_default="queued"),
        _int("attempts", 0),
        _text("provider_ref", null=True),
        _text("error", null=True),
        _time("created_at", now=True),
        _time("sent_at", null=True),
        sa.CheckConstraint("channel IN ('sms','email','push')"),
        sa.CheckConstraint("recipient_type IN ('citizen','staff')"),
        sa.CheckConstraint("status IN ('queued','sent','failed','dead')"),
    )
    _index("notifications", "complaint_id")
    op.create_index(
        "ix_notifications_queued",
        "notifications",
        ["created_at"],
        postgresql_where=sa.text("status = 'queued'"),
    )

    op.create_table(
        "idempotency_keys",
        _text("subject_key", primary_key=True),
        _text("endpoint", primary_key=True),
        _text("idem_key", primary_key=True),
        _text("request_hash"),
        _int("status_code", null=True),
        sa.Column("response_body", JSONB),
        _time("created_at", now=True),
    )
    _index("idempotency_keys", "created_at")

    op.create_table(
        "ingest_jobs",
        _text("job_id", primary_key=True),
        _text("file_kind"),
        _text("filename"),
        _int("rows_ok", 0),
        _int("rows_rejected", 0),
        sa.Column("errors_json", JSONB),
        _fk("created_by", "staff_users.staff_id", null=True),
        _time("created_at", now=True),
        sa.CheckConstraint("file_kind IN ('categories','departments','history')"),
    )
    _index("ingest_jobs", "created_by")

    for statement in FUNCTIONS + TRIGGERS:
        op.execute(statement)


def downgrade() -> None:
    for table in (
        "ingest_jobs",
        "idempotency_keys",
        "notifications",
        "outbox",
        "historical_details",
        "work_orders",
        "feedback",
        "review_items",
        "promises",
        "complaint_events",
        "complaints",
        "status_transitions",
        "intake_sessions",
    ):
        op.drop_table(table)
    for function in (
        "guard_sensitive_close",
        "mark_human_close",
        "forbid_agent_close_sensitive",
        "forbid_audit_change",
    ):
        op.execute(f"DROP FUNCTION {function}()")
