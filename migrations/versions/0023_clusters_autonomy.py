"""Duplicate clusters and per-snapshot autonomy dial (Phase 7 Slice A, spec 14.1/14.3).

Revision ID: 0023
Revises: 0022
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | None = None
depends_on: str | None = None

CLUSTER_STATUSES = "'open','confirmed','rejected','duplicate','escalated','resolved','closed'"


def upgrade() -> None:
    op.create_table(
        "complaint_clusters",
        sa.Column("cluster_id", sa.Text(), primary_key=True),
        sa.Column(
            "category_id",
            sa.Text(),
            sa.ForeignKey("categories.category_id"),
            nullable=True,
        ),
        sa.Column(
            "department_id",
            sa.Text(),
            sa.ForeignKey("departments.department_id"),
            nullable=True,
        ),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'open'")),
        sa.Column("member_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("sealed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("shared_summary", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            f"status IN ({CLUSTER_STATUSES})",
            name="ck_complaint_clusters_status",
        ),
        sa.CheckConstraint("member_count >= 0", name="ck_complaint_clusters_member_count"),
    )
    op.create_index("ix_complaint_clusters_category_id", "complaint_clusters", ["category_id"])
    op.create_index("ix_complaint_clusters_department_id", "complaint_clusters", ["department_id"])
    op.create_index(
        "ix_complaint_clusters_status_department",
        "complaint_clusters",
        ["status", "department_id"],
    )

    op.create_table(
        "cluster_members",
        sa.Column(
            "cluster_id",
            sa.Text(),
            sa.ForeignKey("complaint_clusters.cluster_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "complaint_id",
            sa.Text(),
            sa.ForeignKey("complaints.complaint_id"),
            primary_key=True,
        ),
        sa.Column(
            "added_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("unmerged_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_cluster_members_complaint", "cluster_members", ["complaint_id"])
    op.create_index(
        "ix_cluster_members_active",
        "cluster_members",
        ["cluster_id"],
        postgresql_where=sa.text("unmerged_at IS NULL"),
    )

    op.create_table(
        "policy_autonomy",
        sa.Column(
            "policy_version_id",
            sa.Text(),
            sa.ForeignKey("policy_versions.policy_version_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("department_id", sa.Text(), primary_key=True),
        sa.Column("category_id", sa.Text(), primary_key=True),
        sa.Column("level", sa.Integer(), nullable=False),
        sa.Column("ceiling", sa.Integer(), nullable=False),
        sa.Column("rule_id", sa.Text(), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("level BETWEEN 0 AND 2", name="ck_policy_autonomy_level"),
        sa.CheckConstraint("ceiling BETWEEN 0 AND 2", name="ck_policy_autonomy_ceiling"),
        sa.CheckConstraint("level <= ceiling", name="ck_policy_autonomy_ceiling_bound"),
    )


def downgrade() -> None:
    op.drop_table("policy_autonomy")
    op.drop_index("ix_cluster_members_active", table_name="cluster_members")
    op.drop_index("ix_cluster_members_complaint", table_name="cluster_members")
    op.drop_table("cluster_members")
    op.drop_index("ix_complaint_clusters_status_department", table_name="complaint_clusters")
    op.drop_index("ix_complaint_clusters_department_id", table_name="complaint_clusters")
    op.drop_index("ix_complaint_clusters_category_id", table_name="complaint_clusters")
    op.drop_table("complaint_clusters")
