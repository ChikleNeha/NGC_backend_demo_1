"""Extensions and reference tables: departments, categories.

Revision ID: 0001
Revises:
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    op.create_table(
        "departments",
        sa.Column("department_id", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("jurisdiction_type", sa.Text),
        sa.Column("jurisdiction_mapping", sa.Text),
        sa.Column("contact_channel", sa.Text),
        sa.Column("webhook_id", sa.Text),
        sa.Column("active", sa.Integer, nullable=False, server_default=sa.text("1")),
        sa.Column("service_scope", sa.Text),
        sa.Column("contact_email_demo", sa.Text),
    )

    op.create_table(
        "categories",
        sa.Column("category_id", sa.Text, primary_key=True),
        sa.Column("category", sa.Text, nullable=False),
        sa.Column("subcategory", sa.Text),
        sa.Column(
            "responsible_department_id",
            sa.Text,
            sa.ForeignKey("departments.department_id"),
            nullable=False,
        ),
        sa.Column("default_assignee", sa.Text),
        sa.Column("sla_days", sa.Integer, nullable=False),
        sa.Column("sensitive", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("identity_hiding", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("priority", sa.Text),
        sa.Column(
            "auto_resolution_allowed", sa.Integer, nullable=False, server_default=sa.text("0")
        ),
        sa.CheckConstraint("sensitive = 0 OR auto_resolution_allowed = 0"),
    )
    op.create_index(
        "ix_categories_responsible_department_id", "categories", ["responsible_department_id"]
    )


def downgrade() -> None:
    op.drop_table("categories")
    op.drop_table("departments")
    op.execute("DROP EXTENSION IF EXISTS pg_trgm")
    op.execute("DROP EXTENSION IF EXISTS vector")
