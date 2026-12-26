"""Record how each session's token is carried.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column(
        "sessions",
        sa.Column("transport", sa.Text, nullable=False, server_default=sa.text("'cookie'")),
    )
    op.create_check_constraint(
        "ck_sessions_transport", "sessions", "transport IN ('cookie','bearer')"
    )


def downgrade() -> None:
    op.drop_column("sessions", "transport")
