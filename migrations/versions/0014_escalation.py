"""Escalation assignments, events and complaint fields (Extensions E7 / addendum A5).

Revision ID: 0014
Revises: 0013
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "escalation_assignments",
        sa.Column(
            "department_id",
            sa.Text(),
            sa.ForeignKey("departments.department_id"),
            primary_key=True,
        ),
        sa.Column("level", sa.SmallInteger(), primary_key=True),
        sa.Column(
            "staff_id",
            sa.Text(),
            sa.ForeignKey("staff_users.staff_id"),
            nullable=False,
        ),
        sa.CheckConstraint("level IN (0,1,2)", name="ck_escalation_assignments_level"),
    )

    op.create_table(
        "escalation_events",
        sa.Column("event_id", sa.Text(), primary_key=True),
        sa.Column(
            "complaint_id",
            sa.Text(),
            sa.ForeignKey("complaints.complaint_id"),
            nullable=False,
        ),
        sa.Column("trigger_type", sa.Text(), nullable=False),
        sa.Column("trigger_key", sa.Text(), nullable=False),
        sa.Column("level_from", sa.Integer(), nullable=False),
        sa.Column("level_to", sa.Integer(), nullable=True),
        sa.Column(
            "owner_staff_id",
            sa.Text(),
            sa.ForeignKey("staff_users.staff_id"),
            nullable=True,
        ),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("detail_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "trigger_type IN ('dispute','sla_missed','level_deadline_missed')",
            name="ck_escalation_events_trigger_type",
        ),
        sa.UniqueConstraint("trigger_key", name="uq_escalation_events_trigger_key"),
    )
    op.create_index("ix_escalation_events_complaint_id", "escalation_events", ["complaint_id"])

    op.add_column(
        "complaints",
        sa.Column(
            "escalation_level",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "complaints",
        sa.Column("escalation_due_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "complaints",
        sa.Column(
            "human_intervention_required",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("complaints", "human_intervention_required")
    op.drop_column("complaints", "escalation_due_at")
    op.drop_column("complaints", "escalation_level")
    op.drop_index("ix_escalation_events_complaint_id", table_name="escalation_events")
    op.drop_table("escalation_events")
    op.drop_table("escalation_assignments")
