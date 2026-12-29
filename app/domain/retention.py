"""Retention purge (spec 20.3): expired idempotency keys and abandoned intake drafts.

Idempotency rows live 24 hours. Unsubmitted (open) intake drafts are deleted 7 days
after they were created, not after their 24 hour expiry. Submitted sessions are kept.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import delete
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import IdempotencyKey, IntakeSession

IDEMPOTENCY_TTL = timedelta(hours=24)
DRAFT_RETENTION = timedelta(days=7)


@dataclass(frozen=True)
class RetentionReport:
    idempotency_deleted: int = 0
    drafts_deleted: int = 0


async def purge_expired(db: AsyncSession, *, now: datetime | None = None) -> RetentionReport:
    """Delete rows past retention. Caller commits. Running twice deletes nothing more."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    keys = cast(
        CursorResult[Any],
        await db.execute(
            delete(IdempotencyKey).where(IdempotencyKey.created_at <= moment - IDEMPOTENCY_TTL)
        ),
    )
    drafts = cast(
        CursorResult[Any],
        await db.execute(
            delete(IntakeSession).where(
                IntakeSession.status == "open",
                IntakeSession.created_at <= moment - DRAFT_RETENTION,
            )
        ),
    )
    await db.flush()
    return RetentionReport(
        idempotency_deleted=int(keys.rowcount or 0),
        drafts_deleted=int(drafts.rowcount or 0),
    )
