"""Staff assistant AI outputs (spec 9.2: draft_reply saved as ai_outputs).

Revision ID: 0018
Revises: 0017
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "ai_outputs",
        sa.Column("output_id", sa.Text(), primary_key=True),
        sa.Column(
            "complaint_id",
            sa.Text(),
            sa.ForeignKey("complaints.complaint_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("text_masked", sa.Text(), nullable=False),
        sa.Column("ai_label", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column(
            "source_ids",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "created_by",
            sa.Text(),
            sa.ForeignKey("staff_users.staff_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("kind IN ('case_summary','draft_reply')", name="ck_ai_outputs_kind"),
        sa.CheckConstraint(
            "ai_label IN ('ai_generated','ai_draft')", name="ck_ai_outputs_ai_label"
        ),
    )
    op.create_index("ix_ai_outputs_complaint", "ai_outputs", ["complaint_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_ai_outputs_complaint", table_name="ai_outputs")
    op.drop_table("ai_outputs")
