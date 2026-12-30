"""Assistant pending confirmations (spec 8.5) and citizen message preference.

Revision ID: 0017
Revises: 0016
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | None = None
depends_on: str | None = None

STATUSES = "'pending','confirmed','cancelled','expired'"


def upgrade() -> None:
    op.add_column(
        "citizens",
        sa.Column(
            "discreet_messages",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )

    op.create_table(
        "pending_confirmations",
        sa.Column("confirmation_id", sa.Text(), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.Text(),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.Text(),
            sa.ForeignKey("citizens.citizen_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column("args_hash", sa.Text(), nullable=False),
        sa.Column("args_enc", sa.LargeBinary(), nullable=False),
        sa.Column("args_key_id", sa.Text(), nullable=False),
        sa.Column("summary_text", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "status",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(f"status IN ({STATUSES})", name="ck_pending_confirmations_status"),
    )
    op.create_index(
        "ix_pending_confirmations_conversation",
        "pending_confirmations",
        ["conversation_id", "created_at"],
    )
    op.create_index(
        "ix_pending_confirmations_user_status",
        "pending_confirmations",
        ["user_id", "status"],
    )


def downgrade() -> None:
    op.drop_index("ix_pending_confirmations_user_status", table_name="pending_confirmations")
    op.drop_index("ix_pending_confirmations_conversation", table_name="pending_confirmations")
    op.drop_table("pending_confirmations")
    op.drop_column("citizens", "discreet_messages")
