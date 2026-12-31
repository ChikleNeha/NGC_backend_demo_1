from app.db.base import Base
from app.db.models import Category, Department, StaffUser


def test_only_expected_tables_are_registered() -> None:
    assert set(Base.metadata.tables) == {
        "departments",
        "categories",
        "citizens",
        "staff_users",
        "staff_departments",
        "otp_challenges",
        "sessions",
        "staff_invitations",
        "intake_sessions",
        "status_transitions",
        "complaints",
        "complaint_events",
        "promises",
        "review_items",
        "feedback",
        "work_orders",
        "historical_details",
        "outbox",
        "notifications",
        "idempotency_keys",
        "ingest_jobs",
        "llm_usage",
        "demo_clock",
        "automation_triggers",
        "security_flags",
        "policy_versions",
        "policy_departments",
        "policy_categories",
        "policy_local_rules",
        "policy_autonomy",
        "policy_fields",
        "information_requests",
        "field_answers",
        "escalation_assignments",
        "escalation_events",
        "task_dependencies",
        "task_transfers",
        "task_templates",
        "conversations",
        "conversation_turns",
        "tool_calls",
        "pending_confirmations",
        "ai_outputs",
        "evidence_items",
        "complaint_clusters",
        "cluster_members",
        "risk_scores",
        "knowledge_documents",
        "knowledge_chunks",
        "index_state",
        "index_jobs",
        "embedding_cache",
        "category_aliases",
        "closure_verifications",
        "confirmation_reminders",
        "fix_watch_links",
        "sealed_access",
        "staff_role_requests",
        "eval_cases",
        "eval_runs",
        "eval_results",
        "client_submissions",
        "reply_reminders",
        "incidents",
        "incident_complaints",
        "hotspot_proposals",
    }


def test_staff_email_is_not_stored_in_plain_text() -> None:
    columns = set(StaffUser.__table__.columns.keys())
    assert "email" not in columns
    assert {"email_hash", "email_enc", "email_key_id"} <= columns


def test_staff_reveal_column_and_sealed_access_columns() -> None:
    staff_columns = set(StaffUser.__table__.columns.keys())
    assert "can_reveal_sealed" in staff_columns
    from app.db.models import SealedAccess

    columns = set(SealedAccess.__table__.columns.keys())
    assert {
        "access_id",
        "complaint_id",
        "staff_id",
        "reason",
        "scope",
        "status",
        "second_approver_id",
        "approved_at",
        "created_at",
        "expires_at",
    } <= columns


def test_departments_has_dataset_guide_columns() -> None:
    columns = Department.__table__.columns
    assert "service_scope" in columns
    assert "contact_email_demo" in columns


def test_department_foreign_key_is_indexed() -> None:
    indexed = {
        column.name
        for index in Category.metadata.tables["categories"].indexes
        for column in index.columns
    }
    assert "responsible_department_id" in indexed
