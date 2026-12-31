"""Duplicate clusters: derivation, listing and whitelisted actions (spec 14.1)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import new_ulid
from app.db.models import (
    Category,
    ClusterMember,
    Complaint,
    ComplaintCluster,
    ReviewItem,
    StaffUser,
)
from app.domain.audit import append_event
from app.domain.autonomy import AutonomyDecision, autonomy_decision
from app.domain.masking import mask_text
from app.domain.risk import LEVEL_RANK, RiskSummary, risk_for_complaints
from app.domain.search.retrieval import ComplaintHit, find_similar_complaints

CLUSTER_ACTIONS: frozenset[str] = frozenset(
    {
        "merge_members",
        "mark_duplicate",
        "assign_officer",
        "escalate",
        "confirm",
        "reject",
        "split",
    }
)

OPEN_STATUSES = (
    "submitted",
    "classified",
    "flagged_for_review",
    "assigned",
    "in_progress",
    "reopened",
    "escalated",
    "resolved_pending_confirmation",
)


class UnknownClusterAction(ValueError):
    pass


class ClusterNotFound(LookupError):
    pass


@dataclass(frozen=True)
class ClusterMemberInfo:
    complaint_id: str
    public_id: str
    status: str
    category_id: str | None
    filed_at: datetime
    sensitive: bool
    identity_hidden: bool
    masked_snippet: str | None


@dataclass(frozen=True)
class ClusterInfo:
    cluster_id: str
    category_id: str | None
    category_label: str | None
    department_id: str | None
    status: str
    size: int
    sealed: bool
    first_seen_at: datetime
    last_seen_at: datetime
    shared_summary: str | None
    risk_level: str | None = None
    risk_score: float | None = None
    root_cause_review_flagged: bool = False


@dataclass(frozen=True)
class ClusterDetail:
    cluster: ClusterInfo
    members: tuple[ClusterMemberInfo, ...]


@dataclass(frozen=True)
class ClusterActionResult:
    cluster_id: str
    action: str
    status: str
    member_count: int
    outcome: str
    rule_id: str
    applied: bool
    review_id: str | None = None

    def as_detail(self) -> dict[str, str | int | bool | None]:
        return {
            "cluster_id": self.cluster_id,
            "action": self.action,
            "status": self.status,
            "member_count": self.member_count,
            "autonomy_outcome": self.outcome,
            "autonomy_rule_id": self.rule_id,
            "applied": self.applied,
            "review_id": self.review_id,
        }


def _scope_filter(department_scope: tuple[str, ...] | None) -> list[Any]:
    if department_scope is None:
        return []
    return [ComplaintCluster.department_id.in_(department_scope)]


def _member_snippet(complaint: Complaint) -> str | None:
    if complaint.sensitive or complaint.identity_hidden:
        return None
    text = mask_text(complaint.text_masked or "").strip()
    return text[:200] or None


def _summary_for(member_count: int, category_id: str | None, sealed: bool) -> str:
    kind = "Sealed complaints" if sealed else "Complaints"
    suffix = f" in category {category_id}" if category_id else ""
    return f"{kind}: {member_count} grouped duplicate(s){suffix}."


async def _active_members(
    db: AsyncSession, cluster_id: str
) -> list[tuple[ClusterMember, Complaint]]:
    rows = (
        await db.execute(
            select(ClusterMember, Complaint)
            .join(Complaint, Complaint.complaint_id == ClusterMember.complaint_id)
            .where(
                ClusterMember.cluster_id == cluster_id,
                ClusterMember.unmerged_at.is_(None),
            )
            .order_by(Complaint.filed_at, Complaint.complaint_id)
        )
    ).all()
    return [(row[0], row[1]) for row in rows]


def _cluster_info(
    cluster: ComplaintCluster,
    category_label: str | None,
    risk: RiskSummary | None = None,
) -> ClusterInfo:
    return ClusterInfo(
        cluster_id=cluster.cluster_id,
        category_id=cluster.category_id,
        category_label=category_label,
        department_id=cluster.department_id,
        status=cluster.status,
        size=int(cluster.member_count),
        sealed=bool(cluster.sealed),
        first_seen_at=cluster.first_seen_at,
        last_seen_at=cluster.last_seen_at,
        shared_summary=cluster.shared_summary,
        risk_level=risk.level if risk is not None else None,
        risk_score=risk.score if risk is not None else None,
        root_cause_review_flagged=bool(cluster.root_cause_review_flagged),
    )


def _pick_cluster_risk(rows: list[RiskSummary]) -> RiskSummary | None:
    if not rows:
        return None
    best = max(rows, key=lambda item: (LEVEL_RANK.get(item.level, 0), item.score))
    return RiskSummary(level=best.level, score=best.score)


async def _cluster_risks(db: AsyncSession, cluster_ids: list[str]) -> dict[str, RiskSummary]:
    if not cluster_ids:
        return {}
    member_rows = (
        await db.execute(
            select(ClusterMember.cluster_id, ClusterMember.complaint_id).where(
                ClusterMember.cluster_id.in_(cluster_ids),
                ClusterMember.unmerged_at.is_(None),
            )
        )
    ).all()
    complaint_ids = [complaint_id for _cid, complaint_id in member_rows]
    risk_map = await risk_for_complaints(db, complaint_ids)
    grouped: dict[str, list[RiskSummary]] = {}
    for cluster_id, complaint_id in member_rows:
        summary = risk_map.get(complaint_id)
        if summary is not None:
            grouped.setdefault(cluster_id, []).append(summary)
    result: dict[str, RiskSummary] = {}
    for cluster_id, summaries in grouped.items():
        picked = _pick_cluster_risk(summaries)
        if picked is not None:
            result[cluster_id] = picked
    return result


async def list_clusters(
    db: AsyncSession,
    *,
    department_scope: tuple[str, ...] | None,
    status: str = "open",
    limit: int = 100,
) -> list[ClusterInfo]:
    query = (
        select(ComplaintCluster, Category.category)
        .outerjoin(Category, Category.category_id == ComplaintCluster.category_id)
        .where(*_scope_filter(department_scope))
        .order_by(ComplaintCluster.last_seen_at.desc(), ComplaintCluster.cluster_id)
    )
    if status != "all":
        query = query.where(ComplaintCluster.status == status)
    rows = (await db.execute(query.limit(max(1, min(limit, 200))))).all()
    risks = await _cluster_risks(db, [row[0].cluster_id for row in rows])
    return [_cluster_info(row[0], row[1], risks.get(row[0].cluster_id)) for row in rows]


async def get_cluster_detail(
    db: AsyncSession,
    *,
    cluster_id: str,
    department_scope: tuple[str, ...] | None,
) -> ClusterDetail:
    row = (
        await db.execute(
            select(ComplaintCluster, Category.category)
            .outerjoin(Category, Category.category_id == ComplaintCluster.category_id)
            .where(
                ComplaintCluster.cluster_id == cluster_id,
                *_scope_filter(department_scope),
            )
        )
    ).first()
    if row is None:
        raise ClusterNotFound(cluster_id)
    cluster, label = row
    members: list[ClusterMemberInfo] = []
    for _member, complaint in await _active_members(db, cluster_id):
        members.append(
            ClusterMemberInfo(
                complaint_id=complaint.complaint_id,
                public_id=complaint.public_id,
                status=complaint.status,
                category_id=complaint.category_id,
                filed_at=complaint.filed_at,
                sensitive=bool(complaint.sensitive),
                identity_hidden=bool(complaint.identity_hidden),
                masked_snippet=_member_snippet(complaint),
            )
        )
    risks = await _cluster_risks(db, [cluster.cluster_id])
    return ClusterDetail(
        cluster=_cluster_info(cluster, label, risks.get(cluster.cluster_id)),
        members=tuple(members),
    )


async def _refresh_cluster_stats(
    db: AsyncSession, cluster: ComplaintCluster, *, now: datetime
) -> None:
    active = await _active_members(db, cluster.cluster_id)
    cluster.member_count = len(active)
    cluster.sealed = bool(active) and all(
        bool(complaint.sensitive or complaint.identity_hidden) for _, complaint in active
    )
    if active:
        cluster.first_seen_at = min(complaint.filed_at for _, complaint in active)
        cluster.last_seen_at = max(complaint.filed_at for _, complaint in active)
    cluster.shared_summary = _summary_for(
        int(cluster.member_count), cluster.category_id, bool(cluster.sealed)
    )
    cluster.updated_at = now


async def apply_cluster_action(
    db: AsyncSession,
    *,
    cluster_id: str,
    action: str,
    actor_type: str,
    actor_id: str,
    department_scope: tuple[str, ...] | None,
    complaint_ids: list[str] | None = None,
    staff_id: str | None = None,
    trace_id: str | None = None,
) -> ClusterActionResult:
    """Apply one whitelisted cluster action, gated by the autonomy dial."""
    if action not in CLUSTER_ACTIONS:
        raise UnknownClusterAction(action)
    cluster = await db.scalar(
        select(ComplaintCluster)
        .where(
            ComplaintCluster.cluster_id == cluster_id,
            *_scope_filter(department_scope),
        )
        .with_for_update()
    )
    if cluster is None:
        raise ClusterNotFound(cluster_id)

    active = await _active_members(db, cluster_id)
    member_ids = {complaint.complaint_id for _, complaint in active}
    sensitive = bool(cluster.sealed) or any(
        bool(complaint.sensitive or complaint.identity_hidden) for _, complaint in active
    )
    dial_action = "cluster_reject" if action == "reject" else action
    decision: AutonomyDecision = await autonomy_decision(
        db,
        category_id=cluster.category_id,
        department_id=cluster.department_id,
        action=dial_action,
        sensitive=sensitive,
    )
    now = datetime.now(UTC)
    target_ids = [cid for cid in (complaint_ids or []) if cid not in member_ids]
    detail: dict[str, str | int | bool | list[str] | None] = {
        "cluster_id": cluster.cluster_id,
        "action": action,
        "requested_ids": list(complaint_ids or []),
        "autonomy_rule_id": decision.rule_id,
        "autonomy_level": decision.level,
        "autonomy_outcome": decision.outcome,
    }
    if staff_id is not None:
        detail["staff_id"] = staff_id

    await append_event(
        db,
        complaint_id=None,
        actor_type=actor_type,
        actor_id=actor_id,
        action="cluster_action",
        detail=detail,
        trace_id=trace_id,
        policy_rule=decision.rule_id,
    )

    if decision.outcome == "block":
        await db.flush()
        return ClusterActionResult(
            cluster_id=cluster.cluster_id,
            action=action,
            status=cluster.status,
            member_count=int(cluster.member_count),
            outcome=decision.outcome,
            rule_id=decision.rule_id,
            applied=False,
        )

    if decision.outcome == "require_review":
        complaint_id = next(iter(sorted(member_ids)), None)
        review_id: str | None = None
        if complaint_id is not None:
            review_id = new_ulid()
            db.add(
                ReviewItem(
                    review_id=review_id,
                    complaint_id=complaint_id,
                    rule=decision.rule_id,
                    suggestion_json={
                        "kind": "cluster_action",
                        "cluster_id": cluster.cluster_id,
                        "action": action,
                        "complaint_ids": list(complaint_ids or []),
                        "staff_id": staff_id,
                    },
                    confidence_label=None,
                    status="open",
                    created_at=now,
                )
            )
        await db.flush()
        return ClusterActionResult(
            cluster_id=cluster.cluster_id,
            action=action,
            status=cluster.status,
            member_count=int(cluster.member_count),
            outcome=decision.outcome,
            rule_id=decision.rule_id,
            applied=False,
            review_id=review_id,
        )

    if action == "merge_members" and target_ids:
        scope_filters: list[Any] = [Complaint.complaint_id.in_(target_ids)]
        if cluster.department_id is not None:
            scope_filters.append(Complaint.department_id == cluster.department_id)
        if cluster.category_id is not None:
            scope_filters.append(Complaint.category_id == cluster.category_id)
        candidates = list(await db.scalars(select(Complaint).where(*scope_filters)))
        existing_rows = list(
            await db.scalars(
                select(ClusterMember).where(
                    ClusterMember.cluster_id == cluster.cluster_id,
                    ClusterMember.complaint_id.in_(
                        [c.complaint_id for c in candidates] if candidates else [""]
                    ),
                )
            )
        )
        existing = {row.complaint_id: row for row in existing_rows}
        for complaint in candidates:
            if complaint.complaint_id in member_ids:
                continue
            if complaint.complaint_id in existing:
                # Splits are final: an unmerged complaint is never re-added.
                continue
            if cluster.sealed and not (complaint.sensitive or complaint.identity_hidden):
                continue
            if not cluster.sealed and (complaint.sensitive or complaint.identity_hidden):
                continue
            db.add(
                ClusterMember(
                    cluster_id=cluster.cluster_id,
                    complaint_id=complaint.complaint_id,
                    added_at=now,
                )
            )
    elif action == "split":
        wanted = set(complaint_ids or [])
        for member, _complaint in active:
            if member.complaint_id in wanted:
                member.unmerged_at = now
    elif action == "mark_duplicate":
        cluster.status = "duplicate"
    elif action == "escalate":
        cluster.status = "escalated"
    elif action == "confirm":
        cluster.status = "confirmed"
    elif action == "reject":
        cluster.status = "rejected"
    elif action == "assign_officer":
        if not staff_id:
            raise ValueError("staff_id is required for assign_officer")
        officer = await db.scalar(
            select(StaffUser).where(StaffUser.staff_id == staff_id, StaffUser.active == 1)
        )
        if officer is None:
            raise ValueError("Unknown or inactive staff member")
        if active:
            await db.execute(
                update(Complaint)
                .where(Complaint.complaint_id.in_(member_ids))
                .values(assigned_staff_id=staff_id)
            )

    await db.flush()
    await _refresh_cluster_stats(db, cluster, now=now)
    await db.flush()
    return ClusterActionResult(
        cluster_id=cluster.cluster_id,
        action=action,
        status=cluster.status,
        member_count=int(cluster.member_count),
        outcome=decision.outcome,
        rule_id=decision.rule_id,
        applied=True,
    )


def _sealed(complaint: Complaint) -> bool:
    return bool(complaint.sensitive or complaint.identity_hidden)


async def refresh_clusters(
    db: AsyncSession,
    *,
    department_scope: tuple[str, ...] | None = None,
    embed_fn: Any = None,
) -> int:
    """Derive clusters from open duplicate lookup and resolved precedents (14.1)."""
    query = select(Complaint).where(Complaint.status.in_(OPEN_STATUSES))
    if department_scope is not None:
        query = query.where(Complaint.department_id.in_(department_scope))
    complaints = list(await db.scalars(query.order_by(Complaint.filed_at, Complaint.complaint_id)))
    if not complaints:
        return 0

    by_id = {complaint.complaint_id: complaint for complaint in complaints}
    parent: dict[str, str] = {
        complaint.complaint_id: complaint.complaint_id for complaint in complaints
    }

    def find(item: str) -> str:
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    def union(left: str, right: str) -> None:
        root_left, root_right = find(left), find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    precedents: dict[str, list[str]] = {}
    for complaint in complaints:
        hits: list[ComplaintHit] = await find_similar_complaints(
            db,
            department_scope=department_scope,
            complaint_id=complaint.complaint_id,
            scope="duplicates_open",
            limit=10,
            embed_fn=embed_fn,
        )
        for hit in hits:
            other = by_id.get(hit.complaint_id)
            if other is None:
                continue
            if _sealed(complaint) != _sealed(other):
                continue
            if complaint.category_id != other.category_id:
                continue
            union(complaint.complaint_id, other.complaint_id)
        resolved_hits = await find_similar_complaints(
            db,
            department_scope=department_scope,
            complaint_id=complaint.complaint_id,
            scope="precedents_resolved",
            limit=3,
            embed_fn=embed_fn,
        )
        pref = [hit.public_id for hit in resolved_hits]
        if pref:
            precedents[complaint.complaint_id] = pref

    groups: dict[str, list[Complaint]] = {}
    for complaint in complaints:
        groups.setdefault(find(complaint.complaint_id), []).append(complaint)

    created = 0
    now = datetime.now(UTC)
    for members in groups.values():
        if len(members) < 2:
            continue
        # Skip complaints that are already active in any cluster.
        ids = [complaint.complaint_id for complaint in members]
        already = set(
            await db.scalars(
                select(ClusterMember.complaint_id).where(
                    ClusterMember.complaint_id.in_(ids),
                    ClusterMember.unmerged_at.is_(None),
                )
            )
        )
        fresh = [complaint for complaint in members if complaint.complaint_id not in already]
        if len(fresh) < 2:
            continue
        root = fresh[0]
        sealed = all(_sealed(complaint) for complaint in fresh)
        cluster_id = new_ulid()
        precedent_ids: list[str] = []
        for complaint in fresh:
            for public_id in precedents.get(complaint.complaint_id, []):
                if public_id not in precedent_ids:
                    precedent_ids.append(public_id)
        summary = _summary_for(len(fresh), root.category_id, sealed)
        if precedent_ids:
            summary = f"{summary} Similar resolved precedents: {', '.join(precedent_ids[:5])}."
        cluster = ComplaintCluster(
            cluster_id=cluster_id,
            category_id=root.category_id,
            department_id=root.department_id,
            status="open",
            member_count=len(fresh),
            sealed=sealed,
            first_seen_at=min(complaint.filed_at for complaint in fresh),
            last_seen_at=max(complaint.filed_at for complaint in fresh),
            shared_summary=summary,
            created_at=now,
            updated_at=now,
        )
        db.add(cluster)
        await db.flush()
        for complaint in fresh:
            db.add(
                ClusterMember(
                    cluster_id=cluster_id,
                    complaint_id=complaint.complaint_id,
                    added_at=now,
                )
            )
        created += 1
    await db.flush()
    return created
