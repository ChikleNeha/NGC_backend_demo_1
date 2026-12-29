"""Security flags for adversarial input detection (Extensions E2 / addendum A4).

Revision ID: 0012
Revises: 0011
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | None = None
depends_on: str | None = None

SOURCE_TYPES = (
    "intake",
    "complaint",
    "assistant",
    "retrieved_case",
    "evidence",
    "filename",
)


def upgrade() -> None:
    op.create_table(
        "security_flags",
        sa.Column("flag_id", sa.Text(), primary_key=True),
        sa.Column("source_type", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=True),
        sa.Column("rule_id", sa.Text(), nullable=False),
        sa.Column("score", sa.REAL(), nullable=False),
        sa.Column("text_hash", sa.Text(), nullable=False),
        sa.Column(
            "confirmed_by_model",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "source_type IN (" + ",".join(f"'{value}'" for value in SOURCE_TYPES) + ")"
        ),
    )
    op.create_index("ix_security_flags_source", "security_flags", ["source_type", "source_id"])


def downgrade() -> None:
    op.drop_index("ix_security_flags_source", table_name="security_flags")
    op.drop_table("security_flags")
