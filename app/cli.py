"""Operator commands. The first admin can only be created here (spec 5.4)."""

import argparse
import asyncio
import re
import sys

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.admin_staff import set_triage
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


async def set_triage_officer(
    db_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    email: str,
    value: bool,
) -> str:
    hashed = email_hash(settings.phone_pepper, email)
    async with db_factory.begin() as db:
        staff_id = await db.scalar(select(StaffUser.staff_id).where(StaffUser.email_hash == hashed))
        if staff_id is None:
            raise AppError(ErrorCode.NOT_FOUND, "No staff account has this email.")
        await set_triage(db, staff_id, value, actor_type="system")
    return staff_id


async def _run(args: argparse.Namespace) -> str:
    settings = get_settings()
    configure_logging()
    engine = create_db_engine(settings.database_url)
    factory = create_session_factory(engine)
    try:
        if args.command == "set-triage":
            staff_id = await set_triage_officer(factory, settings, args.email, not args.off)
            return f"Triage {'off' if args.off else 'on'}: {staff_id}"
        cipher = FieldCipher.from_settings(settings)
        staff_id = await create_first_admin(factory, cipher, settings, args.email)
        return f"Admin created: {staff_id}"
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    first = commands.add_parser("create-first-admin")
    first.add_argument("--email", required=True)
    triage = commands.add_parser("set-triage")
    triage.add_argument("--email", required=True)
    triage.add_argument("--off", action="store_true")
    args = parser.parse_args()

    try:
        message = asyncio.run(_run(args))
    except AppError as error:
        sys.exit(error.detail or error.code.value)
    print(message)


if __name__ == "__main__":
    main()
