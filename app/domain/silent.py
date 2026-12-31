"""Silent-citizen reply reminders (Extensions E5 / A7).

Reminders are scheduled when a complaint enters ``resolved_pending_confirmation`` and
cancelled when it leaves that status. The worker only ever queues discreet localized
messages and, for urgent/sensitive cases at reminder 1, one open review item and an
admin alert. Silence never closes or changes a complaint.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db.models import (
    Category,
    Complaint,
    Outbox,
    ReplyReminder,
    ReviewItem,
)
from app.domain.audit import append_event
from app.domain.clock import business_now, real_now
from app.domain.notifications import (
    TOPIC_ADMIN_SILENT_URGENT,
    TOPIC_REPLY_REMINDER,
    stable_ulid,
)
from app.domain.triggers import claim_trigger

DEFAULT_REMINDER_DAYS = (3, 7)
PENDING_STATUS = "resolved_pending_confirmation"
REVIEW_RULE = "silent_citizen_urgent"


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def reminder_days(settings: Settings | None = None) -> tuple[int, int]:
    """Return the two configured reminder offsets in days (default 3 and 7)."""
    raw = getattr(settings, "reminder_days", None) if settings is not None else None
    values: list[int] = []
    if isinstance(raw, str):
        raw = [item.strip() for item in raw.split(",")]
    if isinstance(raw, list | tuple):
        for item in raw:
            try:
                day = int(str(item).strip())
            except ValueError:
                continue
            if day > 0 and day not in values:
                values.append(day)
    values.sort()
    if not values:
        return DEFAULT_REMINDER_DAYS
    first = values[0]
    second = values[1] if len(values) > 1 else DEFAULT_REMINDER_DAYS[1]
    return first, second


async def schedule_reply_reminders(
    db: AsyncSession,
    complaint: Complaint,
    *,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> int:
    """Ensure pending reminders 1 and 2 exist for a complaint awaiting confirmation."""
    if complaint.status != PENDING_STATUS:
        return 0
    moment = _utc(now) if now is not None else await business_now(db)
    created = 0
    for number, days in enumerate(reminder_days(settings), start=1):
        reminder_id = stable_ulid("reply_reminder", complaint.complaint_id, str(number))
        inserted = await db.scalar(
            pg_insert(ReplyReminder)
            .values(
                reminder_id=reminder_id,
                complaint_id=complaint.complaint_id,
                reminder_no=number,
                due_at=moment + timedelta(days=days),
                status="pending",
            )
            .on_conflict_do_nothing()
            .returning(ReplyReminder.reminder_id)
        )
        if inserted is not None:
            created += 1
    if created:
        await db.flush()
    return created


async def cancel_reply_reminders(db: AsyncSession, complaint_id: str) -> int:
    """Cancel any still-pending reminders once the complaint leaves the waiting status."""
    result = await db.execute(
        update(ReplyReminder)
        .where(
            ReplyReminder.complaint_id == complaint_id,
            ReplyReminder.status == "pending",
        )
        .values(status="cancelled")
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def _needs_human_attention(db: AsyncSession, complaint: Complaint) -> tuple[bool, bool]:
    urgent = (complaint.urgency or "").strip().lower() == "high"
    if not urgent and complaint.category_id:
        category = await db.get(Category, complaint.category_id)
        if category is not None:
            urgent = (category.priority or "").strip().lower() == "high"
    sensitive = bool(complaint.sensitive or complaint.identity_hidden)
    return urgent, sensitive


async def _enqueue_outbox(
    db: AsyncSession,
    *,
    outbox_id: str,
    topic: str,
    payload: dict[str, str | int | bool],
    now: datetime,
) -> bool:
    inserted = await db.scalar(
        pg_insert(Outbox)
        .values(
            id=outbox_id,
            topic=topic,
            payload=payload,
            available_at=now,
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=["id"])
        .returning(Outbox.id)
    )
    return inserted is not None


@dataclass(frozen=True)
class ReplyReminderReport:
    sent: int = 0
    cancelled: int = 0
    urgent_flagged: int = 0


async def check_reply_reminders(
    db: AsyncSession,
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
    limit: int = 200,
) -> ReplyReminderReport:
    """Process due reply reminders once each using the shared business clock."""
    moment = _utc(now) if now is not None else await business_now(db)
    rows = list(
        await db.scalars(
            select(ReplyReminder)
            .where(
                ReplyReminder.status == "pending",
                ReplyReminder.due_at <= moment,
            )
            .order_by(ReplyReminder.due_at, ReplyReminder.reminder_id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )
    sent = cancelled = urgent_flagged = 0
    for reminder in rows:
        complaint = await db.get(Complaint, reminder.complaint_id)
        if complaint is None or complaint.status != PENDING_STATUS:
            reminder.status = "cancelled"
            cancelled += 1
            continue
        claimed = await claim_trigger(
            db, f"reminder:{complaint.complaint_id}:{reminder.reminder_no}"
        )
        if not claimed:
            # Another worker already handled this reminder; settle locally as sent.
            reminder.status = "sent"
            reminder.sent_at = reminder.sent_at or moment
            continue
        reminder.status = "sent"
        reminder.sent_at = moment
        real = real_now()
        await _enqueue_outbox(
            db,
            outbox_id=stable_ulid(
                "reply_reminder_outbox", complaint.complaint_id, str(reminder.reminder_no)
            ),
            topic=TOPIC_REPLY_REMINDER,
            payload={
                "complaint_id": complaint.complaint_id,
                "reminder_no": int(reminder.reminder_no),
            },
            now=real,
        )
        sent += 1
        if reminder.reminder_no == 1:
            urgent, sensitive = await _needs_human_attention(db, complaint)
            if urgent or sensitive:
                review_id = stable_ulid("silent_citizen_review", complaint.complaint_id)
                if await db.get(ReviewItem, review_id) is None:
                    db.add(
                        ReviewItem(
                            review_id=review_id,
                            complaint_id=complaint.complaint_id,
                            rule=REVIEW_RULE,
                            suggestion_json={
                                "reason": REVIEW_RULE,
                                "reminder_no": 1,
                                "urgent": urgent,
                                "sensitive": sensitive,
                                "data_origin": complaint.data_origin,
                            },
                            confidence_label=None,
                            evidence_json={
                                "urgent": urgent,
                                "sensitive": sensitive,
                            },
                            status="open",
                        )
                    )
                    urgent_flagged += 1
                await _enqueue_outbox(
                    db,
                    outbox_id=stable_ulid(TOPIC_ADMIN_SILENT_URGENT, complaint.complaint_id),
                    topic=TOPIC_ADMIN_SILENT_URGENT,
                    payload={"complaint_id": complaint.complaint_id},
                    now=real,
                )
                await append_event(
                    db,
                    complaint_id=complaint.complaint_id,
                    actor_type="system",
                    action="silent_citizen_flagged",
                    detail={
                        "review_id": review_id,
                        "reminder_no": 1,
                        "urgent": urgent,
                        "sensitive": sensitive,
                    },
                )
    await db.flush()
    return ReplyReminderReport(
        sent=sent,
        cancelled=cancelled,
        urgent_flagged=urgent_flagged,
    )


__all__ = [
    "DEFAULT_REMINDER_DAYS",
    "PENDING_STATUS",
    "REVIEW_RULE",
    "ReplyReminderReport",
    "cancel_reply_reminders",
    "check_reply_reminders",
    "reminder_days",
    "schedule_reply_reminders",
]
