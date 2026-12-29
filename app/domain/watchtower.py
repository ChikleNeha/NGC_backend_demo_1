"""Promise watchtower (spec 14.4): settle overdue promises, escalate, notify.

A pending promise whose due_at has passed is broken, whatever the case status is now:
a promise is kept only when it was fulfilled on or before its due time. Every broken
promise on an open case escalates (through the guard table where a system move exists,
otherwise an escalation audit event plus an admin alert) and queues one citizen
notification. Closed and rejected cases are settled silently.

Only pending promises are touched, so running the sweep again finds nothing to repeat.
The caller commits.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Complaint, Outbox, Promise
from app.domain.audit import append_event
from app.domain.notifications import TOPIC_PROMISE_BROKEN, stable_ulid
from app.domain.promises import settle_promise
from app.domain.routing import change_status
from app.domain.state_machine import Actor, Status

# The guard table lets the system move only these to escalated.
ESCALATABLE = frozenset({Status.ASSIGNED, Status.IN_PROGRESS, Status.REOPENED})
# A broken promise here is recorded, never escalated or notified.
SILENT = frozenset({Status.CLOSED, Status.REJECTED})
TOPIC_ADMIN_PROMISE_BROKEN = "admin_alert.promise_broken"


@dataclass(frozen=True)
class WatchtowerReport:
    broken: int = 0
    escalated: int = 0  # broken promises that moved the case to escalated
    alerts: int = 0  # broken promises on open cases with no escalated move (admin alerted)
    notified: int = 0  # citizen notifications queued


async def _enqueue_once(
    db: AsyncSession,
    *,
    outbox_id: str,
    topic: str,
    payload: dict[str, str],
) -> bool:
    statement = (
        insert(Outbox)
        .values(id=outbox_id, topic=topic, payload=payload)
        .on_conflict_do_nothing(index_elements=["id"])
        .returning(Outbox.id)
    )
    return await db.scalar(statement) is not None


async def check_promises(
    db: AsyncSession, *, now: datetime | None = None, limit: int = 200
) -> WatchtowerReport:
    """Settle every pending promise that is due, at most `limit` per call. Caller commits."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    due = list(
        await db.scalars(
            select(Promise)
            .where(Promise.status == "pending", Promise.due_at <= moment)
            .order_by(Promise.due_at, Promise.promise_id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )

    broken = escalated = alerts = notified = 0
    for promise in due:
        if not await settle_promise(db, promise.promise_id, kept=False):
            continue  # another worker settled it first
        broken += 1
        complaint = await db.get(Complaint, promise.complaint_id)
        if complaint is None:
            continue
        status = Status(complaint.status)
        if status in SILENT:
            continue

        ids = {"promise_id": promise.promise_id, "kind": promise.kind}
        if status in ESCALATABLE:
            await change_status(
                db,
                complaint,
                Status.ESCALATED,
                Actor.SYSTEM,
                policy_rule="promise_broken",
                detail=ids,
            )
            escalated += 1
        else:
            # No guard-table move exists for this status; the model is not changed here.
            await append_event(
                db,
                complaint_id=complaint.complaint_id,
                actor_type="system",
                action="escalated",
                policy_rule="promise_broken",
                detail=ids | {"status": status.value, "status_changed": False},
            )
            queued = await _enqueue_once(
                db,
                outbox_id=stable_ulid(TOPIC_ADMIN_PROMISE_BROKEN, promise.promise_id),
                topic=TOPIC_ADMIN_PROMISE_BROKEN,
                payload={"complaint_id": complaint.complaint_id, "promise_id": promise.promise_id},
            )
            if queued:
                alerts += 1

        queued = await _enqueue_once(
            db,
            outbox_id=stable_ulid(TOPIC_PROMISE_BROKEN, promise.promise_id),
            topic=TOPIC_PROMISE_BROKEN,
            payload={"complaint_id": complaint.complaint_id, "promise_id": promise.promise_id},
        )
        if queued:
            notified += 1

    await db.flush()
    return WatchtowerReport(broken=broken, escalated=escalated, alerts=alerts, notified=notified)
