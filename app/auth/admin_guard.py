"""Rules for changing who is staff (spec 5.4). Lock first, then count."""

import structlog
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import FieldCipher, new_ulid
from app.auth.otp import email_context
from app.db.models import StaffDepartment, StaffUser


async def lock_admin_changes(db: AsyncSession) -> None:
    """Held until the transaction ends. Take it before any row lock."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('cc.admin_membership'))"))


async def count_active_admins(db: AsyncSession) -> int:
    query = select(func.count()).select_from(StaffUser)
    found = await db.scalar(query.where(StaffUser.role == "admin", StaffUser.active == 1))
    return found or 0


async def add_staff(
    db: AsyncSession,
    cipher: FieldCipher,
    *,
    email: str,
    email_hash: str,
    role: str,
    department_id: str | None,
) -> str:
    staff_id = new_ulid()
    encrypted = cipher.encrypt(email, email_context(staff_id))
    db.add(
        StaffUser(
            staff_id=staff_id,
            email_hash=email_hash,
            email_enc=encrypted.blob,
            email_key_id=encrypted.key_id,
            role=role,
        )
    )
    await db.flush()  # the department row needs the staff row
    if department_id:
        db.add(StaffDepartment(staff_id=staff_id, department_id=department_id))
    return staff_id


async def audit(
    db: AsyncSession, action: str, actor: str, actor_id: str | None, **detail: str | None
) -> None:
    """The one place staff events are recorded. Phase 3 writes complaint_events using `db`."""
    structlog.get_logger(__name__).info(
        "audit", action=action, actor=actor, actor_id=actor_id, **detail
    )
