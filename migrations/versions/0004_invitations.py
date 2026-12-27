"""Staff invitations and the last admin guard (spec 5.3, 5.4).

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | None = None
depends_on: str | None = None

GUARD_FUNCTION = """
CREATE FUNCTION guard_last_admin() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.role = 'admin' AND OLD.active = 1
       AND (TG_OP = 'DELETE' OR NEW.role <> 'admin' OR NEW.active <> 1) THEN
        -- Serialises admin changes. The query after it sees what earlier holders committed.
        PERFORM pg_advisory_xact_lock(hashtext('cc.admin_membership'));
        IF NOT EXISTS (
            SELECT 1 FROM staff_users
            WHERE role = 'admin' AND active = 1 AND staff_id <> OLD.staff_id
        ) THEN
            RAISE EXCEPTION 'the last active admin cannot be removed'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'ck_staff_users_last_admin';
        END IF;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$
"""


def upgrade() -> None:
    op.create_table(
        "staff_invitations",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("email_hash", sa.Text, nullable=False),
        sa.Column("email_enc", sa.LargeBinary, nullable=False),
        sa.Column("email_key_id", sa.Text, nullable=False),
        sa.Column("role", sa.Text, nullable=False),
        sa.Column("department_id", sa.Text, sa.ForeignKey("departments.department_id")),
        sa.Column("token_hash", sa.Text, nullable=False, unique=True),
        sa.Column("invited_by", sa.Text, sa.ForeignKey("staff_users.staff_id"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("role IN ('officer','admin')", name="ck_staff_invitations_role"),
        sa.CheckConstraint(
            "role = 'admin' OR department_id IS NOT NULL",
            name="ck_staff_invitations_officer_department",
        ),
    )
    for column in ("email_hash", "department_id", "invited_by"):
        op.create_index(f"ix_staff_invitations_{column}", "staff_invitations", [column])

    op.execute(GUARD_FUNCTION)
    op.execute(
        "CREATE TRIGGER staff_users_last_admin BEFORE UPDATE OR DELETE ON staff_users "
        "FOR EACH ROW EXECUTE FUNCTION guard_last_admin()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER staff_users_last_admin ON staff_users")
    op.execute("DROP FUNCTION guard_last_admin()")
    op.drop_table("staff_invitations")
