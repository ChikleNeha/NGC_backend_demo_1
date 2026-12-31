"""Sealed reveal grants and the staff reveal flag (Phase 7 Slice D).

Revision ID: 0026
Revises: 0025
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "staff_users",
        sa.Column(
            "can_reveal_sealed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.create_table(
        "sealed_access",
        sa.Column("access_id", sa.Text(), primary_key=True),
        sa.Column(
            "complaint_id",
            sa.Text(),
            sa.ForeignKey("complaints.complaint_id"),
            nullable=False,
        ),
        sa.Column(
            "staff_id",
            sa.Text(),
            sa.ForeignKey("staff_users.staff_id"),
            nullable=False,
        ),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False, server_default=sa.text("'text'")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column(
            "second_approver_id",
            sa.Text(),
            sa.ForeignKey("staff_users.staff_id"),
            nullable=True,
        ),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("length(reason) >= 5", name="ck_sealed_access_reason_length"),
        sa.CheckConstraint("scope IN ('text','identity')", name="ck_sealed_access_scope"),
        sa.CheckConstraint(
            "status IN ('pending_approval','active','denied','expired')",
            name="ck_sealed_access_status",
        ),
        sa.CheckConstraint(
            "second_approver_id IS NULL OR second_approver_id <> staff_id",
            name="ck_sealed_access_second_approver_distinct",
        ),
        sa.CheckConstraint(
            "scope = 'text' OR status <> 'active' OR second_approver_id IS NOT NULL",
            name="ck_sealed_access_identity_approval",
        ),
    )
    op.create_index("ix_sealed_access_complaint", "sealed_access", ["complaint_id"])
    op.create_index("ix_sealed_access_staff", "sealed_access", ["staff_id"])


def downgrade() -> None:
    op.drop_index("ix_sealed_access_staff", table_name="sealed_access")
    op.drop_index("ix_sealed_access_complaint", table_name="sealed_access")
    op.drop_table("sealed_access")
    op.drop_column("staff_users", "can_reveal_sealed")
