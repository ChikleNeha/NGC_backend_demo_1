"""Evidence verification records (Ext 4).

Stores image hashes, verdicts, flags and the vision description only; no image
bytes.

Revision ID: 0020
Revises: 0019
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.create_table(
        "evidence_items",
        sa.Column("evidence_id", sa.Text(), nullable=False),
        sa.Column("complaint_id", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("phash", sa.Text(), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("verdict", sa.Text(), nullable=False),
        sa.Column("flags_json", postgresql.JSONB(), nullable=True),
        sa.Column("vision_json", postgresql.JSONB(), nullable=True),
        sa.Column("sealed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("decision", sa.Text(), nullable=True),
        sa.Column("decided_by", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("role IN ('before','after','single')"),
        sa.CheckConstraint("verdict IN ('PLAUSIBLE','INSUFFICIENT_EVIDENCE','NEEDS_REVIEW')"),
        sa.CheckConstraint("decision IS NULL OR decision IN ('accepted','rejected')"),
        sa.ForeignKeyConstraint(["complaint_id"], ["complaints.complaint_id"]),
        sa.PrimaryKeyConstraint("evidence_id"),
    )
    op.create_index("ix_evidence_items_complaint", "evidence_items", ["complaint_id"])
    op.create_index("ix_evidence_items_phash", "evidence_items", ["phash"])
    op.create_index("ix_evidence_items_sha256", "evidence_items", ["sha256"])


def downgrade() -> None:
    op.drop_index("ix_evidence_items_sha256", table_name="evidence_items")
    op.drop_index("ix_evidence_items_phash", table_name="evidence_items")
    op.drop_index("ix_evidence_items_complaint", table_name="evidence_items")
    op.drop_table("evidence_items")
