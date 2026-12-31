"""Recurring hotspot grouping and possible root-cause proposals (Ext6 / A9).

All rules are deterministic templates over stored complaints. Detection never
creates, closes or changes complaints and never accepts its own proposals.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import new_ulid
from app.config import Settings
from app.db.models import (
    Category,
    Complaint,
    HotspotProposal,
    Incident,
    IncidentComplaint,
)
from app.domain.audit import append_event
from app.domain.clock import business_now
from app.domain.triggers import claim_trigger

SYNTHETIC = "synthetic_demo"
CLOSED_STATUSES = frozenset({"closed", "rejected"})
DEFAULT_INCIDENT_WINDOW_DAYS = 14
DEFAULT_RECURRENCE_WINDOW_DAYS = 180
DEFAULT_SIMILARITY = 0.35
SHORT_TEXT = 12


def normalize_locality(value: str | None) -> str | None:
    if value is None:
        return None
    collapsed = " ".join(value.strip().lower().split())
    return collapsed or None


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class HotspotReport:
    incidents_created: int = 0
    complaints_grouped: int = 0
    incidents_resolved: int = 0
    proposals_created: int = 0


def _settings_number(settings: Settings | None, name: str, default: float) -> float:
    if settings is None:
        return default
    value = getattr(settings, name, None)
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _related_pairs(raw: object) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    values: list[str] = []
    if isinstance(raw, str):
        values = [item.strip() for item in raw.split(",") if item.strip()]
    elif isinstance(raw, list | tuple):
        values = [str(item).strip() for item in raw if str(item).strip()]
    for value in values:
        for separator in ("->", ":", "=", "|"):
            if separator in value:
                left, _, right = value.partition(separator)
                left, right = left.strip(), right.strip()
                if left and right and left != right:
                    pairs.add((left, right))
                break
    return pairs


def _is_related(a: str, b: str, pairs: set[tuple[str, str]]) -> bool:
    return a == b or (a, b) in pairs or (b, a) in pairs


async def group_incidents(
    db: AsyncSession,
    *,
    window_days: int | None = None,
    similarity_min: float | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> HotspotReport:
    """Group matching reports into incidents. Idempotent for assigned complaints."""
    window = (
        window_days
        if window_days is not None
        else int(
            _settings_number(settings, "hotspot_incident_window_days", DEFAULT_INCIDENT_WINDOW_DAYS)
        )
    )
    threshold = (
        similarity_min
        if similarity_min is not None
        else _settings_number(settings, "hotspot_similarity_min", DEFAULT_SIMILARITY)
    )
    moment = _utc(now) if now is not None else await business_now(db)
    assigned = set(await db.scalars(select(IncidentComplaint.complaint_id)))
    complaints = list(
        await db.scalars(
            select(Complaint)
            .where(
                Complaint.category_id.is_not(None),
                Complaint.taluka.is_not(None),
                Complaint.taluka != "",
                Complaint.status != "rejected",
            )
            .order_by(Complaint.filed_at, Complaint.complaint_id)
        )
    )
    created = grouped = resolved = 0
    for complaint in complaints:
        if complaint.complaint_id in assigned:
            continue
        category_id = complaint.category_id
        taluka = complaint.taluka
        if not category_id or not taluka:
            continue
        locality = normalize_locality(complaint.locality)
        filed_at = _utc(complaint.filed_at or complaint.status_changed_at or moment)
        window_start = filed_at - timedelta(days=window)
        window_end = filed_at + timedelta(days=window)
        text = complaint.text_masked or ""
        query = (
            select(Incident)
            .where(
                Incident.category_id == category_id,
                Incident.taluka == taluka,
                Incident.status == "open",
                Incident.opened_at >= window_start,
                Incident.opened_at <= window_end,
            )
            .order_by(Incident.opened_at, Incident.incident_id)
        )
        if locality is None:
            query = query.where(Incident.locality_norm.is_(None))
        else:
            query = query.where(Incident.locality_norm == locality)
        candidates = list(await db.scalars(query))
        target: Incident | None = None
        for incident in candidates:
            if len(text.strip()) < SHORT_TEXT:
                target = incident
                break
            similar = await db.scalar(
                select(func.similarity(Complaint.text_masked, text))
                .join(
                    IncidentComplaint,
                    IncidentComplaint.complaint_id == Complaint.complaint_id,
                )
                .where(IncidentComplaint.incident_id == incident.incident_id)
                .where(func.similarity(Complaint.text_masked, text) >= threshold)
                .limit(1)
            )
            if similar is not None:
                target = incident
                break
        if target is None:
            target = Incident(
                incident_id=new_ulid(),
                category_id=category_id,
                taluka=taluka,
                locality_norm=locality,
                status="open",
                opened_at=filed_at,
                closed_at=None,
                data_origin=SYNTHETIC if complaint.data_origin == SYNTHETIC else "live",
                created_at=moment,
            )
            db.add(target)
            await db.flush()
            created += 1
        elif complaint.data_origin == SYNTHETIC:
            target.data_origin = SYNTHETIC
        db.add(
            IncidentComplaint(
                incident_id=target.incident_id,
                complaint_id=complaint.complaint_id,
            )
        )
        assigned.add(complaint.complaint_id)
        grouped += 1
    await db.flush()

    # Close only incidents whose reports are all closed/rejected; otherwise keep open.
    all_incidents = list(await db.scalars(select(Incident)))
    for incident in all_incidents:
        member_statuses = list(
            await db.scalars(
                select(Complaint.status)
                .join(
                    IncidentComplaint,
                    IncidentComplaint.complaint_id == Complaint.complaint_id,
                )
                .where(IncidentComplaint.incident_id == incident.incident_id)
            )
        )
        if not member_statuses:
            continue
        should_resolve = all(status in CLOSED_STATUSES for status in member_statuses)
        if should_resolve and incident.status != "resolved":
            incident.status = "resolved"
            last_dates = list(
                await db.scalars(
                    select(func.coalesce(Complaint.closed_at, Complaint.status_changed_at))
                    .join(
                        IncidentComplaint,
                        IncidentComplaint.complaint_id == Complaint.complaint_id,
                    )
                    .where(IncidentComplaint.incident_id == incident.incident_id)
                )
            )
            dated = [_utc(value) for value in last_dates if value is not None]
            incident.closed_at = max(dated) if dated else moment
            resolved += 1
        elif not should_resolve and incident.status == "resolved":
            incident.status = "open"
            incident.closed_at = None
    await db.flush()
    return HotspotReport(
        incidents_created=created,
        complaints_grouped=grouped,
        incidents_resolved=resolved,
    )


@dataclass(frozen=True)
class ProposalInfo:
    proposal_id: str
    category_id: str
    related_category_ids: list[str]
    taluka: str
    locality_norm: str | None
    incident_ids: list[str]
    case_ids: list[str]
    recurrence_count: int
    window_days: int
    suggestion: str
    uncertainty: str
    summary: str
    status: str
    data_origin: str
    created_at: datetime
    decided_by: str | None = None
    decided_at: datetime | None = None
    decision_reason: str | None = None


def _info(row: HotspotProposal) -> ProposalInfo:
    return ProposalInfo(
        proposal_id=row.proposal_id,
        category_id=row.category_id,
        related_category_ids=list(row.related_category_ids or []),
        taluka=row.taluka,
        locality_norm=row.locality_norm,
        incident_ids=list(row.incident_ids or []),
        case_ids=list(row.case_ids or []),
        recurrence_count=row.recurrence_count,
        window_days=row.window_days,
        suggestion=row.suggestion,
        uncertainty=row.uncertainty,
        summary=row.summary,
        status=row.status,
        data_origin=row.data_origin,
        created_at=row.created_at,
        decided_by=row.decided_by,
        decided_at=row.decided_at,
        decision_reason=row.decision_reason,
    )


async def detect_recurrence(
    db: AsyncSession,
    *,
    recurrence_window_days: int | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> HotspotReport:
    """Create at most one proposal for each linked incident sequence."""
    window = (
        recurrence_window_days
        if recurrence_window_days is not None
        else int(
            _settings_number(
                settings,
                "hotspot_recurrence_window_days",
                DEFAULT_RECURRENCE_WINDOW_DAYS,
            )
        )
    )
    moment = _utc(now) if now is not None else await business_now(db)
    pairs = _related_pairs(
        getattr(settings, "hotspot_related_categories", []) if settings is not None else []
    )
    incidents = list(await db.scalars(select(Incident).order_by(Incident.opened_at)))
    if not incidents:
        return HotspotReport()
    members_by_incident: dict[str, list[Complaint]] = defaultdict(list)
    rows = list(
        await db.execute(
            select(IncidentComplaint.incident_id, Complaint)
            .join(Complaint, Complaint.complaint_id == IncidentComplaint.complaint_id)
            .order_by(Complaint.filed_at, Complaint.complaint_id)
        )
    )
    for incident_id, complaint in rows:
        members_by_incident[incident_id].append(complaint)

    covered: set[str] = set()
    created = 0
    for current in sorted(
        incidents, key=lambda item: (_utc(item.opened_at), item.incident_id), reverse=True
    ):
        if current.incident_id in covered:
            continue
        current_open = _utc(current.opened_at)
        earlier: list[Incident] = []
        for candidate in incidents:
            if candidate.incident_id == current.incident_id:
                continue
            if candidate.status != "resolved" or candidate.closed_at is None:
                continue
            closed_at = _utc(candidate.closed_at)
            if closed_at > current_open:
                continue
            if current_open - closed_at > timedelta(days=window):
                continue
            if candidate.taluka != current.taluka:
                continue
            if normalize_locality(candidate.locality_norm) != normalize_locality(
                current.locality_norm
            ):
                continue
            if not _is_related(current.category_id, candidate.category_id, pairs):
                continue
            earlier.append(candidate)
        if not earlier:
            continue
        group = [current, *earlier]
        incident_ids = sorted(item.incident_id for item in group)
        digest = sha256("|".join(incident_ids).encode()).hexdigest()[:16]
        dedupe = (
            f"hotspot:{current.category_id}:{current.taluka}:"
            f"{current.locality_norm or '-'}:{digest}"
        )
        if not await claim_trigger(db, dedupe):
            covered.update(incident_ids)
            continue
        cases: list[Complaint] = []
        for incident in group:
            cases.extend(members_by_incident.get(incident.incident_id, []))
        case_ids = sorted({case.public_id for case in cases})
        category_ids = sorted(
            {
                incident.category_id
                for incident in group
                if incident.category_id != current.category_id
            }
        )
        synthetic = any(
            case.data_origin == SYNTHETIC or incident.data_origin == SYNTHETIC
            for incident, case in (
                (incident, member)
                for incident in group
                for member in members_by_incident.get(incident.incident_id, [])
            )
        )
        locality = current.locality_norm or current.taluka
        category = await db.get(Category, current.category_id)
        label = category.category if category is not None else current.category_id
        suggestion = (
            f"Possible cause: repeated {label} reports around {locality}. "
            f"Arrange a preventive inspection at {locality} to look for a shared cause."
        )
        if synthetic:
            uncertainty = (
                "Demo/synthetic history: this pattern may be false and must be verified "
                "against live reports."
            )
        else:
            uncertainty = (
                "These incidents may share a possible cause, but the link is not confirmed "
                "and requires inspection."
            )
        summary = (
            f"Possible cause of {len(group)} recurring {label} incidents in {locality} "
            f"within {window} days."
        )
        proposal = HotspotProposal(
            proposal_id=new_ulid(),
            category_id=current.category_id,
            related_category_ids=category_ids,
            taluka=current.taluka,
            locality_norm=current.locality_norm,
            incident_ids=incident_ids,
            case_ids=case_ids,
            recurrence_count=len(group),
            window_days=window,
            suggestion=suggestion,
            uncertainty=uncertainty,
            summary=summary,
            status="open",
            data_origin=SYNTHETIC if synthetic else "live",
            created_at=moment,
        )
        db.add(proposal)
        await db.flush()
        await append_event(
            db,
            complaint_id=None,
            actor_type="system",
            action="hotspot_proposal_created",
            detail={
                "proposal_id": proposal.proposal_id,
                "incident_count": len(group),
                "case_count": len(case_ids),
                "data_origin": proposal.data_origin,
            },
        )
        await db.flush()
        covered.update(incident_ids)
        created += 1
    await db.flush()
    return HotspotReport(proposals_created=created)


class ProposalNotFound(LookupError):
    pass


@dataclass(frozen=True)
class ProposalDecision:
    proposal_id: str
    status: str
    decided_by: str
    decided_at: datetime
    decision_reason: str | None


async def decide_proposal(
    db: AsyncSession,
    *,
    proposal_id: str,
    decision: str,
    actor_id: str,
    reason: str | None = None,
    now: datetime | None = None,
) -> ProposalDecision:
    if decision not in ("accept", "reject"):
        raise ValueError("decision must be accept or reject")
    row = await db.scalar(
        select(HotspotProposal).where(HotspotProposal.proposal_id == proposal_id).with_for_update()
    )
    if row is None:
        raise ProposalNotFound(proposal_id)
    moment = _utc(now) if now is not None else await business_now(db)
    row.status = "accepted" if decision == "accept" else "rejected"
    row.decided_by = actor_id
    row.decided_at = moment
    row.decision_reason = reason.strip() if reason and reason.strip() else None
    await append_event(
        db,
        complaint_id=None,
        actor_type="system",
        actor_id=actor_id,
        action="hotspot_proposal_decided",
        detail={
            "proposal_id": row.proposal_id,
            "decision": decision,
            "has_reason": row.decision_reason is not None,
        },
    )
    await db.flush()
    return ProposalDecision(
        proposal_id=row.proposal_id,
        status=row.status,
        decided_by=actor_id,
        decided_at=moment,
        decision_reason=row.decision_reason,
    )


async def list_proposals(
    db: AsyncSession,
    *,
    status: str | None = None,
    taluka: str | None = None,
    limit: int = 100,
) -> list[ProposalInfo]:
    query = select(HotspotProposal).order_by(
        HotspotProposal.created_at.desc(), HotspotProposal.proposal_id
    )
    if status:
        query = query.where(HotspotProposal.status == status)
    if taluka:
        query = query.where(HotspotProposal.taluka == taluka)
    rows = list(await db.scalars(query.limit(limit)))
    return [_info(row) for row in rows]


async def get_proposal(db: AsyncSession, proposal_id: str) -> ProposalInfo:
    row = await db.get(HotspotProposal, proposal_id)
    if row is None:
        raise ProposalNotFound(proposal_id)
    return _info(row)


__all__ = [
    "HotspotReport",
    "ProposalDecision",
    "ProposalInfo",
    "ProposalNotFound",
    "decide_proposal",
    "detect_recurrence",
    "get_proposal",
    "group_incidents",
    "list_proposals",
    "normalize_locality",
]
