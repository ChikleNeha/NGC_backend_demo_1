"""Identity tables: citizens, staff, staff departments, OTP challenges, sessions.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | None = None
depends_on: str | None = None


def _timestamp(name: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


def upgrade() -> None:
    op.create_table(
        "citizens",
        sa.Column("citizen_id", sa.Text, primary_key=True),
        sa.Column("phone_hash", sa.Text, nullable=False, unique=True),
        sa.Column("phone_enc", sa.LargeBinary, nullable=False),
        sa.Column("phone_key_id", sa.Text, nullable=False),
        sa.Column("phone_last4", sa.Text, nullable=False),
        sa.Column("email_enc", sa.LargeBinary),
        sa.Column("email_key_id", sa.Text),
        sa.Column("preferred_language", sa.Text, nullable=False, server_default=sa.text("'en'")),
        _created_at(),
        sa.CheckConstraint("preferred_language IN ('en','mr','hi')"),
    )

    op.create_table(
        "staff_users",
        sa.Column("staff_id", sa.Text, primary_key=True),
        sa.Column("email_hash", sa.Text, nullable=False, unique=True),
        sa.Column("email_enc", sa.LargeBinary, nullable=False),
        sa.Column("email_key_id", sa.Text, nullable=False),
        sa.Column("name", sa.Text),
        sa.Column("role", sa.Text, nullable=False),
        sa.Column("active", sa.Integer, nullable=False, server_default=sa.text("1")),
        _created_at(),
        sa.CheckConstraint("role IN ('officer','admin')"),
    )

    op.create_table(
        "staff_departments",
        sa.Column(
            "staff_id",
            sa.Text,
            sa.ForeignKey("staff_users.staff_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "department_id",
            sa.Text,
            sa.ForeignKey("departments.department_id"),
            primary_key=True,
        ),
    )
    op.create_index("ix_staff_departments_department_id", "staff_departments", ["department_id"])

    op.create_table(
        "otp_challenges",
        sa.Column("challenge_id", sa.Text, primary_key=True),
        sa.Column("subject_type", sa.Text, nullable=False),
        sa.Column("subject_key", sa.Text, nullable=False),
        sa.Column("purpose", sa.Text, nullable=False),
        sa.Column("code_hash", sa.Text, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        _timestamp("expires_at"),
        _timestamp("consumed_at", nullable=True),
        sa.Column("ip_hash", sa.Text),
        sa.Column("device_hash", sa.Text),
        _created_at(),
        sa.CheckConstraint("subject_type IN ('citizen','staff')"),
        sa.CheckConstraint("purpose IN ('file','track','signin','step_up')"),
    )
    op.create_index("ix_otp_challenges_subject", "otp_challenges", ["subject_key", "created_at"])

    op.create_table(
        "sessions",
        sa.Column("session_id", sa.Text, primary_key=True),
        sa.Column("subject_type", sa.Text, nullable=False),
        sa.Column("subject_id", sa.Text, nullable=False),
        sa.Column("token_hash", sa.Text, nullable=False, unique=True),
        _timestamp("expires_at"),
        _timestamp("idle_expires_at"),
        _timestamp("revoked_at", nullable=True),
        sa.Column("device_hash", sa.Text),
        sa.Column("remember", sa.Integer, nullable=False, server_default=sa.text("0")),
        _timestamp("step_up_at", nullable=True),
        _created_at(),
        sa.CheckConstraint("subject_type IN ('citizen','staff')"),
        sa.CheckConstraint("remember = 0 OR device_hash IS NOT NULL"),
    )
    op.create_index("ix_sessions_subject", "sessions", ["subject_type", "subject_id"])


def downgrade() -> None:
    op.drop_table("sessions")
    op.drop_table("otp_challenges")
    op.drop_table("staff_departments")
    op.drop_table("staff_users")
    op.drop_table("citizens")
