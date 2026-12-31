"""Evaluation tables (Phase 7 Slice F).

Revision ID: 0028
Revises: 0027
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "eval_cases",
        sa.Column("case_id", sa.Text(), primary_key=True),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column(
            "expected_category_id",
            sa.Text(),
            sa.ForeignKey("categories.category_id"),
            nullable=True,
        ),
        sa.Column("expected_sensitive", sa.Integer(), nullable=False),
        sa.Column("tag", sa.Text(), nullable=True),
    )
    op.create_table(
        "eval_runs",
        sa.Column("run_id", sa.Text(), primary_key=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("metrics_json", sa.Text(), nullable=True),
    )
    op.create_table(
        "eval_results",
        sa.Column(
            "run_id",
            sa.Text(),
            sa.ForeignKey("eval_runs.run_id"),
            primary_key=True,
        ),
        sa.Column(
            "case_id",
            sa.Text(),
            sa.ForeignKey("eval_cases.case_id"),
            primary_key=True,
        ),
        sa.Column("predicted_category_id", sa.Text(), nullable=True),
        sa.Column("predicted_sensitive", sa.Integer(), nullable=True),
        sa.Column("correct", sa.Integer(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("trace_id", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("eval_results")
    op.drop_table("eval_runs")
    op.drop_table("eval_cases")
