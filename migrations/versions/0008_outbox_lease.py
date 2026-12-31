"""Outbox lease so the sweeper never publishes a claimed row twice (spec 15.2).

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.add_column("outbox", sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("outbox", sa.Column("lease_owner", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("outbox", "lease_owner")
    op.drop_column("outbox", "lease_until")
