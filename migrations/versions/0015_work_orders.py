"""Work Order and Task Management (Extension E8 / addendum A6).

The base `work_orders` table already exists (created in 0005_complaint_core and
extended in 0013_policy_snapshots). This revision extends it with the task
management columns and adds the task dependency/transfer tables.

Revision ID: 0015
Revises: 0014
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    # --- extend the existing work_orders table ---
    op.add_column("work_orders", sa.Column("task_key", sa.Text(), nullable=True))
    op.add_column("work_orders", sa.Column("title", sa.Text(), nullable=True))
    op.add_column("work_orders", sa.Column("due_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "work_orders", sa.Column("last_progress_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "work_orders",
        sa.Column("is_required", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.add_column(
        "work_orders",
        sa.Column("loop_blocked", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )

    # Work orders may be stand-alone (not tied to a complaint).
    op.alter_column("work_orders", "complaint_id", existing_type=sa.Text(), nullable=True)

    # Work orders created by routing/policy have no task key, so it stays nullable;
    # Postgres unique constraints allow multiple NULLs.
    op.create_unique_constraint("uq_work_orders_task_key", "work_orders", ["task_key"])
    op.create_index("ix_work_orders_due_at", "work_orders", ["due_at"])

    # --- new task management tables ---
    op.create_table(
        "task_dependencies",
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("depends_on_task_id", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["work_orders.task_key"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["depends_on_task_id"], ["work_orders.task_key"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("task_id", "depends_on_task_id"),
    )
    op.create_index("ix_task_dependencies_task_id", "task_dependencies", ["task_id"])
    op.create_index(
        "ix_task_dependencies_depends_on_task_id",
        "task_dependencies",
        ["depends_on_task_id"],
    )

    op.create_table(
        "task_transfers",
        sa.Column("transfer_id", sa.Text(), primary_key=True),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("from_dept", sa.Text(), nullable=False),
        sa.Column("to_department_id", sa.Text(), nullable=False),
        sa.Column("from_staff", sa.Text(), nullable=True),
        sa.Column("to_staff_id", sa.Text(), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=True),
        sa.Column("reason_hash", sa.Text(), nullable=True),
        sa.Column("progress_since_last", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["work_orders.task_key"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["from_staff"], ["staff_users.staff_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["to_staff_id"], ["staff_users.staff_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["to_department_id"], ["departments.department_id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "outcome IN ('transferred','retained','completed')",
            name="ck_task_transfers_outcome",
        ),
    )
    op.create_index("ix_task_transfers_task_id", "task_transfers", ["task_id"])


def downgrade() -> None:
    op.drop_index("ix_task_transfers_task_id", table_name="task_transfers")
    op.drop_table("task_transfers")

    op.drop_index("ix_task_dependencies_depends_on_task_id", table_name="task_dependencies")
    op.drop_index("ix_task_dependencies_task_id", table_name="task_dependencies")
    op.drop_table("task_dependencies")

    op.drop_index("ix_work_orders_due_at", table_name="work_orders")
    op.drop_constraint("uq_work_orders_task_key", "work_orders", type_="unique")
    op.drop_column("work_orders", "loop_blocked")
    op.drop_column("work_orders", "is_required")
    op.drop_column("work_orders", "last_progress_at")
    op.drop_column("work_orders", "due_at")
    op.drop_column("work_orders", "title")
    op.drop_column("work_orders", "task_key")
    op.execute("DELETE FROM work_orders WHERE complaint_id IS NULL")
    op.alter_column("work_orders", "complaint_id", existing_type=sa.Text(), nullable=False)
