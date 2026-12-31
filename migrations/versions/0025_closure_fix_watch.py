"""Closure verifier results, confirmation reminders and Fix Watcher links (Phase 7 Slice C).

Revision ID: 0025
Revises: 0024
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column("complaints", sa.Column("resolution_note_enc", sa.LargeBinary(), nullable=True))
    op.add_column("complaints", sa.Column("resolution_note_key_id", sa.Text(), nullable=True))

    op.create_table(
        "closure_verifications",
        sa.Column("verification_id", sa.Text(), primary_key=True),
        sa.Column(
            "complaint_id",
            sa.Text(),
            sa.ForeignKey("complaints.complaint_id"),
            nullable=False,
        ),
        sa.Column("attempt_key", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "reasons_json",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "model_checked",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("model_outcome", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("status IN ('passed','failed')", name="ck_closure_verifications_status"),
        sa.UniqueConstraint(
            "complaint_id", "attempt_key", name="uq_closure_verifications_complaint_attempt"
        ),
    )
    op.create_index("ix_closure_verifications_complaint", "closure_verifications", ["complaint_id"])

    op.create_table(
        "confirmation_reminders",
        sa.Column("reminder_id", sa.Text(), primary_key=True),
        sa.Column(
            "complaint_id",
            sa.Text(),
            sa.ForeignKey("complaints.complaint_id"),
            nullable=False,
        ),
        sa.Column("stage", sa.Integer(), nullable=False),
        sa.Column("outbox_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("stage > 0", name="ck_confirmation_reminders_stage"),
        sa.UniqueConstraint(
            "complaint_id", "stage", name="uq_confirmation_reminders_complaint_stage"
        ),
    )
    op.create_index(
        "ix_confirmation_reminders_complaint", "confirmation_reminders", ["complaint_id"]
    )

    op.create_table(
        "fix_watch_links",
        sa.Column("link_id", sa.Text(), primary_key=True),
        sa.Column(
            "complaint_id",
            sa.Text(),
            sa.ForeignKey("complaints.complaint_id"),
            nullable=False,
        ),
        sa.Column(
            "earlier_complaint_id",
            sa.Text(),
            sa.ForeignKey("complaints.complaint_id"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "complaint_id <> earlier_complaint_id", name="ck_fix_watch_links_distinct"
        ),
        sa.UniqueConstraint("complaint_id", "earlier_complaint_id", name="uq_fix_watch_links_pair"),
    )
    op.create_index("ix_fix_watch_links_earlier", "fix_watch_links", ["earlier_complaint_id"])
    op.create_index("ix_fix_watch_links_complaint", "fix_watch_links", ["complaint_id"])


def downgrade() -> None:
    op.drop_index("ix_fix_watch_links_complaint", table_name="fix_watch_links")
    op.drop_index("ix_fix_watch_links_earlier", table_name="fix_watch_links")
    op.drop_table("fix_watch_links")
    op.drop_index("ix_confirmation_reminders_complaint", table_name="confirmation_reminders")
    op.drop_table("confirmation_reminders")
    op.drop_index("ix_closure_verifications_complaint", table_name="closure_verifications")
    op.drop_table("closure_verifications")
    op.drop_column("complaints", "resolution_note_key_id")
    op.drop_column("complaints", "resolution_note_enc")
