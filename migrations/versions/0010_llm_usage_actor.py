"""LLM usage attribution for budgets and fallback attempts (Phase 4 M2).

Revision ID: 0010
Revises: 0009
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column("llm_usage", sa.Column("provider", sa.Text(), nullable=True))
    op.add_column("llm_usage", sa.Column("actor_id", sa.Text(), nullable=True))
    op.add_column("llm_usage", sa.Column("actor_role", sa.Text(), nullable=True))
    op.create_index("ix_llm_usage_actor_created", "llm_usage", ["actor_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_llm_usage_actor_created", table_name="llm_usage")
    op.drop_column("llm_usage", "actor_role")
    op.drop_column("llm_usage", "actor_id")
    op.drop_column("llm_usage", "provider")
