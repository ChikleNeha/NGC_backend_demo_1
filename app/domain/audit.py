"""The hash chained audit log: one chain per complaint, one for everything else."""

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from hashlib import sha256

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Complaint, ComplaintEvent

GENESIS = "0" * 64
HASHED_FIELDS = (
    "complaint_id",
    "actor_type",
    "actor_id",
    "action",
    "from_status",
    "to_status",
    "reason",
    "detail_json",
    "trace_id",
    "agent_name",
    "model",
    "confidence",
    "policy_rule",
    "prev_hash",
)

Detail = Mapping[str, str | int | float | bool | list[str] | None]


def event_hash(event: ComplaintEvent) -> str:
    values = {name: getattr(event, name) for name in HASHED_FIELDS}
    values["created_at"] = event.created_at.astimezone(UTC).isoformat()
    payload = json.dumps(values, sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


def chain_is_intact(events: Sequence[ComplaintEvent]) -> bool:
    """`events` is one whole chain, ordered by event_id."""
    previous = GENESIS
    for event in events:
        if event.prev_hash != previous or event.hash != event_hash(event):
            return False
        previous = event.hash
    return True


async def _lock_chain(db: AsyncSession, complaint_id: str | None) -> None:
    """Held until the transaction ends, so appends to one chain take turns."""
    if complaint_id is None:
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('cc.audit_system'))"))
        return
    query = (
        select(Complaint.complaint_id)
        .where(Complaint.complaint_id == complaint_id)
        .with_for_update(key_share=True)  # FOR NO KEY UPDATE: child inserts still work
    )
    if await db.scalar(query) is None:
        raise LookupError("Complaint not found")


async def append_event(
    db: AsyncSession,
    *,
    complaint_id: str | None,
    actor_type: str,
    action: str,
    actor_id: str | None = None,
    from_status: str | None = None,
    to_status: str | None = None,
    reason: str | None = None,  # the caller masks this first
    detail: Detail | None = None,  # IDs and codes only, never complaint text
    trace_id: str | None = None,
    agent_name: str | None = None,
    model: str | None = None,
    confidence: float | None = None,
    policy_rule: str | None = None,
) -> ComplaintEvent:
    """Add one event in the caller's transaction. The caller commits."""
    await _lock_chain(db, complaint_id)
    previous = await db.scalar(
        select(ComplaintEvent.hash)
        .where(ComplaintEvent.complaint_id == complaint_id)  # None becomes IS NULL
        .order_by(ComplaintEvent.event_id.desc())
        .limit(1)
    )
    event = ComplaintEvent(
        complaint_id=complaint_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        from_status=from_status,
        to_status=to_status,
        reason=reason,
        detail_json=dict(detail) if detail is not None else None,
        trace_id=trace_id,
        agent_name=agent_name,
        model=model,
        confidence=float(confidence) if confidence is not None else None,
        policy_rule=policy_rule,
        created_at=datetime.now(UTC),
        prev_hash=previous or GENESIS,
    )
    event.hash = event_hash(event)
    db.add(event)
    await db.flush()
    return event
