"""Operator commands. The first admin can only be created here (spec 5.4)."""

import argparse
import asyncio
import re
import sys
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.admin_staff import set_triage
from app.api.errors import AppError, ErrorCode
from app.auth.admin_guard import add_staff, audit, count_active_admins, lock_admin_changes
from app.auth.crypto import FieldCipher, email_hash
from app.config import Settings, get_settings
from app.db.models import StaffUser
from app.db.session import create_db_engine, create_session_factory
from app.domain.demo import SeedReport, reset_demo, seed_demo
from app.observability.logging import configure_logging

DEFAULT_DATASETS = Path(__file__).resolve().parents[1] / "doc" / "datasets"


def _normalise_email(email: str) -> str:
    email = email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise AppError(ErrorCode.VALIDATION_ERROR, "Enter a valid email address.")
    return email


async def create_first_admin(
    db_factory: async_sessionmaker[AsyncSession],
    cipher: FieldCipher,
    settings: Settings,
    email: str,
) -> str:
    email = _normalise_email(email)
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


async def seed_demo_staff(
    db_factory: async_sessionmaker[AsyncSession],
    cipher: FieldCipher,
    settings: Settings,
    admin_email: str,
    officer_email: str,
) -> dict[str, str]:
    """Create one admin and one officer by email. Existing emails are left untouched."""
    admin_email = _normalise_email(admin_email)
    officer_email = _normalise_email(officer_email)
    if admin_email == officer_email:
        raise AppError(ErrorCode.VALIDATION_ERROR, "Use two different email addresses.")
    created: dict[str, str] = {}
    async with db_factory.begin() as db:
        await lock_admin_changes(db)
        for role, email in (("admin", admin_email), ("officer", officer_email)):
            hashed = email_hash(settings.phone_pepper, email)
            existing = await db.scalar(
                select(StaffUser.staff_id).where(StaffUser.email_hash == hashed)
            )
            if existing:
                created[role] = f"existing {existing}"
                continue
            staff_id = await add_staff(
                db,
                cipher,
                email=email,
                email_hash=hashed,
                role=role,
                department_id=None,
            )
            await audit(db, "demo_staff_seeded", "SYSTEM", None, staff_id=staff_id, role=role)
            created[role] = f"created {staff_id}"
    return created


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


def _report_line(report: SeedReport) -> str:
    return (
        "Seed complete: "
        f"departments {report.departments_ok} ok / {report.departments_rejected} rejected; "
        f"categories {report.categories_ok} ok / {report.categories_rejected} rejected; "
        f"history {report.history_ok} ok / {report.history_rejected} rejected; "
        f"demo officers {report.demo_officers}; "
        f"burst cases {report.burst_complaints}; "
        f"near-deadline {report.near_deadline_cases}; "
        f"multilingual {report.multilingual_cases}."
    )


def _run_policy_check(args: argparse.Namespace) -> int:
    from app.domain.policy_check import check_policy_cases, load_snapshot_dir

    try:
        snapshot = load_snapshot_dir(Path(args.version_dir))
        report = check_policy_cases(
            snapshot,
            Path(args.cases),
            mode=args.mode,
            sample=args.sample,
            seed=args.seed,
        )
    except (OSError, ValueError) as error:
        print(f"policy-check: {error}", file=sys.stderr)
        return 2
    print(report.render())
    return report.exit_code


async def _run(args: argparse.Namespace) -> str:
    settings = get_settings()
    configure_logging()
    engine = create_db_engine(settings.database_url)
    factory = create_session_factory(engine)
    try:
        if args.command == "set-triage":
            staff_id = await set_triage_officer(factory, settings, args.email, not args.off)
            return f"Triage {'off' if args.off else 'on'}: {staff_id}"
        if args.command == "seed-staff":
            cipher = FieldCipher.from_settings(settings)
            result = await seed_demo_staff(
                factory, cipher, settings, args.admin_email, args.officer_email
            )
            return f"Demo staff: admin {result['admin']}; officer {result['officer']}"
        if args.command == "evaluate-autonomy":
            from app.domain.autonomy import evaluate_autonomy_movements

            async with factory.begin() as db:
                autonomy_report = await evaluate_autonomy_movements(db)
            return (
                "Autonomy evaluated: "
                f"evaluated {autonomy_report.evaluated}; "
                f"promoted {autonomy_report.promoted}; "
                f"demoted {autonomy_report.demoted}; "
                f"unchanged {autonomy_report.unchanged}."
            )
        if args.command == "seed-eval":
            from app.db.models import Category
            from app.domain.eval_cases import seed_eval_cases

            async with factory.begin() as db:
                categories = list(await db.scalars(select(Category)))
                written = await seed_eval_cases(db, categories)
            return f"Eval cases seeded: {written}."
        if args.command == "hotspots":
            from app.domain.hotspots import detect_recurrence, group_incidents

            async with factory.begin() as db:
                grouped = await group_incidents(db, settings=settings)
                recurrent = await detect_recurrence(db, settings=settings)
            return (
                "Hotspots detected: "
                f"incidents created {grouped.incidents_created}; "
                f"complaints grouped {grouped.complaints_grouped}; "
                f"incidents resolved {grouped.incidents_resolved}; "
                f"proposals created {recurrent.proposals_created}."
            )
        if args.command in ("seed", "reset"):
            cipher = FieldCipher.from_settings(settings)
            datasets = Path(args.datasets) if args.datasets else DEFAULT_DATASETS
            async with factory.begin() as db:
                if args.command == "seed":
                    report = await seed_demo(
                        db,
                        datasets_dir=datasets,
                        cipher=cipher,
                        settings=settings,
                    )
                else:
                    report = await reset_demo(
                        db,
                        datasets_dir=datasets,
                        cipher=cipher,
                        settings=settings,
                    )
            return _report_line(report)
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
    demo = commands.add_parser("seed-staff")
    demo.add_argument("--admin-email", required=True)
    demo.add_argument("--officer-email", required=True)
    seed = commands.add_parser("seed")
    seed.add_argument("--datasets", default=str(DEFAULT_DATASETS))
    reset = commands.add_parser("reset")
    reset.add_argument("--datasets", default=str(DEFAULT_DATASETS))
    commands.add_parser("evaluate-autonomy")
    commands.add_parser("hotspots")
    commands.add_parser("seed-eval")
    check = commands.add_parser("policy-check")
    check.add_argument("--version-dir", required=True)
    check.add_argument("--cases", required=True)
    check.add_argument("--mode", default="both")
    check.add_argument("--sample", type=int, default=None)
    check.add_argument("--seed", type=int, default=None)
    args = parser.parse_args()

    if args.command == "policy-check":
        code = _run_policy_check(args)
        if code:
            sys.exit(code)
        return

    try:
        message = asyncio.run(_run(args))
    except AppError as error:
        sys.exit(error.detail or error.code.value)
    print(message)


if __name__ == "__main__":
    main()
