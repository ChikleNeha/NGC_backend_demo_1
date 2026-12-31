"""LLM usage accounting (spec 7.4).

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "llm_usage",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("trace_id", sa.Text(), nullable=True),
        sa.Column("route", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("tokens_in", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("tokens_out", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("tokens_cached", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("latency_ms", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("cost_estimate", sa.Float(), server_default=sa.text("0"), nullable=False),
        sa.Column("cache_status", sa.Text(), server_default=sa.text("'miss'"), nullable=False),
        sa.Column("outcome", sa.Text(), server_default=sa.text("'ok'"), nullable=False),
        sa.Column("prompt_version", sa.Text(), nullable=True),
        sa.Column(
            "complaint_id",
            sa.Text(),
            sa.ForeignKey("complaints.complaint_id"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_index("ix_llm_usage_route_created", "llm_usage", ["route", "created_at"])
    op.create_index("ix_llm_usage_complaint", "llm_usage", ["complaint_id"])


def downgrade() -> None:
    op.drop_index("ix_llm_usage_complaint", table_name="llm_usage")
    op.drop_index("ix_llm_usage_route_created", table_name="llm_usage")
    op.drop_table("llm_usage")
