"""The shared business clock (Extensions E0).

One row in `demo_clock` holds the offset from real UTC time, so the API, workers and
beat all see the same business time. Sessions, OTP, idempotency, retention and audit
real-time fields stay on real time; only business deadlines, reminders, escalation and
due dates use `business_now`.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DemoClock

CLOCK_ID = 1
MAX_ADVANCE_DAYS = 365
MAX_ADVANCE_HOURS = MAX_ADVANCE_DAYS * 24


def real_now() -> datetime:
    """Real UTC time for sessions, OTP, idempotency, retention and audit timestamps."""
    return datetime.now(UTC)


def _check_nonnegative(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < 0:
        raise ValueError(f"{name} must be zero or more")


async def current_offset(db: AsyncSession) -> int:
    """Offset in seconds from the caller's transaction; 0 when the row is missing."""
    offset = await db.scalar(select(DemoClock.offset_seconds).where(DemoClock.id == CLOCK_ID))
    return int(offset or 0)


async def business_now(db: AsyncSession) -> datetime:
    """Real UTC now plus the stored offset, read inside the caller's transaction."""
    return real_now() + timedelta(seconds=await current_offset(db))


async def advance(
    db: AsyncSession,
    *,
    days: int = 0,
    hours: int = 0,
    updated_by: str | None = None,
) -> datetime:
    """Move the business clock forward and return the new business time.

    Validation is per call: non-negative whole days/hours, positive total, at most 365
    days. The row is upserted so concurrent first advances still create one row.
    """
    _check_nonnegative("days", days)
    _check_nonnegative("hours", hours)
    total_hours = days * 24 + hours
    if total_hours <= 0:
        raise ValueError("Advance must move the clock forward.")
    if total_hours > MAX_ADVANCE_HOURS:
        raise ValueError("Advance cannot exceed 365 days.")

    offset = total_hours * 3600
    now = real_now()
    new_offset = await db.scalar(
        insert(DemoClock)
        .values(id=CLOCK_ID, offset_seconds=offset, updated_at=now, updated_by=updated_by)
        .on_conflict_do_update(
            index_elements=[DemoClock.id],
            set_={
                "offset_seconds": DemoClock.offset_seconds + offset,
                "updated_at": now,
                "updated_by": updated_by,
            },
        )
        .returning(DemoClock.offset_seconds)
    )
    return now + timedelta(seconds=int(new_offset or 0))


async def reset(db: AsyncSession, *, updated_by: str | None = None) -> datetime:
    """Set the offset back to 0 and return real/business time."""
    now = real_now()
    statement = insert(DemoClock).values(
        id=CLOCK_ID, offset_seconds=0, updated_at=now, updated_by=updated_by
    )
    statement = statement.on_conflict_do_update(
        index_elements=[DemoClock.id],
        set_={"offset_seconds": 0, "updated_at": now, "updated_by": updated_by},
    )
    await db.execute(statement)
    return now
