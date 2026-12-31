"""Client submission retry records and silent-citizen reply reminders (Ext5 / A7).

Revision ID: 0029
Revises: 0028
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "client_submissions",
        sa.Column("citizen_id", sa.Text(), sa.ForeignKey("citizens.citizen_id"), nullable=False),
        sa.Column("client_submission_id", sa.Text(), nullable=False),
        sa.Column(
            "complaint_id",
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
        sa.PrimaryKeyConstraint("citizen_id", "client_submission_id"),
        sa.UniqueConstraint("complaint_id", name="uq_client_submissions_complaint"),
    )
    op.create_table(
        "reply_reminders",
        sa.Column("reminder_id", sa.Text(), primary_key=True),
        sa.Column(
            "complaint_id",
            sa.Text(),
            sa.ForeignKey("complaints.complaint_id"),
            nullable=False,
        ),
        sa.Column("reminder_no", sa.SmallInteger(), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("reminder_no IN (1,2)", name="ck_reply_reminders_no"),
        sa.CheckConstraint(
            "status IN ('pending','sent','cancelled')",
            name="ck_reply_reminders_status",
        ),
        sa.UniqueConstraint("complaint_id", "reminder_no", name="uq_reply_reminders_complaint_no"),
    )
    op.create_index("ix_reply_reminders_due", "reply_reminders", ["status", "due_at"])
    op.create_index("ix_reply_reminders_complaint", "reply_reminders", ["complaint_id"])


def downgrade() -> None:
    op.drop_index("ix_reply_reminders_complaint", table_name="reply_reminders")
    op.drop_index("ix_reply_reminders_due", table_name="reply_reminders")
    op.drop_table("reply_reminders")
    op.drop_table("client_submissions")
