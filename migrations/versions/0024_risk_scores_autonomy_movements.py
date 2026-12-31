"""Risk scores, autonomy movement cursors and cluster root-cause flag (Phase 7 Slice B).

Revision ID: 0024
Revises: 0023
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "risk_scores",
        sa.Column(
            "complaint_id",
            sa.Text(),
            sa.ForeignKey("complaints.complaint_id"),
            primary_key=True,
        ),
        sa.Column("kind", sa.Text(), primary_key=True),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("level", sa.Text(), nullable=False),
        sa.Column(
            "factors_json",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("kind IN ('sla_breach','recurrence')", name="ck_risk_scores_kind"),
        sa.CheckConstraint("score >= 0 AND score <= 1", name="ck_risk_scores_score"),
        sa.CheckConstraint("level IN ('low','medium','high')", name="ck_risk_scores_level"),
    )
    op.create_index("ix_risk_scores_kind_level", "risk_scores", ["kind", "level"])

    op.add_column(
        "complaint_clusters",
        sa.Column(
            "root_cause_review_flagged",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "complaint_clusters",
        sa.Column("root_cause_review_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.add_column(
        "policy_autonomy",
        sa.Column("last_evaluated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "policy_autonomy",
        sa.Column("last_evaluated_review_id", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("policy_autonomy", "last_evaluated_review_id")
    op.drop_column("policy_autonomy", "last_evaluated_at")
    op.drop_column("complaint_clusters", "root_cause_review_at")
    op.drop_column("complaint_clusters", "root_cause_review_flagged")
    op.drop_index("ix_risk_scores_kind_level", table_name="risk_scores")
    op.drop_table("risk_scores")
