"""Recurring hotspot incidents and proposals (Ext6 / A9).

Revision ID: 0030
Revises: 0029
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "incidents",
        sa.Column("incident_id", sa.Text(), primary_key=True),
        sa.Column(
            "category_id", sa.Text(), sa.ForeignKey("categories.category_id"), nullable=False
        ),
        sa.Column("taluka", sa.Text(), nullable=False),
        sa.Column("locality_norm", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'open'")),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("data_origin", sa.Text(), nullable=False, server_default=sa.text("'live'")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("status IN ('open','resolved')", name="ck_incidents_status"),
    )
    op.create_index("ix_incidents_key", "incidents", ["category_id", "taluka", "locality_norm"])
    op.create_index("ix_incidents_status", "incidents", ["status"])
    op.create_table(
        "incident_complaints",
        sa.Column(
            "incident_id",
            sa.Text(),
            sa.ForeignKey("incidents.incident_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "complaint_id",
            sa.Text(),
            sa.ForeignKey("complaints.complaint_id"),
            primary_key=True,
        ),
    )
    op.create_table(
        "hotspot_proposals",
        sa.Column("proposal_id", sa.Text(), primary_key=True),
        sa.Column(
            "category_id", sa.Text(), sa.ForeignKey("categories.category_id"), nullable=False
        ),
        sa.Column(
            "related_category_ids",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("taluka", sa.Text(), nullable=False),
        sa.Column("locality_norm", sa.Text(), nullable=True),
        sa.Column(
            "incident_ids",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "case_ids", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("recurrence_count", sa.Integer(), nullable=False),
        sa.Column("window_days", sa.Integer(), nullable=False),
        sa.Column("suggestion", sa.Text(), nullable=False),
        sa.Column("uncertainty", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'open'")),
        sa.Column("data_origin", sa.Text(), nullable=False, server_default=sa.text("'live'")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("decided_by", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "status IN ('open','accepted','rejected')", name="ck_hotspot_proposals_status"
        ),
    )
    op.create_index("ix_hotspot_proposals_status", "hotspot_proposals", ["status", "created_at"])
    op.create_index("ix_hotspot_proposals_place", "hotspot_proposals", ["taluka", "locality_norm"])


def downgrade() -> None:
    op.drop_index("ix_hotspot_proposals_place", table_name="hotspot_proposals")
    op.drop_index("ix_hotspot_proposals_status", table_name="hotspot_proposals")
    op.drop_table("hotspot_proposals")
    op.drop_table("incident_complaints")
    op.drop_index("ix_incidents_status", table_name="incidents")
    op.drop_index("ix_incidents_key", table_name="incidents")
    op.drop_table("incidents")
