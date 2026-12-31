"""Outbox sweeper and delivery (spec 15.2).

At least once: claim due rows with FOR UPDATE SKIP LOCKED and a lease, publish each
to Celery, and the task marks the row sent or failed. A live lease stops the sweeper
from publishing a row twice; when a worker dies the lease expires and the sweeper
publishes again. Handlers deduplicate on the outbox id, so every task is safe to rerun.

Retries use exponential backoff with jitter; after MAX_ATTEMPTS the row is marked dead,
kept forever and reported to the admins. Unknown or unhandled topics go dead at once
and are never marked sent.
"""

import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog import get_logger
from structlog.stdlib import BoundLogger

from app.auth.crypto import new_ulid
from app.db.models import Outbox
from app.domain.notifications import (
    NotificationSender,
    UnhandledTopicError,
    alert_dead_outbox,
    handle_outbox_topic,
)

TASK_DELIVER = "workers.deliver_outbox"
MAX_ATTEMPTS = 5
LEASE_SECONDS = 60
BATCH_SIZE = 50
BASE_BACKOFF_SECONDS = 10.0
MAX_BACKOFF_SECONDS = 3600.0

# (outbox id, topic) -> publish to the broker. Injected so tests need no broker.
Publish = Callable[[str, str], None]

log: BoundLogger = get_logger(__name__)


def queue_for_topic(topic: str) -> str:
    """Critical for alerts, notifications for messages and webhooks, default otherwise."""
    if topic.startswith("admin_alert."):
        return "critical"
    if topic.startswith(("notification.", "department.", "webhook.")):
        return "notifications"
    return "default"


def backoff_seconds(attempts: int) -> float:
    """10s, 20s, 40s ... capped at an hour, with jitter from half to full."""
    exponent = max(0, attempts - 1)
    delay = min(BASE_BACKOFF_SECONDS * (2**exponent), MAX_BACKOFF_SECONDS)
    return delay * (0.5 + secrets.randbelow(501) / 1000)


@dataclass(frozen=True)
class SweepReport:
    claimed: int = 0
    published: int = 0
    failed: int = 0
    dead: int = 0


async def claim_due(
    db: AsyncSession,
    *,
    now: datetime,
    owner: str,
    lease_seconds: int = LEASE_SECONDS,
    limit: int = BATCH_SIZE,
) -> list[Outbox]:
    """Take the lease on due rows. Concurrent sweepers skip rows someone else holds."""
    due = (
        select(Outbox.id)
        .where(
            Outbox.status.in_(("queued", "failed")),
            Outbox.available_at <= now,
            or_(Outbox.lease_until.is_(None), Outbox.lease_until <= now),
        )
        .order_by(Outbox.available_at, Outbox.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    statement = (
        update(Outbox)
        .where(Outbox.id.in_(due))
        .values(
            lease_until=now + timedelta(seconds=lease_seconds),
            lease_owner=owner,
            attempts=Outbox.attempts + 1,
        )
        .returning(Outbox)
        .execution_options(synchronize_session=False)
    )
    return list(await db.scalars(statement))


async def _locked_row(db: AsyncSession, outbox_id: str) -> Outbox | None:
    return await db.scalar(
        select(Outbox)
        .where(Outbox.id == outbox_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def fail_row(db: AsyncSession, row: Outbox, *, now: datetime, error: str) -> str:
    """Record one failed attempt in the caller's transaction. Returns 'failed' or 'dead'."""
    row.lease_until = None
    row.lease_owner = None
    log.warning(
        "outbox_attempt_failed",
        outbox_id=row.id,
        topic=row.topic,
        attempts=row.attempts,
        error=error,
    )
    if row.attempts >= MAX_ATTEMPTS:
        row.status = "dead"
        await alert_dead_outbox(db, row)
        return "dead"
    row.status = "failed"
    row.available_at = now + timedelta(seconds=backoff_seconds(row.attempts))
    return "failed"


async def sweep_outbox(
    db_factory: async_sessionmaker[AsyncSession],
    publish: Publish,
    *,
    now: datetime | None = None,
    owner: str | None = None,
    lease_seconds: int = LEASE_SECONDS,
    limit: int = BATCH_SIZE,
) -> SweepReport:
    """Claim due rows, publish each, and record publish failures. Caller-free: commits."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    owner_id = owner or f"sweeper:{new_ulid()}"
    async with db_factory.begin() as db:
        claimed = await claim_due(
            db, now=moment, owner=owner_id, lease_seconds=lease_seconds, limit=limit
        )
        work = [(row.id, row.topic) for row in claimed]

    published = failed = dead = 0
    for outbox_id, topic in work:
        try:
            publish(outbox_id, topic)
        except Exception as exc:
            outcome = ""
            async with db_factory.begin() as db:
                row = await _locked_row(db, outbox_id)
                # Only record against the lease this sweeper still holds.
                if (
                    row is not None
                    and row.status in ("queued", "failed")
                    and row.lease_owner == owner_id
                ):
                    outcome = await fail_row(db, row, now=moment, error=type(exc).__name__)
            if outcome == "dead":
                dead += 1
            elif outcome == "failed":
                failed += 1
        else:
            published += 1
    return SweepReport(claimed=len(work), published=published, failed=failed, dead=dead)


async def deliver_outbox_row(
    db_factory: async_sessionmaker[AsyncSession],
    outbox_id: str,
    *,
    now: datetime | None = None,
    sender: NotificationSender | None = None,
) -> str:
    """Run the handler for one outbox row. Returns 'sent', 'failed', 'dead' or 'skipped'.

    Safe to call again for the same id: rows already sent or dead are skipped, and
    handlers derive notification ids from the outbox id so nothing is sent twice.
    """
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    async with db_factory.begin() as db:
        row = await _locked_row(db, outbox_id)
        if row is None or row.status not in ("queued", "failed"):
            return "skipped"
        try:
            async with db.begin_nested():
                await handle_outbox_topic(db, row, sender=sender)
        except UnhandledTopicError as exc:
            # Keep the row and tell the admins; never pretend it was delivered.
            row = await _locked_row(db, outbox_id)
            if row is None:
                return "skipped"
            row.status = "dead"
            row.lease_until = None
            row.lease_owner = None
            log.warning("outbox_topic_unhandled", outbox_id=outbox_id, topic=exc.topic)
            await alert_dead_outbox(db, row)
            return "dead"
        except Exception as exc:
            row = await _locked_row(db, outbox_id)
            if row is None:
                return "skipped"
            return await fail_row(db, row, now=moment, error=type(exc).__name__)
        row.status = "sent"
        row.lease_until = None
        row.lease_owner = None
        return "sent"
