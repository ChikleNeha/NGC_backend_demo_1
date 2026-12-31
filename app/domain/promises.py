"""The promise ledger (spec 14.4). Promises are never edited, only settled."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from app.auth.crypto import new_ulid
from app.db.models import Complaint, Promise
from app.domain.audit import GENESIS, append_event

log = get_logger(__name__)

ASSIGNMENT_WITHIN = timedelta(days=1)
FIRST_UPDATE_WITHIN = timedelta(days=3)

TEXTS = {
    "en": {
        "assignment": "Your complaint will be assigned",
        "first_update": "You will get a first update",
        "resolution": "Your complaint will be resolved",
    },
    "hi": {
        "assignment": "आपकी शिकायत किसी अधिकारी को सौंपी जाएगी",
        "first_update": "आपको पहली जानकारी दी जाएगी",
        "resolution": "आपकी शिकायत का समाधान किया जाएगा",
    },
    "mr": {
        "assignment": "तुमची तक्रार अधिकाऱ्याकडे सोपवली जाईल",
        "first_update": "तुम्हाला पहिली माहिती दिली जाईल",
        "resolution": "तुमच्या तक्रारीचे निराकरण केले जाईल",
    },
}


def due_times(filed_at: datetime, sla_days: int) -> dict[str, datetime]:
    """Calendar days. Nothing is due later than the resolution."""
    resolution = filed_at + timedelta(days=sla_days)
    return {
        "assignment": min(filed_at + ASSIGNMENT_WITHIN, resolution),
        "first_update": min(filed_at + FIRST_UPDATE_WITHIN, resolution),
        "resolution": resolution,
    }


def promise_hash(promise: Promise) -> str:
    """Status is left out, because it changes when the promise is settled."""
    values = [
        promise.promise_id,
        promise.complaint_id,
        promise.seq,
        promise.kind,
        promise.text,
        promise.due_at.astimezone(UTC).isoformat(),
        promise.prev_hash,
    ]
    return sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def ledger_is_intact(promises: Sequence[Promise]) -> bool:
    """`promises` is one complaint's whole ledger, ordered by seq."""
    previous = GENESIS
    for seq, promise in enumerate(promises, start=1):
        if (
            promise.seq != seq
            or promise.prev_hash != previous
            or promise.hash != promise_hash(promise)
        ):
            return False
        previous = promise.hash
    return True


async def create_promises(
    db: AsyncSession,
    *,
    complaint_id: str,
    language: str,
    filed_at: datetime,
    sla_days: int | None = None,
) -> list[Promise]:
    """Add whatever is missing. Without sla_days, only the assignment promise."""
    await db.execute(
        select(Complaint.complaint_id)
        .where(Complaint.complaint_id == complaint_id)
        .with_for_update(key_share=True)
    )
    existing = list(
        await db.scalars(
            select(Promise).where(Promise.complaint_id == complaint_id).order_by(Promise.seq)
        )
    )
    if sla_days is None:
        due = {"assignment": filed_at + ASSIGNMENT_WITHIN}
    else:
        due = due_times(filed_at, sla_days)
    missing = {k: v for k, v in due.items() if k not in {p.kind for p in existing}}
    if not missing:
        return []

    await append_event(
        db, complaint_id=complaint_id, actor_type="system", action="promises_created"
    )
    seq, previous = (existing[-1].seq, existing[-1].hash) if existing else (0, GENESIS)
    created: list[Promise] = []
    for kind, due_at in missing.items():
        seq += 1
        promise = Promise(
            promise_id=new_ulid(),
            seq=seq,
            complaint_id=complaint_id,
            kind=kind,
            text=TEXTS[language][kind],
            due_at=due_at,
            status="pending",
            created_at=datetime.now(UTC),
            prev_hash=previous,
        )
        promise.hash = previous = promise_hash(promise)
        db.add(promise)
        created.append(promise)
    await db.flush()
    return created


async def supersede_pending_resolution(
    db: AsyncSession,
    complaint_id: str,
    *,
    reason: str = "policy_change",
    now: datetime | None = None,
) -> list[Promise]:
    """Close pending resolution promises as superseded without rewriting their text or due."""
    await db.execute(
        select(Complaint.complaint_id)
        .where(Complaint.complaint_id == complaint_id)
        .with_for_update(key_share=True)
    )
    rows = list(
        await db.scalars(
            select(Promise)
            .where(
                Promise.complaint_id == complaint_id,
                Promise.kind == "resolution",
                Promise.status == "pending",
            )
            .order_by(Promise.seq)
        )
    )
    moment = now or datetime.now(UTC)
    for row in rows:
        row.status = "superseded"
        row.resolved_at = moment
        row.reason = reason
        await append_event(
            db,
            complaint_id=complaint_id,
            actor_type="system",
            action="promise_superseded",
            detail={"promise_id": row.promise_id, "reason": reason},
        )
    return rows


async def append_resolution_promise(
    db: AsyncSession,
    *,
    complaint_id: str,
    language: str,
    due_at: datetime,
    reason: str = "policy_change",
    now: datetime | None = None,
) -> Promise | None:
    """Append a new chained resolution promise for a policy change, idempotently."""
    await db.execute(
        select(Complaint.complaint_id)
        .where(Complaint.complaint_id == complaint_id)
        .with_for_update(key_share=True)
    )
    existing = list(
        await db.scalars(
            select(Promise).where(Promise.complaint_id == complaint_id).order_by(Promise.seq)
        )
    )
    for row in existing:
        if (
            row.kind == "resolution"
            and row.status == "pending"
            and row.reason == reason
            and row.due_at.astimezone(UTC) == due_at.astimezone(UTC)
        ):
            return None
    seq, previous = (existing[-1].seq, existing[-1].hash) if existing else (0, GENESIS)
    texts = TEXTS.get(language, TEXTS["en"])
    promise = Promise(
        promise_id=new_ulid(),
        seq=seq + 1,
        complaint_id=complaint_id,
        kind="resolution",
        text=texts["resolution"],
        due_at=due_at,
        status="pending",
        reason=reason,
        created_at=now or datetime.now(UTC),
        prev_hash=previous,
    )
    promise.hash = promise_hash(promise)
    db.add(promise)
    await append_event(
        db,
        complaint_id=complaint_id,
        actor_type="system",
        action="promises_created",
        detail={"promise_id": promise.promise_id, "reason": reason, "kind": "resolution"},
    )
    await db.flush()
    return promise


@dataclass(frozen=True)
class PromiseExportReport:
    exported: bool = False
    skipped_existing: bool = False
    path: str | None = None
    chain_count: int = 0
    head_hash: str | None = None


def _export_target(path: str, day: str) -> Path:
    target = Path(path)
    if target.suffix.lower() in {".json", ".jsonl", ".txt"}:
        return target.with_name(f"{target.stem}-{day}{target.suffix}")
    return target / f"promise-ledger-{day}.json"


async def export_promise_ledger(
    db: AsyncSession,
    *,
    path: str | None,
    now: datetime | None = None,
) -> PromiseExportReport:
    """Write each complaint's latest promise chain head hash for the day, once.

    No complaint text or secret is written or logged. Unset path is a disabled no-op.
    """
    if not path:
        log.info("promise_ledger_export_disabled")
        return PromiseExportReport()
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    day = moment.date().isoformat()
    target = _export_target(path, day)
    if target.exists():
        log.info("promise_ledger_export_skipped", date=day)
        return PromiseExportReport(skipped_existing=True, path=str(target))
    latest = select(
        Promise.promise_id.label("promise_id"),
        func.row_number()
        .over(partition_by=Promise.complaint_id, order_by=Promise.seq.desc())
        .label("rn"),
    ).subquery()
    chains = list(
        await db.scalars(
            select(Promise)
            .join(latest, Promise.promise_id == latest.c.promise_id)
            .where(latest.c.rn == 1)
            .order_by(Promise.complaint_id)
        )
    )
    payload_chains = [
        {
            "complaint_id": row.complaint_id,
            "promise_id": row.promise_id,
            "seq": row.seq,
            "kind": row.kind,
            "head_hash": row.hash,
            "hash": row.hash,
            "due_at": row.due_at.astimezone(UTC).isoformat(),
        }
        for row in chains
    ]
    digest = sha256(
        "\n".join(f"{item['complaint_id']}:{item['head_hash']}" for item in payload_chains).encode()
    ).hexdigest()
    payload = {
        "date": day,
        "exported_at": moment.isoformat(),
        "head_hash": digest,
        "chain_count": len(payload_chains),
        "chains": payload_chains,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with target.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
    except FileExistsError:
        log.info("promise_ledger_export_skipped", date=day)
        return PromiseExportReport(skipped_existing=True, path=str(target))
    await append_event(
        db,
        complaint_id=None,
        actor_type="system",
        action="promise_ledger_exported",
        detail={
            "date": day,
            "chain_count": len(payload_chains),
            "head_hash": digest,
            "file": target.name,
        },
        policy_rule="promise_ledger_daily_export",
    )
    await db.flush()
    log.info(
        "promise_ledger_exported",
        date=day,
        chain_count=len(payload_chains),
        head_hash=digest,
    )
    return PromiseExportReport(
        exported=True,
        path=str(target),
        chain_count=len(payload_chains),
        head_hash=digest,
    )


async def settle_promise(db: AsyncSession, promise_id: str, *, kept: bool) -> bool:
    """Mark a pending promise kept or broken. False if it was already settled."""
    promise = await db.get(Promise, promise_id)
    if promise is None:
        raise LookupError("Promise not found")
    await db.execute(
        select(Complaint.complaint_id)
        .where(Complaint.complaint_id == promise.complaint_id)
        .with_for_update(key_share=True)
    )
    await db.refresh(promise)  # another writer may have settled it first
    if promise.status != "pending":
        return False
    promise.status = "kept" if kept else "broken"
    promise.resolved_at = datetime.now(UTC)
    await append_event(
        db,
        complaint_id=promise.complaint_id,
        actor_type="system",
        action=f"promise_{promise.status}",
        detail={"promise_id": promise_id},
    )
    return True
