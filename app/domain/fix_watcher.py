"""Fix Watcher: link repeat complaints to an earlier closed case (spec 14.5).

The new complaint keeps its own ID, status, timeline events and promises. The
link is recorded once, an audit event is appended once, the responsible officer
is notified through the outbox, and recurrence risk is raised.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db.models import Complaint, FixWatchLink, Outbox
from app.domain.audit import append_event
from app.domain.notifications import TOPIC_FIX_WATCH_RECURRENCE, stable_ulid
from app.domain.risk import compute_recurrence

DEFAULT_FIX_WATCHER_WINDOW_DAYS = 30


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _window_days(settings: Settings | None) -> int:
    raw = getattr(settings, "fix_watcher_window_days", DEFAULT_FIX_WATCHER_WINDOW_DAYS)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_FIX_WATCHER_WINDOW_DAYS
    return value if value > 0 else DEFAULT_FIX_WATCHER_WINDOW_DAYS


def _closed_at_expr() -> Any:
    return func.coalesce(Complaint.closed_at, Complaint.resolved_at, Complaint.status_changed_at)


async def find_earlier_closed_case(
    db: AsyncSession,
    complaint: Complaint,
    *,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> Complaint | None:
    """Most recent earlier closed complaint with the same category and locality."""
    if complaint.category_id is None or not complaint.locality:
        return None
    reference = _utc(complaint.filed_at or now or datetime.now(UTC))
    window = _window_days(settings)
    cutoff = reference - timedelta(days=window)
    eff_closed = _closed_at_expr()
    query = (
        select(Complaint)
        .where(
            Complaint.complaint_id != complaint.complaint_id,
            Complaint.category_id == complaint.category_id,
            Complaint.locality == complaint.locality,
            Complaint.status == "closed",
            eff_closed >= cutoff,
            eff_closed <= reference,
        )
        .order_by(eff_closed.desc(), Complaint.complaint_id.desc())
        .limit(1)
    )
    return await db.scalar(query)


async def link_fix_watch(
    db: AsyncSession,
    complaint: Complaint,
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> FixWatchLink | None:
    """Idempotently link one new complaint to the matching earlier closed case."""
    if complaint.category_id is None or not complaint.locality:
        return None
    existing_for_complaint = await db.scalar(
        select(FixWatchLink)
        .where(FixWatchLink.complaint_id == complaint.complaint_id)
        .order_by(FixWatchLink.created_at, FixWatchLink.link_id)
        .limit(1)
    )
    if existing_for_complaint is not None:
        return existing_for_complaint
    earlier = await find_earlier_closed_case(db, complaint, now=now, settings=settings)
    if earlier is None:
        return None

    link_id = stable_ulid("fix_watch_link", complaint.complaint_id, earlier.complaint_id)
    inserted = await db.scalar(
        pg_insert(FixWatchLink)
        .values(
            link_id=link_id,
            complaint_id=complaint.complaint_id,
            earlier_complaint_id=earlier.complaint_id,
            created_at=_utc(now or datetime.now(UTC)),
        )
        .on_conflict_do_nothing(index_elements=["complaint_id", "earlier_complaint_id"])
        .returning(FixWatchLink.link_id)
    )
    if inserted is None:
        existing = await db.scalar(
            select(FixWatchLink).where(
                FixWatchLink.complaint_id == complaint.complaint_id,
                FixWatchLink.earlier_complaint_id == earlier.complaint_id,
            )
        )
        return existing

    link = await db.scalar(
        select(FixWatchLink)
        .where(FixWatchLink.link_id == link_id)
        .execution_options(populate_existing=True)
    )
    await append_event(
        db,
        complaint_id=complaint.complaint_id,
        actor_type="system",
        action="fix_watch_linked",
        detail={
            "link_id": link_id,
            "earlier_complaint_id": earlier.complaint_id,
            "earlier_public_id": earlier.public_id,
            "window_days": _window_days(settings),
        },
    )
    outbox_id = stable_ulid(
        TOPIC_FIX_WATCH_RECURRENCE,
        complaint.complaint_id,
        earlier.complaint_id,
    )
    await db.execute(
        pg_insert(Outbox)
        .values(
            id=outbox_id,
            topic=TOPIC_FIX_WATCH_RECURRENCE,
            payload={
                "complaint_id": complaint.complaint_id,
                "earlier_complaint_id": earlier.complaint_id,
                "link_id": link_id,
            },
            created_at=_utc(now or datetime.now(UTC)),
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )
    await compute_recurrence(db, complaint, now=now)
    await db.flush()
    return link


async def ensure_fix_watch_for_complaints(
    db: AsyncSession,
    complaints: Iterable[Complaint],
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> int:
    """Run Fix Watcher for several newly created complaints."""
    linked = 0
    for complaint in complaints:
        if await link_fix_watch(db, complaint, settings=settings, now=now) is not None:
            linked += 1
    return linked


__all__ = [
    "DEFAULT_FIX_WATCHER_WINDOW_DAYS",
    "ensure_fix_watch_for_complaints",
    "find_earlier_closed_case",
    "link_fix_watch",
]
