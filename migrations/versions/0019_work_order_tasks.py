"""Work Order / Task Management (Extension E8 / addendum A6).

Supersedes the partial schema added in 0015 so it matches addendum A6:
- work_orders gains the task status lifecycle (``open`` rows become ``ready``) and
  allows several tasks per complaint (drops the complaint/policy and global task_key
  uniqueness constraints; adds complaint + task_key uniqueness for template idempotency).
- task_dependencies now references work_orders.id with a no-self check.
- task_transfers is rebuilt with the A6 columns (append only).
- task_templates holds seeded demo task definitions.
- complaints status changes to ``resolved_pending_confirmation`` are refused while a
  required task is not done/cancelled.

Revision ID: 0019
Revises: 0018
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | None = None
depends_on: str | None = None

WORK_ORDER_STATUSES = "'blocked','ready','in_progress','done','cancelled','superseded'"


def upgrade() -> None:
    # --- work_orders lifecycle and multiple tasks per complaint ---
    op.execute("UPDATE work_orders SET status = 'ready' WHERE status = 'open'")
    op.alter_column(
        "work_orders",
        "status",
        existing_type=sa.Text(),
        server_default=sa.text("'ready'"),
        existing_nullable=False,
    )
    # Drop the old child tables first: their FKs reference the global task_key
    # uniqueness constraint that is replaced below.
    op.drop_table("task_transfers")
    op.drop_table("task_dependencies")

    op.drop_constraint("uq_work_orders_complaint_policy", "work_orders", type_="unique")
    op.drop_constraint("uq_work_orders_task_key", "work_orders", type_="unique")
    op.create_unique_constraint(
        "uq_work_orders_complaint_task_key",
        "work_orders",
        ["complaint_id", "task_key"],
    )
    op.create_check_constraint(
        "ck_work_orders_status",
        "work_orders",
        f"status IN ({WORK_ORDER_STATUSES})",
    )

    # --- rebuild task_dependencies with work_orders.id FKs ---
    op.create_table(
        "task_dependencies",
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("depends_on_task_id", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["work_orders.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["depends_on_task_id"], ["work_orders.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("task_id", "depends_on_task_id"),
        sa.CheckConstraint("task_id <> depends_on_task_id", name="ck_task_dependencies_not_self"),
    )
    op.create_index("ix_task_dependencies_task_id", "task_dependencies", ["task_id"])
    op.create_index(
        "ix_task_dependencies_depends_on_task_id",
        "task_dependencies",
        ["depends_on_task_id"],
    )

    # --- rebuild task_transfers with A6 columns, append only ---
    op.create_table(
        "task_transfers",
        sa.Column("transfer_id", sa.Text(), primary_key=True),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("from_department_id", sa.Text(), nullable=False),
        sa.Column("to_department_id", sa.Text(), nullable=False),
        sa.Column("from_staff_id", sa.Text(), nullable=True),
        sa.Column("to_staff_id", sa.Text(), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("reason_hash", sa.Text(), nullable=True),
        sa.Column(
            "progress_since_last",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["task_id"], ["work_orders.id"], ondelete="CASCADE"),
        sa.CheckConstraint("outcome IN ('moved','blocked')", name="ck_task_transfers_outcome"),
    )
    op.create_index("ix_task_transfers_task_id", "task_transfers", ["task_id"])

    op.execute(
        """
        CREATE FUNCTION forbid_task_transfer_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'task transfer history is append only'
                USING ERRCODE = 'check_violation';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_task_transfers_append_only
        BEFORE UPDATE OR DELETE ON task_transfers
        FOR EACH ROW EXECUTE FUNCTION forbid_task_transfer_change();
        """
    )

    # --- task templates (seeded demo data, not part of policy snapshots) ---
    op.create_table(
        "task_templates",
        sa.Column("template_id", sa.Text(), primary_key=True),
        sa.Column("category_id", sa.Text(), nullable=True),
        sa.Column("task_key", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("department_id", sa.Text(), nullable=False),
        sa.Column(
            "is_required",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "depends_on",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.UniqueConstraint("category_id", "task_key", name="uq_task_templates_category_task_key"),
    )

    op.execute(
        """
        INSERT INTO task_templates
            (template_id, category_id, task_key, title, department_id, is_required, depends_on)
        VALUES
            ('TPL-C003-repair_pipe', 'C003', 'repair_pipe', 'Repair water pipeline',
             'D022', true, '[]'::jsonb),
            ('TPL-C003-inspect_light', 'C003', 'inspect_light', 'Inspect street light',
             'D005', true, '[]'::jsonb),
            ('TPL-C003-repair_road', 'C003', 'repair_road', 'Repair road',
             'D001', true, '["repair_pipe"]'::jsonb)
        ON CONFLICT (category_id, task_key) DO NOTHING
        """
    )

    # --- resolution guard: required tasks must be done/cancelled ---
    op.execute(
        """
        CREATE FUNCTION guard_open_required_tasks() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status = 'resolved_pending_confirmation'
               AND (TG_OP = 'INSERT' OR OLD.status IS DISTINCT FROM NEW.status) THEN
                IF EXISTS (
                    SELECT 1 FROM work_orders
                    WHERE complaint_id = NEW.complaint_id
                      AND is_required = true
                      AND status NOT IN ('done', 'cancelled', 'superseded')
                ) THEN
                    RAISE EXCEPTION 'open_required_tasks'
                        USING ERRCODE = 'check_violation';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_complaints_open_required_tasks
        BEFORE INSERT OR UPDATE OF status ON complaints
        FOR EACH ROW EXECUTE FUNCTION guard_open_required_tasks();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_complaints_open_required_tasks ON complaints")
    op.execute("DROP FUNCTION IF EXISTS guard_open_required_tasks()")

    op.drop_table("task_templates")

    op.execute("DROP TRIGGER IF EXISTS trg_task_transfers_append_only ON task_transfers")
    op.execute("DROP FUNCTION IF EXISTS forbid_task_transfer_change()")
    op.drop_index("ix_task_transfers_task_id", table_name="task_transfers")
    op.drop_table("task_transfers")
    op.drop_index("ix_task_dependencies_depends_on_task_id", table_name="task_dependencies")
    op.drop_index("ix_task_dependencies_task_id", table_name="task_dependencies")
    op.drop_table("task_dependencies")

    op.drop_constraint("ck_work_orders_status", "work_orders", type_="check")
    op.drop_constraint("uq_work_orders_complaint_task_key", "work_orders", type_="unique")
    op.execute("UPDATE work_orders SET status = 'open' WHERE status = 'ready'")
    op.alter_column(
        "work_orders",
        "status",
        existing_type=sa.Text(),
        server_default=sa.text("'open'"),
        existing_nullable=False,
    )
    op.create_unique_constraint("uq_work_orders_task_key", "work_orders", ["task_key"])
    op.create_unique_constraint(
        "uq_work_orders_complaint_policy",
        "work_orders",
        ["complaint_id", "policy_version_id"],
    )

    # Restore the 0015 schema so 0015's downgrade still applies cleanly.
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
