"""Dual-control admin role change requests (Phase 7 Slice E).

Revision ID: 0027
Revises: 0026
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0027"
down_revision: str | None = "0026"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "staff_role_requests",
        sa.Column("request_id", sa.Text(), primary_key=True),
        sa.Column(
            "target_staff_id",
            sa.Text(),
            sa.ForeignKey("staff_users.staff_id"),
            nullable=False,
        ),
        sa.Column(
            "requested_by",
            sa.Text(),
            sa.ForeignKey("staff_users.staff_id"),
            nullable=False,
        ),
        sa.Column("requested_role", sa.Text(), nullable=False),
        sa.Column("requested_active", sa.Boolean(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column(
            "second_approver_id",
            sa.Text(),
            sa.ForeignKey("staff_users.staff_id"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "requested_role IN ('officer','admin')",
            name="ck_staff_role_requests_role",
        ),
        sa.CheckConstraint(
            "status IN ('pending','approved','denied','expired')",
            name="ck_staff_role_requests_status",
        ),
        sa.CheckConstraint(
            "second_approver_id IS NULL OR second_approver_id <> requested_by",
            name="ck_staff_role_requests_distinct_approver",
        ),
        sa.CheckConstraint(
            "status <> 'approved' OR second_approver_id IS NOT NULL",
            name="ck_staff_role_requests_approved_approver",
        ),
        sa.CheckConstraint(
            "target_staff_id <> requested_by",
            name="ck_staff_role_requests_not_self",
        ),
        sa.CheckConstraint(
            "requested_active IS NULL OR requested_role = 'admin'",
            name="ck_staff_role_requests_active_admin",
        ),
    )
    op.create_index(
        "ix_staff_role_requests_target_status",
        "staff_role_requests",
        ["target_staff_id", "status"],
    )
    op.create_index(
        "ix_staff_role_requests_status_expires",
        "staff_role_requests",
        ["status", "expires_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_staff_role_requests_status_expires", table_name="staff_role_requests")
    op.drop_index("ix_staff_role_requests_target_status", table_name="staff_role_requests")
    op.drop_table("staff_role_requests")
