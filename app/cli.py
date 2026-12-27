"""Operator commands. The first admin can only be created here (spec 5.4)."""

import argparse
import asyncio
import re
import sys

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import AppError, ErrorCode
from app.auth.admin_guard import add_staff, audit, count_active_admins, lock_admin_changes
from app.auth.crypto import FieldCipher, email_hash
from app.config import Settings, get_settings
from app.db.models import StaffUser
from app.db.session import create_db_engine, create_session_factory
from app.observability.logging import configure_logging


async def create_first_admin(
    db_factory: async_sessionmaker[AsyncSession],
    cipher: FieldCipher,
    settings: Settings,
    email: str,
) -> str:
    email = email.strip().lower()
    allowed = [d.lower() for d in settings.staff_email_domains]
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or (
        email.rpartition("@")[2] not in allowed
    ):
        raise AppError(ErrorCode.VALIDATION_ERROR, "Use an email in STAFF_EMAIL_DOMAINS.")
    hashed = email_hash(settings.phone_pepper, email)

    async with db_factory.begin() as db:
        await lock_admin_changes(db)
        if await count_active_admins(db):
            raise AppError(ErrorCode.CONFLICT, "An admin already exists. Use an invitation.")
        if await db.scalar(select(StaffUser.staff_id).where(StaffUser.email_hash == hashed)):
            raise AppError(ErrorCode.CONFLICT, "This email already has a staff account.")
        staff_id = await add_staff(
            db,
            cipher,
            email=email,
            email_hash=hashed,
            role="admin",
            department_id=None,
        )
        await audit(db, "first_admin_created", "SYSTEM", None, staff_id=staff_id)
    return staff_id


async def _run(email: str) -> str:
    settings = get_settings()
    configure_logging()
    engine = create_db_engine(settings.database_url)
    try:
        return await create_first_admin(
            create_session_factory(engine), FieldCipher.from_settings(settings), settings, email
        )
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    first = commands.add_parser("create-first-admin")
    first.add_argument("--email", required=True)
    args = parser.parse_args()

    try:
        staff_id = asyncio.run(_run(args.email))
    except AppError as error:
        sys.exit(error.detail)
    print(f"Admin created: {staff_id}")


if __name__ == "__main__":
    main()
