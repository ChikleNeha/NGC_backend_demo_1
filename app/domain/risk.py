"""Transparent code-only risk scoring (spec 14.2).

These are explicit arithmetic rules, not a trained model, and no accuracy claim is made.
All component values used are stored in ``risk_scores.factors_json``. The caller commits.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Category,
    ClusterMember,
    Complaint,
    ComplaintCluster,
    FixWatchLink,
    Outbox,
    RiskScore,
)
from app.domain.audit import append_event
from app.domain.notifications import TOPIC_SLA_BREACH_RISK, stable_ulid

OPEN_STATUSES: tuple[str, ...] = (
    "submitted",
    "triaged",
    "classified",
    "flagged_for_review",
    "assigned",
    "in_progress",
    "awaiting_info",
    "reopened",
    "escalated",
    "resolved_pending_confirmation",
)
CLOSED_STATUSES: tuple[str, ...] = ("closed", "rejected")
HIGH_THRESHOLD = 0.70
MEDIUM_THRESHOLD = 0.40
RECURRENCE_WINDOW_DAYS = 90
LEVEL_RANK = {"low": 0, "medium": 1, "high": 2}


@dataclass(frozen=True)
class RiskReport:
    computed: int = 0
    alerts: int = 0
    clusters_flagged: int = 0


def level_for(score: float) -> str:
    if score >= HIGH_THRESHOLD:
        return "high"
    if score >= MEDIUM_THRESHOLD:
        return "medium"
    return "low"


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


async def _load(db: AsyncSession, complaint: Complaint | str) -> Complaint:
    if isinstance(complaint, Complaint):
        return complaint
    row = await db.get(Complaint, complaint)
    if row is None:
        raise LookupError("Complaint not found")
    return row


async def _department_percentile(db: AsyncSession, department_id: str | None) -> tuple[float, int]:
    rows = (
        await db.execute(
            select(Complaint.department_id, func.count())
            .where(
                Complaint.department_id.is_not(None),
                Complaint.status.not_in(CLOSED_STATUSES),
            )
            .group_by(Complaint.department_id)
        )
    ).all()
    loads = {str(dept): int(count) for dept, count in rows if dept is not None}
    if not loads or department_id is None:
        return 0.0, loads.get(department_id or "", 0)
    own = loads.get(department_id, 0)
    percentile = sum(1 for load in loads.values() if load <= own) / len(loads)
    return _clamp(percentile), own


async def _category_past_breach_rate(
    db: AsyncSession, category_id: str | None
) -> tuple[float, int, int]:
    if category_id is None:
        return 0.0, 0, 0
    rows = (
        await db.execute(
            select(
                Complaint.sla_due_at,
                Complaint.resolved_at,
                Complaint.closed_at,
                Complaint.status_changed_at,
            ).where(
                Complaint.category_id == category_id,
                Complaint.status.in_(CLOSED_STATUSES),
            )
        )
    ).all()
    total = len(rows)
    if total == 0:
        return 0.0, 0, 0
    breached = 0
    for due, resolved_at, closed_at, changed_at in rows:
        if due is None:
            continue
        completed = resolved_at or closed_at or changed_at
        if completed is not None and _utc(completed) > _utc(due):
            breached += 1
    return breached / total, breached, total


async def _sla_days(db: AsyncSession, complaint: Complaint) -> float:
    if complaint.sla_due_at is not None and complaint.filed_at is not None:
        delta = (_utc(complaint.sla_due_at) - _utc(complaint.filed_at)).total_seconds()
        if delta > 0:
            return delta / 86400.0
    if complaint.category_id is not None:
        sla = await db.scalar(
            select(Category.sla_days).where(Category.category_id == complaint.category_id)
        )
        if sla and sla > 0:
            return float(sla)
    return 1.0


async def _resolved_same_category_locality(
    db: AsyncSession, complaint: Complaint, *, now: datetime
) -> int:
    if complaint.category_id is None:
        return 0
    cutoff = now - timedelta(days=RECURRENCE_WINDOW_DAYS)
    query = (
        select(func.count())
        .select_from(Complaint)
        .where(
            Complaint.complaint_id != complaint.complaint_id,
            Complaint.category_id == complaint.category_id,
            Complaint.locality == complaint.locality,
            Complaint.status == "closed",
            func.coalesce(Complaint.resolved_at, Complaint.closed_at, Complaint.status_changed_at)
            >= cutoff,
        )
    )
    return int(await db.scalar(query) or 0)


async def _upsert_risk(
    db: AsyncSession,
    *,
    complaint_id: str,
    kind: str,
    score: float,
    level: str,
    factors: dict[str, Any],
    now: datetime,
) -> RiskScore:
    statement = (
        pg_insert(RiskScore)
        .values(
            complaint_id=complaint_id,
            kind=kind,
            score=round(_clamp(score), 6),
            level=level,
            factors_json=factors,
            computed_at=now,
        )
        .on_conflict_do_update(
            index_elements=["complaint_id", "kind"],
            set_={
                "score": round(_clamp(score), 6),
                "level": level,
                "factors_json": factors,
                "computed_at": now,
            },
        )
    )
    await db.execute(statement)
    await db.flush()
    row = await db.scalar(
        select(RiskScore)
        .where(RiskScore.complaint_id == complaint_id, RiskScore.kind == kind)
        .execution_options(populate_existing=True)
    )
    if row is None:  # pragma: no cover - the upsert just wrote it
        raise LookupError("Risk score not found after write")
    return row


async def _enqueue_sla_alert(db: AsyncSession, complaint: Complaint, *, due: datetime) -> bool:
    if complaint.department_id is None:
        return False
    outbox_id = stable_ulid(
        TOPIC_SLA_BREACH_RISK,
        complaint.complaint_id,
        "sla_breach",
        _utc(due).isoformat(),
    )
    payload = {
        "complaint_id": complaint.complaint_id,
        "department_id": complaint.department_id,
        "risk_kind": "sla_breach",
    }
    statement = (
        pg_insert(Outbox)
        .values(id=outbox_id, topic=TOPIC_SLA_BREACH_RISK, payload=payload)
        .on_conflict_do_nothing(index_elements=["id"])
        .returning(Outbox.id)
    )
    return await db.scalar(statement) is not None


async def _flag_clusters_for_review(
    db: AsyncSession, complaint: Complaint, *, score: float, now: datetime
) -> int:
    clusters = list(
        await db.scalars(
            select(ComplaintCluster)
            .join(ClusterMember, ClusterMember.cluster_id == ComplaintCluster.cluster_id)
            .where(
                ClusterMember.complaint_id == complaint.complaint_id,
                ClusterMember.unmerged_at.is_(None),
            )
        )
    )
    flagged = 0
    for cluster in clusters:
        if cluster.root_cause_review_flagged:
            continue
        cluster.root_cause_review_flagged = True
        cluster.root_cause_review_at = now
        cluster.updated_at = now
        await append_event(
            db,
            complaint_id=None,
            actor_type="system",
            action="cluster_root_cause_flagged",
            detail={
                "cluster_id": cluster.cluster_id,
                "complaint_id": complaint.complaint_id,
                "kind": "recurrence",
                "level": "high",
                "score": round(score, 6),
            },
            policy_rule="risk_recurrence_high",
            trace_id=None,
        )
        flagged += 1
    return flagged


async def compute_sla_breach(
    db: AsyncSession,
    complaint: Complaint | str,
    *,
    now: datetime | None = None,
    alert: bool = True,
) -> tuple[RiskScore, bool]:
    moment = _utc(now or datetime.now(UTC))
    row = await _load(db, complaint)
    filed = _utc(row.filed_at)
    age_days = max(0.0, (moment - filed).total_seconds() / 86400.0)
    sla_days = await _sla_days(db, row)
    age_ratio = min(age_days / sla_days, 1.0)
    percentile, dept_load = await _department_percentile(db, row.department_id)
    breach_rate, breached, past_total = await _category_past_breach_rate(db, row.category_id)
    score = _clamp(0.5 * age_ratio + 0.3 * percentile + 0.2 * breach_rate)
    is_open = row.status in OPEN_STATUSES
    overdue_open = bool(is_open and row.sla_due_at is not None and moment > _utc(row.sla_due_at))
    level = "high" if overdue_open else level_for(score)
    factors: dict[str, Any] = {
        "age_days": round(age_days, 6),
        "sla_days": round(sla_days, 6),
        "age_ratio": round(age_ratio, 6),
        "department_open_load": dept_load,
        "department_open_load_percentile": round(percentile, 6),
        "category_past_breach_rate": round(breach_rate, 6),
        "category_past_breaches": breached,
        "category_past_total": past_total,
        "overdue_open": overdue_open,
        "weights": {"age_ratio": 0.5, "load_percentile": 0.3, "past_breach_rate": 0.2},
    }
    stored = await _upsert_risk(
        db,
        complaint_id=row.complaint_id,
        kind="sla_breach",
        score=score,
        level=level,
        factors=factors,
        now=moment,
    )
    alerted = False
    if (
        alert
        and level == "high"
        and is_open
        and row.sla_due_at is not None
        and moment < _utc(row.sla_due_at)
    ):
        alerted = await _enqueue_sla_alert(db, row, due=row.sla_due_at)
    if alerted:
        await db.flush()
    return stored, alerted


async def compute_recurrence(
    db: AsyncSession,
    complaint: Complaint | str,
    *,
    now: datetime | None = None,
) -> tuple[RiskScore, int]:
    moment = _utc(now or datetime.now(UTC))
    row = await _load(db, complaint)
    resolved = await _resolved_same_category_locality(db, row, now=moment)
    resolved_ratio = min(resolved / 3.0, 1.0)
    reopened_count = int(row.reopened_count or 0)
    reopened = reopened_count > 0 or row.status == "reopened"
    fix_watch_link_id = await db.scalar(
        select(FixWatchLink.link_id)
        .where(FixWatchLink.complaint_id == row.complaint_id)
        .order_by(FixWatchLink.created_at, FixWatchLink.link_id)
        .limit(1)
    )
    fix_watch_linked = fix_watch_link_id is not None
    base_score = _clamp(0.7 * resolved_ratio + (0.3 if reopened else 0.0))
    score = base_score
    if fix_watch_linked:
        # Fix Watcher means a closed same-category/locality case recurred within the
        # short watch window; raise recurrence risk to at least the high threshold.
        score = max(_clamp(base_score + 0.3), HIGH_THRESHOLD)
    level = level_for(score)
    factors: dict[str, Any] = {
        "resolved_same_category_and_locality_in_90d": resolved,
        "resolved_ratio": round(resolved_ratio, 6),
        "reopened_at_least_once": reopened,
        "reopened_count": reopened_count,
        "window_days": RECURRENCE_WINDOW_DAYS,
        "fix_watch_linked": fix_watch_linked,
        "fix_watch_link_id": fix_watch_link_id,
        "base_score_without_fix_watch": round(base_score, 6),
        "fix_watch_boost": 0.3 if fix_watch_linked else 0.0,
        "fix_watch_floor": HIGH_THRESHOLD if fix_watch_linked else 0.0,
        "weights": {
            "resolved_ratio": 0.7,
            "reopened": 0.3,
            "fix_watch_linked": 0.3,
        },
    }
    stored = await _upsert_risk(
        db,
        complaint_id=row.complaint_id,
        kind="recurrence",
        score=score,
        level=level,
        factors=factors,
        now=moment,
    )
    flagged = 0
    if level == "high":
        flagged = await _flag_clusters_for_review(db, row, score=score, now=moment)
        if flagged:
            await db.flush()
    return stored, flagged


async def recompute_risk(
    db: AsyncSession,
    complaint: Complaint | str,
    *,
    now: datetime | None = None,
) -> tuple[RiskScore, RiskScore]:
    """Recompute both risk kinds for one complaint (status change / reopen)."""
    sla, _ = await compute_sla_breach(db, complaint, now=now)
    recurrence, _ = await compute_recurrence(db, complaint, now=now)
    return sla, recurrence


async def compute_all_sla_risk(
    db: AsyncSession, *, now: datetime | None = None, limit: int | None = None
) -> RiskReport:
    moment = _utc(now or datetime.now(UTC))
    query = (
        select(Complaint)
        .where(Complaint.status.in_(OPEN_STATUSES))
        .order_by(Complaint.filed_at, Complaint.complaint_id)
    )
    if limit is not None:
        query = query.limit(limit)
    complaints = list(await db.scalars(query))
    computed = alerts = 0
    for complaint in complaints:
        _score, alerted = await compute_sla_breach(db, complaint, now=moment)
        computed += 1
        if alerted:
            alerts += 1
    await db.flush()
    return RiskReport(computed=computed, alerts=alerts)


async def compute_all_recurrence_risk(
    db: AsyncSession, *, now: datetime | None = None, limit: int | None = None
) -> RiskReport:
    moment = _utc(now or datetime.now(UTC))
    query = (
        select(Complaint)
        .where(Complaint.status.in_(OPEN_STATUSES))
        .order_by(Complaint.filed_at, Complaint.complaint_id)
    )
    if limit is not None:
        query = query.limit(limit)
    complaints = list(await db.scalars(query))
    computed = flagged = 0
    for complaint in complaints:
        _score, did_flag = await compute_recurrence(db, complaint, now=moment)
        computed += 1
        if did_flag:
            flagged += did_flag
    await db.flush()
    return RiskReport(computed=computed, clusters_flagged=flagged)


@dataclass(frozen=True)
class RiskSummary:
    level: str
    score: float


def _pick_risk(rows: list[RiskScore]) -> RiskSummary | None:
    if not rows:
        return None
    best = max(rows, key=lambda row: (LEVEL_RANK.get(row.level, 0), row.score))
    return RiskSummary(level=best.level, score=float(best.score))


async def current_risk(db: AsyncSession, complaint_id: str) -> RiskSummary | None:
    rows = list(await db.scalars(select(RiskScore).where(RiskScore.complaint_id == complaint_id)))
    return _pick_risk(rows)


async def risk_for_complaints(db: AsyncSession, complaint_ids: list[str]) -> dict[str, RiskSummary]:
    if not complaint_ids:
        return {}
    rows = list(
        await db.scalars(select(RiskScore).where(RiskScore.complaint_id.in_(complaint_ids)))
    )
    grouped: dict[str, list[RiskScore]] = {}
    for row in rows:
        grouped.setdefault(row.complaint_id, []).append(row)
    result: dict[str, RiskSummary] = {}
    for complaint_id, items in grouped.items():
        picked = _pick_risk(items)
        if picked is not None:
            result[complaint_id] = picked
    return result
