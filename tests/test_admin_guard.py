import asyncio

import pytest
from sqlalchemy import Update, delete, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import AppError
from app.auth.crypto import FieldCipher, new_ulid
from app.cli import create_first_admin
from app.config import Settings
from app.db.models.identity import StaffUser

Db = async_sessionmaker[AsyncSession]


async def add_staff(db: Db, role: str = "admin", active: int = 1) -> str:
    staff_id = new_ulid()
    async with db.begin() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=staff_id,
                email_enc=b"x",
                email_key_id="v1",
                role=role,
                active=active,
            )
        )
    return staff_id


def change(staff_id: str, **values: object) -> Update:
    return update(StaffUser).where(StaffUser.staff_id == staff_id).values(**values)


@pytest.mark.parametrize("values", [{"role": "officer"}, {"active": 0}])
async def test_last_admin_cannot_be_demoted_or_deactivated(
    db: Db, values: dict[str, object]
) -> None:
    admin = await add_staff(db)
    await add_staff(db, active=0)  # an inactive admin does not count

    with pytest.raises(IntegrityError, match="last active admin"):
        async with db.begin() as session:
            await session.execute(change(admin, **values))


async def test_last_admin_cannot_be_deleted(db: Db) -> None:
    admin = await add_staff(db)

    with pytest.raises(IntegrityError, match="last active admin"):
        async with db.begin() as session:
            await session.execute(delete(StaffUser).where(StaffUser.staff_id == admin))


async def test_other_changes_are_allowed(db: Db) -> None:
    first = await add_staff(db)
    await add_staff(db)
    officer = await add_staff(db, role="officer")

    async with db.begin() as session:
        await session.execute(change(officer, active=0))
        await session.execute(change(first, role="officer"))


async def test_one_statement_cannot_remove_all_admins(db: Db) -> None:
    await add_staff(db)
    await add_staff(db)

    with pytest.raises(IntegrityError, match="last active admin"):
        async with db.begin() as session:
            await session.execute(update(StaffUser).values(active=0))


async def test_concurrent_demotions_leave_one_admin(db: Db) -> None:
    first, second = await add_staff(db), await add_staff(db)

    async def demote_second() -> None:
        async with db.begin() as session:
            await session.execute(change(second, role="officer"))

    async with db.begin() as session:
        await session.execute(change(first, role="officer"))
        other = asyncio.create_task(demote_second())
        await asyncio.sleep(0.5)
        assert not other.done()  # waiting for the lock

    with pytest.raises(IntegrityError, match="last active admin"):
        await other


async def test_first_admin_is_created_only_once(db: Db, auth_settings: Settings) -> None:
    cipher = FieldCipher.from_settings(auth_settings)
    results = await asyncio.gather(
        create_first_admin(db, cipher, auth_settings, "a@civic.test"),
        create_first_admin(db, cipher, auth_settings, "b@civic.test"),
        return_exceptions=True,
    )
    assert sum(isinstance(r, str) for r in results) == 1
    assert sum(isinstance(r, AppError) for r in results) == 1


async def test_first_admin_needs_an_allowed_domain(db: Db, auth_settings: Settings) -> None:
    cipher = FieldCipher.from_settings(auth_settings)
    with pytest.raises(AppError):
        await create_first_admin(db, cipher, auth_settings, "a@other.test")
