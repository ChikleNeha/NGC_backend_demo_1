"""Assistant conversation core: conversations, masked turns, tool calls (spec 8.1-8.4).

Revision ID: 0016
Revises: 0015
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | None = None
depends_on: str | None = None

STATES = "'open','awaiting_clarification','awaiting_confirmation','handed_off','closed'"


def upgrade() -> None:
    op.create_table(
        "conversations",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "subject_id",
            sa.Text(),
            sa.ForeignKey("citizens.citizen_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("state", sa.Text(), nullable=False, server_default=sa.text("'open'")),
        sa.Column("language", sa.Text(), nullable=False, server_default=sa.text("'en'")),
        sa.Column("summary_text", sa.Text(), nullable=True),
        sa.Column("summary_turn_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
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
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(f"state IN ({STATES})", name="ck_conversations_state"),
        sa.CheckConstraint("language IN ('en','mr','hi')", name="ck_conversations_language"),
    )
    op.create_index("ix_conversations_subject_id", "conversations", ["subject_id"])
    op.create_index(
        "ix_conversations_subject_updated", "conversations", ["subject_id", "updated_at"]
    )

    op.create_table(
        "conversation_turns",
        sa.Column("turn_id", sa.Text(), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.Text(),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("text_masked", sa.Text(), nullable=False),
        sa.Column("intent", sa.Text(), nullable=True),
        sa.Column("tier", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("role IN ('user','assistant')", name="ck_conversation_turns_role"),
    )
    op.create_index(
        "ix_conversation_turns_conversation",
        "conversation_turns",
        ["conversation_id", "created_at"],
    )

    op.create_table(
        "tool_calls",
        sa.Column("call_id", sa.Text(), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.Text(),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "turn_id",
            sa.Text(),
            sa.ForeignKey("conversation_turns.turn_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column(
            "args_masked",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column("result_masked", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("status IN ('ok','error')", name="ck_tool_calls_status"),
    )
    op.create_index("ix_tool_calls_conversation", "tool_calls", ["conversation_id", "created_at"])
    op.create_index("ix_tool_calls_turn", "tool_calls", ["turn_id"])


def downgrade() -> None:
    op.drop_index("ix_tool_calls_turn", table_name="tool_calls")
    op.drop_index("ix_tool_calls_conversation", table_name="tool_calls")
    op.drop_table("tool_calls")

    op.drop_index("ix_conversation_turns_conversation", table_name="conversation_turns")
    op.drop_table("conversation_turns")

    op.drop_index("ix_conversations_subject_updated", table_name="conversations")
    op.drop_index("ix_conversations_subject_id", table_name="conversations")
    op.drop_table("conversations")
