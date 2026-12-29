"""Policy snapshots, validation tables and policy links (Extensions E1A / addendum A3).

Revision ID: 0013
Revises: 0012
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "policy_versions",
        sa.Column("policy_version_id", sa.Text(), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("errors_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("activated_by", sa.Text(), nullable=True),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('active','superseded','rejected')",
            name="ck_policy_versions_status",
        ),
    )
    op.create_index("ix_policy_versions_version", "policy_versions", ["version"])
    op.create_index(
        "uq_policy_versions_one_active",
        "policy_versions",
        ["status"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "uq_policy_versions_version",
        "policy_versions",
        ["version"],
        unique=True,
        postgresql_where=sa.text("status <> 'rejected'"),
    )
    op.create_index(
        "uq_policy_versions_content_hash",
        "policy_versions",
        ["content_hash"],
        unique=True,
        postgresql_where=sa.text("status <> 'rejected'"),
    )

    op.create_table(
        "policy_departments",
        sa.Column(
            "policy_version_id",
            sa.Text(),
            sa.ForeignKey("policy_versions.policy_version_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("department_id", sa.Text(), primary_key=True),
        sa.Column("department_name", sa.Text(), nullable=False),
        sa.Column("service_scope", sa.Text(), nullable=True),
        sa.Column("jurisdiction_type", sa.Text(), nullable=True),
        sa.Column("jurisdiction_mapping", sa.Text(), nullable=True),
        sa.Column("contact_email_demo", sa.Text(), nullable=True),
        sa.Column("contact_channel", sa.Text(), nullable=True),
        sa.Column("mock_webhook_id", sa.Text(), nullable=True),
        sa.Column("is_real_contact", sa.Boolean(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
    )

    op.create_table(
        "policy_categories",
        sa.Column(
            "policy_version_id",
            sa.Text(),
            sa.ForeignKey("policy_versions.policy_version_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("category_id", sa.Text(), primary_key=True),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column("subcategory", sa.Text(), nullable=True),
        sa.Column("responsible_department_id", sa.Text(), nullable=False),
        sa.Column("responsible_department", sa.Text(), nullable=True),
        sa.Column("default_assignee", sa.Text(), nullable=True),
        sa.Column("sla_days", sa.Integer(), nullable=False),
        sa.Column("sensitive", sa.Boolean(), nullable=False),
        sa.Column("identity_hiding", sa.Boolean(), nullable=False),
        sa.Column("default_priority", sa.Text(), nullable=True),
        sa.Column("auto_resolution_allowed", sa.Boolean(), nullable=False),
        sa.Column("policy_note", sa.Text(), nullable=True),
        sa.Column(
            "required_fields",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
        ),
        sa.Column("evidence_mode", sa.Text(), nullable=True),
        sa.Column("escalation_hours", sa.Text(), nullable=True),
        sa.CheckConstraint("sla_days > 0", name="ck_policy_categories_sla"),
        sa.CheckConstraint(
            "(NOT sensitive AND NOT identity_hiding) OR (NOT auto_resolution_allowed)",
            name="ck_policy_categories_safe_closure",
        ),
    )

    op.create_table(
        "policy_local_rules",
        sa.Column(
            "policy_version_id",
            sa.Text(),
            sa.ForeignKey("policy_versions.policy_version_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("category_id", sa.Text(), primary_key=True),
        sa.Column("taluka", sa.Text(), primary_key=True),
        sa.Column("department_id", sa.Text(), nullable=False),
        sa.Column("sla_days", sa.Integer(), nullable=False),
        sa.Column("require_review", sa.Boolean(), nullable=False),
        sa.CheckConstraint("sla_days > 0", name="ck_policy_local_rules_sla"),
    )

    op.create_table(
        "policy_fields",
        sa.Column(
            "policy_version_id",
            sa.Text(),
            sa.ForeignKey("policy_versions.policy_version_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("field_id", sa.Text(), primary_key=True),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("constraint", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "type IN ('text','integer','boolean','enum')",
            name="ck_policy_fields_type",
        ),
    )

    op.create_table(
        "information_requests",
        sa.Column("request_id", sa.Text(), primary_key=True),
        sa.Column(
            "complaint_id",
            sa.Text(),
            sa.ForeignKey("complaints.complaint_id"),
            nullable=False,
        ),
        sa.Column(
            "policy_version_id",
            sa.Text(),
            sa.ForeignKey("policy_versions.policy_version_id"),
            nullable=False,
        ),
        sa.Column("field_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "reason IN ('missing_required','invalid_answer','policy_change')",
            name="ck_information_requests_reason",
        ),
        sa.CheckConstraint(
            "status IN ('open','answered','cancelled')",
            name="ck_information_requests_status",
        ),
    )
    op.create_index(
        "ix_information_requests_complaint_id", "information_requests", ["complaint_id"]
    )
    op.create_index(
        "ix_information_requests_policy_version_id",
        "information_requests",
        ["policy_version_id"],
    )

    op.create_table(
        "field_answers",
        sa.Column("owner_type", sa.Text(), primary_key=True),
        sa.Column("owner_id", sa.Text(), primary_key=True),
        sa.Column("field_id", sa.Text(), primary_key=True),
        sa.Column("value_enc", sa.LargeBinary(), nullable=False),
        sa.Column("key_id", sa.Text(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "owner_type IN ('intake','complaint')",
            name="ck_field_answers_owner_type",
        ),
    )

    op.add_column(
        "complaints",
        sa.Column(
            "policy_version_id",
            sa.Text(),
            sa.ForeignKey("policy_versions.policy_version_id"),
            nullable=True,
        ),
    )
    op.create_index("ix_complaints_policy_version_id", "complaints", ["policy_version_id"])

    op.add_column(
        "work_orders",
        sa.Column(
            "policy_version_id",
            sa.Text(),
            sa.ForeignKey("policy_versions.policy_version_id"),
            nullable=True,
        ),
    )
    op.create_index("ix_work_orders_policy_version_id", "work_orders", ["policy_version_id"])
    op.create_unique_constraint(
        "uq_work_orders_complaint_policy",
        "work_orders",
        ["complaint_id", "policy_version_id"],
    )

    op.add_column("promises", sa.Column("reason", sa.Text(), nullable=True))
    op.execute(
        """
        DO $$
        DECLARE c record;
        BEGIN
            FOR c IN
                SELECT conname FROM pg_constraint
                WHERE conrelid = 'promises'::regclass
                  AND contype = 'c'
                  AND pg_get_constraintdef(oid) LIKE '%status%'
                  AND pg_get_constraintdef(oid) LIKE '%pending%'
            LOOP
                EXECUTE format('ALTER TABLE promises DROP CONSTRAINT %I', c.conname);
            END LOOP;
        END $$;
        """
    )
    op.create_check_constraint(
        "ck_promises_status",
        "promises",
        "status IN ('pending','kept','broken','superseded')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_promises_status", "promises", type_="check")
    op.create_check_constraint(
        "promises_status_legacy_check",
        "promises",
        "status IN ('pending','kept','broken')",
    )
    op.drop_column("promises", "reason")

    op.drop_constraint("uq_work_orders_complaint_policy", "work_orders", type_="unique")
    op.drop_index("ix_work_orders_policy_version_id", table_name="work_orders")
    op.drop_column("work_orders", "policy_version_id")

    op.drop_index("ix_complaints_policy_version_id", table_name="complaints")
    op.drop_column("complaints", "policy_version_id")

    op.drop_table("field_answers")
    op.drop_index("ix_information_requests_policy_version_id", table_name="information_requests")
    op.drop_index("ix_information_requests_complaint_id", table_name="information_requests")
    op.drop_table("information_requests")
    op.drop_table("policy_fields")
    op.drop_table("policy_local_rules")
    op.drop_table("policy_categories")
    op.drop_table("policy_departments")
    op.drop_index("uq_policy_versions_content_hash", table_name="policy_versions")
    op.drop_index("uq_policy_versions_version", table_name="policy_versions")
    op.drop_index("uq_policy_versions_one_active", table_name="policy_versions")
    op.drop_index("ix_policy_versions_version", table_name="policy_versions")
    op.drop_table("policy_versions")
