"""Complaint state machine: the guard table. Pure code, no database access."""

from dataclasses import dataclass
from enum import StrEnum


class Status(StrEnum):
    DRAFT = "draft"
    SUBMITTED = "submitted"
    TRIAGED = "triaged"
    ASSIGNED = "assigned"
    IN_PROGRESS = "in_progress"
    AWAITING_INFO = "awaiting_info"
    RESOLVED_PENDING_CONFIRMATION = "resolved_pending_confirmation"
    CLOSED = "closed"
    ESCALATED = "escalated"
    REOPENED = "reopened"
    REJECTED = "rejected"
    FLAGGED_FOR_REVIEW = "flagged_for_review"


class Actor(StrEnum):
    AGENT = "agent"
    OFFICER = "officer"
    CITIZEN = "citizen"
    SYSTEM = "system"


@dataclass(frozen=True, slots=True)
class Rule:
    from_status: Status
    to_status: Status
    actor: Actor
    requires_reason: bool = False


S, A = Status, Actor

TRANSITIONS: tuple[Rule, ...] = (
    Rule(S.DRAFT, S.SUBMITTED, A.CITIZEN),
    Rule(S.DRAFT, S.SUBMITTED, A.SYSTEM),
    Rule(S.SUBMITTED, S.TRIAGED, A.AGENT),
    Rule(S.SUBMITTED, S.TRIAGED, A.SYSTEM),
    Rule(S.SUBMITTED, S.FLAGGED_FOR_REVIEW, A.AGENT),
    Rule(S.SUBMITTED, S.FLAGGED_FOR_REVIEW, A.SYSTEM),
    Rule(S.TRIAGED, S.ASSIGNED, A.AGENT),
    Rule(S.TRIAGED, S.ASSIGNED, A.OFFICER),
    Rule(S.TRIAGED, S.ASSIGNED, A.SYSTEM),
    Rule(S.TRIAGED, S.FLAGGED_FOR_REVIEW, A.AGENT),
    Rule(S.TRIAGED, S.FLAGGED_FOR_REVIEW, A.SYSTEM),
    Rule(S.FLAGGED_FOR_REVIEW, S.ASSIGNED, A.OFFICER),
    Rule(S.FLAGGED_FOR_REVIEW, S.REJECTED, A.OFFICER, requires_reason=True),
    Rule(S.ASSIGNED, S.IN_PROGRESS, A.OFFICER),
    Rule(S.ASSIGNED, S.ESCALATED, A.SYSTEM),
    Rule(S.IN_PROGRESS, S.AWAITING_INFO, A.OFFICER),
    Rule(S.IN_PROGRESS, S.RESOLVED_PENDING_CONFIRMATION, A.OFFICER),
    Rule(S.IN_PROGRESS, S.ESCALATED, A.SYSTEM),
    Rule(S.AWAITING_INFO, S.IN_PROGRESS, A.CITIZEN),
    Rule(S.AWAITING_INFO, S.IN_PROGRESS, A.OFFICER),
    Rule(S.RESOLVED_PENDING_CONFIRMATION, S.CLOSED, A.CITIZEN),
    Rule(S.RESOLVED_PENDING_CONFIRMATION, S.CLOSED, A.OFFICER, requires_reason=True),
    Rule(S.RESOLVED_PENDING_CONFIRMATION, S.REOPENED, A.CITIZEN),
    Rule(S.CLOSED, S.REOPENED, A.CITIZEN),
    Rule(S.REOPENED, S.IN_PROGRESS, A.OFFICER),
    Rule(S.REOPENED, S.ESCALATED, A.SYSTEM),
    Rule(S.ESCALATED, S.IN_PROGRESS, A.OFFICER),
)

_REQUIRES_REASON = {(r.from_status, r.to_status, r.actor): r.requires_reason for r in TRANSITIONS}


class TransitionError(Exception):
    """Base class for refused status changes."""


class TransitionNotAllowed(TransitionError):
    pass


class ReasonRequired(TransitionError):
    pass


class SensitiveCloseForbidden(TransitionError):
    pass


def actor_for_role(role: str) -> Actor:
    """Map a signed-in role to a guard table actor. Admins act as officers."""
    roles = {"citizen": A.CITIZEN, "officer": A.OFFICER, "admin": A.OFFICER}
    try:
        return roles[role]
    except KeyError:
        raise TransitionNotAllowed(f"Role {role!r} cannot change status") from None


def validate_transition(
    current: Status,
    target: Status,
    actor: Actor,
    *,
    sensitive: bool,
    reason: str | None = None,
) -> None:
    """Raise a TransitionError unless this status change is allowed."""
    # P1: checked first, so it holds even if the table changes.
    if sensitive and target is S.CLOSED and actor in (A.AGENT, A.SYSTEM):
        raise SensitiveCloseForbidden(
            "Sensitive complaints cannot be closed by an agent or the system"
        )

    requires_reason = _REQUIRES_REASON.get((current, target, actor))
    if requires_reason is None:
        raise TransitionNotAllowed(f"{actor} cannot move {current} to {target}")
    if requires_reason and not (reason and reason.strip()):
        raise ReasonRequired(f"A reason is required to move {current} to {target}")
