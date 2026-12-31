"""Reopening and escalation ladder (Extensions E7 / addendum A5).

One trigger is one transaction: lock the complaint row, claim the durable trigger key,
advance one level or raise the human intervention flag at the top, then write the
escalation event, audit event and outbox notifications. The caller commits.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import new_ulid
from app.db.models import (
    Complaint,
    EscalationAssignment,
    EscalationEvent,
    Outbox,
)
from app.domain.audit import append_event
from app.domain.clock import business_now
from app.domain.notifications import (
    TOPIC_ADMIN_ESCALATION_ASSIGNMENT,
    TOPIC_ADMIN_ESCALATION_HUMAN,
    TOPIC_ESCALATED_CITIZEN,
    TOPIC_ESCALATION_OWNER,
    stable_ulid,
)
from app.domain.policy import DEFAULT_ESCALATION_HOURS, effective_policy
from app.domain.routing import change_status
from app.domain.state_machine import Actor, Status
from app.domain.triggers import claim_trigger

TRIGGER_TYPES = frozenset({"dispute", "sla_missed", "level_deadline_missed"})
ESCALATABLE = frozenset({Status.ASSIGNED, Status.IN_PROGRESS, Status.REOPENED})
SILENT = frozenset({Status.CLOSED, Status.REJECTED})
TOP_LEVEL = 2


@dataclass(frozen=True)
class EscalationReport:
    triggered: int = 0
    advanced: int = 0
    human_flagged: int = 0


async def _lock_complaint(db: AsyncSession, complaint_id: str) -> Complaint | None:
    return await db.scalar(
        select(Complaint)
        .where(Complaint.complaint_id == complaint_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def escalation_hours_for_complaint(db: AsyncSession, complaint: Complaint) -> tuple[int, int]:
    """Effective supervisor/senior hours from the complaint's own policy version."""
    if complaint.policy_version_id is not None and complaint.category_id is not None:
        try:
            policy = await effective_policy(
                db,
                complaint.policy_version_id,
                complaint.category_id,
                complaint.taluka,
            )
            return policy.escalation_hours
        except LookupError:
            pass
    return DEFAULT_ESCALATION_HOURS


async def _assignment_owner(db: AsyncSession, department_id: str | None, level: int) -> str | None:
    if department_id is None:
        return None
    assignment = await db.get(EscalationAssignment, (department_id, level))
    return assignment.staff_id if assignment is not None else None


async def _enqueue_once(
    db: AsyncSession,
    *,
    outbox_id: str,
    topic: str,
    payload: dict[str, str | int | bool],
) -> bool:
    statement = (
        insert(Outbox)
        .values(id=outbox_id, topic=topic, payload=payload)
        .on_conflict_do_nothing(index_elements=["id"])
        .returning(Outbox.id)
    )
    return await db.scalar(statement) is not None


async def trigger_escalation(
    db: AsyncSession,
    complaint: Complaint,
    trigger_type: str,
    *,
    now_key: str,
) -> EscalationEvent | None:
    """Process one escalation trigger once. The caller commits."""
    if trigger_type not in TRIGGER_TYPES:
        raise ValueError(f"unknown escalation trigger type: {trigger_type}")

    locked = await _lock_complaint(db, complaint.complaint_id)
    if locked is None:
        return None
    complaint = locked
    status = Status(complaint.status)
    if status in SILENT:
        return None
    if not await claim_trigger(db, now_key):
        return None

    now = await business_now(db)
    supervisor_hours, senior_hours = await escalation_hours_for_complaint(db, complaint)
    hours = (supervisor_hours, senior_hours)
    level_from = int(complaint.escalation_level or 0)
    assignment_missing = False

    if level_from >= TOP_LEVEL:
        complaint.human_intervention_required = True
        level_to: int | None = None
        owner: str | None = None
        due_at = complaint.escalation_due_at
        await _enqueue_once(
            db,
            outbox_id=stable_ulid(TOPIC_ADMIN_ESCALATION_HUMAN, now_key),
            topic=TOPIC_ADMIN_ESCALATION_HUMAN,
            payload={
                "complaint_id": complaint.complaint_id,
                "trigger_key": now_key,
                "escalation_level": level_from,
            },
        )
    else:
        level_to = level_from + 1
        owner = await _assignment_owner(db, complaint.department_id, level_to)
        if owner is None:
            assignment_missing = True
            await _enqueue_once(
                db,
                outbox_id=stable_ulid(TOPIC_ADMIN_ESCALATION_ASSIGNMENT, now_key),
                topic=TOPIC_ADMIN_ESCALATION_ASSIGNMENT,
                payload={
                    "complaint_id": complaint.complaint_id,
                    "trigger_key": now_key,
                    "escalation_level": level_to,
                    "department_id": complaint.department_id or "",
                },
            )
        else:
            complaint.assigned_staff_id = owner
        due_at = now + timedelta(hours=hours[level_to - 1])
        complaint.escalation_level = level_to
        complaint.escalation_due_at = due_at
        if status in ESCALATABLE:
            await change_status(
                db,
                complaint,
                Status.ESCALATED,
                Actor.SYSTEM,
                policy_rule=f"escalation_{trigger_type}",
                detail={"trigger_type": trigger_type, "level": level_to},
            )
        # Already escalated keeps its status; unsupported statuses keep status too.

    if owner is not None:
        await _enqueue_once(
            db,
            outbox_id=stable_ulid(TOPIC_ESCALATION_OWNER, now_key, owner),
            topic=TOPIC_ESCALATION_OWNER,
            payload={
                "complaint_id": complaint.complaint_id,
                "owner_staff_id": owner,
                "escalation_level": level_to if level_to is not None else level_from,
            },
        )
    await _enqueue_once(
        db,
        outbox_id=stable_ulid(TOPIC_ESCALATED_CITIZEN, now_key),
        topic=TOPIC_ESCALATED_CITIZEN,
        payload={
            "complaint_id": complaint.complaint_id,
            "escalation_level": level_to if level_to is not None else level_from,
        },
    )

    detail_json = {
        "trigger_type": trigger_type,
        "trigger_key": now_key,
        "policy_version_id": complaint.policy_version_id,
        "supervisor_hours": supervisor_hours,
        "senior_hours": senior_hours,
        "human_intervention_required": bool(complaint.human_intervention_required),
        "assignment_missing": assignment_missing,
    }
    event = EscalationEvent(
        event_id=new_ulid(),
        complaint_id=complaint.complaint_id,
        trigger_type=trigger_type,
        trigger_key=now_key,
        level_from=level_from,
        level_to=level_to,
        owner_staff_id=owner,
        due_at=due_at,
        detail_json=detail_json,
        created_at=now,
    )
    db.add(event)
    await append_event(
        db,
        complaint_id=complaint.complaint_id,
        actor_type="system",
        action="escalation_triggered",
        policy_rule=trigger_type,
        detail={
            "trigger_key": now_key,
            "trigger_type": trigger_type,
            "level_from": level_from,
            "level_to": level_to,
            "owner_staff_id": owner,
            "due_at": due_at.astimezone(UTC).isoformat() if due_at is not None else None,
            "human_intervention_required": bool(complaint.human_intervention_required),
            "assignment_missing": assignment_missing,
        },
    )
    await db.flush()
    return event


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


async def check_escalations(
    db: AsyncSession, *, now: datetime | None = None, limit: int = 200
) -> EscalationReport:
    """Trigger missed overall SLA and per-level deadlines. The caller commits."""
    moment = (now or await business_now(db)).astimezone(UTC)
    due = list(
        await db.scalars(
            select(Complaint)
            .where(
                Complaint.status.not_in(["closed", "rejected"]),
                (
                    (Complaint.sla_due_at.is_not(None) & (Complaint.sla_due_at <= moment))
                    | (
                        (Complaint.escalation_level >= 1)
                        & Complaint.escalation_due_at.is_not(None)
                        & (Complaint.escalation_due_at <= moment)
                    )
                ),
            )
            .order_by(Complaint.complaint_id)
            .limit(limit)
        )
    )

    triggered = advanced = human = 0
    for complaint in due:
        level_at_start = int(complaint.escalation_level or 0)
        level_due_at_start = complaint.escalation_due_at
        if complaint.sla_due_at is not None and complaint.sla_due_at <= moment:
            event = await trigger_escalation(
                db,
                complaint,
                "sla_missed",
                now_key=f"sla:{complaint.complaint_id}:{_iso(complaint.sla_due_at)}",
            )
            if event is not None:
                triggered += 1
                if event.level_to is not None:
                    advanced += 1
                elif event.detail_json and event.detail_json.get("human_intervention_required"):
                    human += 1
        if level_at_start >= 1 and level_due_at_start is not None and level_due_at_start <= moment:
            event = await trigger_escalation(
                db,
                complaint,
                "level_deadline_missed",
                now_key=(
                    f"level:{complaint.complaint_id}:{level_at_start}:{_iso(level_due_at_start)}"
                ),
            )
            if event is not None:
                triggered += 1
                if event.level_to is not None:
                    advanced += 1
                elif event.detail_json and event.detail_json.get("human_intervention_required"):
                    human += 1
    return EscalationReport(triggered=triggered, advanced=advanced, human_flagged=human)
