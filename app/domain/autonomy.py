"""Autonomy Dial evaluation (spec 14.3).

Levels: 0 suggest only (review required), 1 act and place on a check list, 2 act
with audit only. Consequential actions (reject, close, reveal) are always blocked
from automatic execution because the dial never changes tier 2. Sensitive and
identity-hiding categories have ceiling 0.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Complaint, PolicyAutonomy, PolicyCategory, PolicyVersion, ReviewItem
from app.domain.audit import append_event

CONSEQUENTIAL_ACTIONS = frozenset(
    {
        "reject",
        "reject_complaint",
        "close",
        "close_complaint",
        "reveal_identity",
        "reveal",
    }
)


@dataclass(frozen=True)
class AutonomyDecision:
    category_id: str | None
    department_id: str | None
    level: int
    ceiling: int
    outcome: str  # block | require_review | auto
    rule_id: str
    policy_version_id: str | None

    def as_context(self) -> dict[str, str | int | None]:
        return {
            "autonomy_level": self.level,
            "autonomy_ceiling": self.ceiling,
            "autonomy_outcome": self.outcome,
            "autonomy_rule_id": self.rule_id,
        }


def default_ceiling(
    *,
    sensitive: bool,
    identity_hiding: bool = False,
    auto_resolution_allowed: bool = False,
) -> int:
    if sensitive or identity_hiding:
        return 0
    return 2 if auto_resolution_allowed else 1


def outcome_for(
    *,
    level: int,
    ceiling: int,
    action: str,
    sensitive: bool = False,
) -> str:
    if action in CONSEQUENTIAL_ACTIONS:
        return "block"
    if sensitive or ceiling <= 0:
        return "block"
    if level <= 0:
        return "require_review"
    return "auto"


def rule_id_for(
    *,
    policy_version_id: str | None,
    department_id: str | None,
    category_id: str | None,
    level: int,
) -> str:
    version = policy_version_id or "legacy"
    return f"autonomy:{version}:{department_id or 'any'}:{category_id or 'any'}:L{level}"


async def _active_version(db: AsyncSession) -> PolicyVersion | None:
    return await db.scalar(select(PolicyVersion).where(PolicyVersion.status == "active").limit(1))


async def _category(db: AsyncSession, version_id: str, category_id: str) -> PolicyCategory | None:
    return await db.scalar(
        select(PolicyCategory).where(
            PolicyCategory.policy_version_id == version_id,
            PolicyCategory.category_id == category_id,
        )
    )


async def get_autonomy_row(
    db: AsyncSession,
    *,
    category_id: str,
    department_id: str | None = None,
) -> tuple[PolicyAutonomy | None, PolicyCategory | None, PolicyVersion | None]:
    version = await _active_version(db)
    if version is None:
        return None, None, None
    category = await _category(db, version.policy_version_id, category_id)
    resolved_department = department_id or (
        category.responsible_department_id if category is not None else None
    )
    if resolved_department is None:
        return None, category, version
    row = await db.scalar(
        select(PolicyAutonomy).where(
            PolicyAutonomy.policy_version_id == version.policy_version_id,
            PolicyAutonomy.department_id == resolved_department,
            PolicyAutonomy.category_id == category_id,
        )
    )
    return row, category, version


async def autonomy_decision(
    db: AsyncSession,
    *,
    category_id: str | None,
    department_id: str | None = None,
    action: str,
    sensitive: bool = False,
) -> AutonomyDecision:
    """Resolve the dial level for a category/department and gate one action."""
    if category_id is not None:
        row, category, version = await get_autonomy_row(
            db, category_id=category_id, department_id=department_id
        )
    else:
        row, category, version = None, None, await _active_version(db)

    resolved_department = department_id or (
        category.responsible_department_id if category is not None else None
    )
    if row is not None:
        level, ceiling = int(row.level), int(row.ceiling)
        rule_id = row.rule_id
        version_id: str | None = row.policy_version_id
    else:
        ceiling = default_ceiling(
            sensitive=sensitive,
            identity_hiding=bool(category.identity_hiding) if category else False,
            auto_resolution_allowed=(bool(category.auto_resolution_allowed) if category else False),
        )
        level = min(1, ceiling)
        version_id = version.policy_version_id if version is not None else None
        rule_id = rule_id_for(
            policy_version_id=version_id,
            department_id=resolved_department,
            category_id=category_id,
            level=level,
        )

    outcome = outcome_for(level=level, ceiling=ceiling, action=action, sensitive=sensitive)
    return AutonomyDecision(
        category_id=category_id,
        department_id=resolved_department,
        level=level,
        ceiling=ceiling,
        outcome=outcome,
        rule_id=rule_id,
        policy_version_id=version_id,
    )


MOVEMENT_MIN_DECISIONS = 20
PROMOTE_ACCEPTANCE = 0.90
DEMOTE_ACCEPTANCE = 0.75


@dataclass(frozen=True)
class AutonomyMovement:
    policy_version_id: str
    department_id: str
    category_id: str
    old_level: int
    new_level: int
    ceiling: int
    accepted: int
    total: int
    rate: float
    rule_id: str
    movement: str  # promoted | demoted | unchanged


@dataclass(frozen=True)
class AutonomyMovementReport:
    evaluated: int = 0
    promoted: int = 0
    demoted: int = 0
    unchanged: int = 0
    movements: tuple[AutonomyMovement, ...] = ()


async def evaluate_autonomy_movements(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    limit: int | None = None,
) -> AutonomyMovementReport:
    """Apply the nightly autonomy dial movement rule (spec 14.3, user Slice B).

    Decisions are review-item outcomes for the same department/category/policy snapshot
    since the row's last evaluation cursor. Approved is accepted; edited and overridden
    are not. At least 20 decisions are required, and at most one level moves per run.
    The caller commits.
    """
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    active = await _active_version(db)
    if active is None:
        return AutonomyMovementReport()
    query = (
        select(PolicyAutonomy)
        .where(PolicyAutonomy.policy_version_id == active.policy_version_id)
        .order_by(
            PolicyAutonomy.department_id,
            PolicyAutonomy.category_id,
        )
    )
    if limit is not None:
        query = query.limit(limit)
    rows = list(await db.scalars(query))
    evaluated = promoted = demoted = unchanged = 0
    movements: list[AutonomyMovement] = []
    for row in rows:
        decision_query = (
            select(ReviewItem)
            .join(Complaint, Complaint.complaint_id == ReviewItem.complaint_id)
            .where(
                ReviewItem.status.in_(("approved", "edited", "overridden")),
                ReviewItem.decided_at.is_not(None),
                Complaint.department_id == row.department_id,
                Complaint.category_id == row.category_id,
                Complaint.policy_version_id == row.policy_version_id,
            )
            .order_by(ReviewItem.decided_at, ReviewItem.review_id)
        )
        if row.last_evaluated_at is not None:
            decision_query = decision_query.where(
                tuple_(ReviewItem.decided_at, ReviewItem.review_id)
                > (row.last_evaluated_at, row.last_evaluated_review_id or "")
            )
        decisions = list(await db.scalars(decision_query))
        total = len(decisions)
        if total < MOVEMENT_MIN_DECISIONS:
            continue
        evaluated += 1
        accepted = sum(1 for item in decisions if item.status == "approved")
        rate = accepted / total
        old_level = int(row.level)
        ceiling = int(row.ceiling)
        new_level = old_level
        movement = "unchanged"
        movement_rule = "autonomy_hold"
        if ceiling <= 0:
            movement_rule = "autonomy_ceiling_zero"
            new_level = 0
        elif rate >= PROMOTE_ACCEPTANCE and old_level < ceiling:
            new_level = old_level + 1
            movement = "promoted"
            movement_rule = "autonomy_promote"
        elif rate < DEMOTE_ACCEPTANCE and old_level > 0:
            new_level = old_level - 1
            movement = "demoted"
            movement_rule = "autonomy_demote"
        elif rate < DEMOTE_ACCEPTANCE:
            movement_rule = "autonomy_floor_zero"
        elif rate >= PROMOTE_ACCEPTANCE:
            movement_rule = "autonomy_at_ceiling"
        new_rule_id = rule_id_for(
            policy_version_id=row.policy_version_id,
            department_id=row.department_id,
            category_id=row.category_id,
            level=new_level,
        )
        row.level = new_level
        row.rule_id = new_rule_id
        row.updated_by = "system"
        row.updated_at = moment
        last = decisions[-1]
        row.last_evaluated_at = last.decided_at
        row.last_evaluated_review_id = last.review_id
        await append_event(
            db,
            complaint_id=None,
            actor_type="system",
            action="autonomy_movement",
            detail={
                "policy_version_id": row.policy_version_id,
                "department_id": row.department_id,
                "category_id": row.category_id,
                "old_level": old_level,
                "new_level": new_level,
                "previous_level": old_level,
                "level": new_level,
                "ceiling": ceiling,
                "accepted": accepted,
                "total": total,
                "acceptance_rate": round(rate, 4),
                "movement": movement,
                "movement_rule": movement_rule,
                "rule_id": new_rule_id,
            },
            policy_rule=new_rule_id,
        )
        if movement == "promoted":
            promoted += 1
        elif movement == "demoted":
            demoted += 1
        else:
            unchanged += 1
        movements.append(
            AutonomyMovement(
                policy_version_id=row.policy_version_id,
                department_id=row.department_id,
                category_id=row.category_id,
                old_level=old_level,
                new_level=new_level,
                ceiling=ceiling,
                accepted=accepted,
                total=total,
                rate=rate,
                rule_id=new_rule_id,
                movement=movement,
            )
        )
        await db.flush()
    return AutonomyMovementReport(
        evaluated=evaluated,
        promoted=promoted,
        demoted=demoted,
        unchanged=unchanged,
        movements=tuple(movements),
    )


def seed_autonomy_row(
    *,
    policy_version_id: str,
    department_id: str,
    category_id: str,
    sensitive: bool,
    identity_hiding: bool,
    auto_resolution_allowed: bool,
    level: int | None = None,
) -> PolicyAutonomy:
    ceiling = default_ceiling(
        sensitive=sensitive,
        identity_hiding=identity_hiding,
        auto_resolution_allowed=auto_resolution_allowed,
    )
    resolved_level = min(1, ceiling) if level is None else max(0, min(level, ceiling))
    return PolicyAutonomy(
        policy_version_id=policy_version_id,
        department_id=department_id,
        category_id=category_id,
        level=resolved_level,
        ceiling=ceiling,
        rule_id=rule_id_for(
            policy_version_id=policy_version_id,
            department_id=department_id,
            category_id=category_id,
            level=resolved_level,
        ),
    )
