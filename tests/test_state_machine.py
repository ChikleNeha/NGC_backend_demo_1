from itertools import product

import pytest

from app.domain.state_machine import (
    Actor,
    ReasonRequired,
    SensitiveCloseForbidden,
    Status,
    TransitionNotAllowed,
    actor_for_role,
    validate_transition,
)

# Written out separately from the implementation, so an accidental edit fails.
EXPECTED = {
    ("draft", "submitted", "citizen"),
    ("draft", "submitted", "system"),
    ("submitted", "triaged", "agent"),
    ("submitted", "triaged", "system"),
    ("submitted", "flagged_for_review", "agent"),
    ("submitted", "flagged_for_review", "system"),
    ("triaged", "assigned", "agent"),
    ("triaged", "assigned", "officer"),
    ("triaged", "assigned", "system"),
    ("triaged", "flagged_for_review", "agent"),
    ("triaged", "flagged_for_review", "system"),
    ("flagged_for_review", "assigned", "officer"),
    ("flagged_for_review", "rejected", "officer"),
    ("assigned", "in_progress", "officer"),
    ("assigned", "escalated", "system"),
    ("in_progress", "awaiting_info", "officer"),
    ("in_progress", "resolved_pending_confirmation", "officer"),
    ("in_progress", "escalated", "system"),
    ("awaiting_info", "in_progress", "citizen"),
    ("awaiting_info", "in_progress", "officer"),
    ("resolved_pending_confirmation", "closed", "citizen"),
    ("resolved_pending_confirmation", "closed", "officer"),
    ("resolved_pending_confirmation", "reopened", "citizen"),
    ("closed", "reopened", "citizen"),
    ("reopened", "in_progress", "officer"),
    ("reopened", "escalated", "system"),
    ("escalated", "in_progress", "officer"),
}


@pytest.mark.parametrize(("current", "target", "actor"), list(product(Status, Status, Actor)))
def test_only_listed_moves_are_allowed(current: Status, target: Status, actor: Actor) -> None:
    def move() -> None:
        validate_transition(current, target, actor, sensitive=False, reason="Checked on site")

    if (current.value, target.value, actor.value) in EXPECTED:
        move()
    else:
        with pytest.raises(TransitionNotAllowed):
            move()


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (Status.RESOLVED_PENDING_CONFIRMATION, Status.CLOSED),
        (Status.FLAGGED_FOR_REVIEW, Status.REJECTED),
    ],
)
@pytest.mark.parametrize("reason", [None, "", "   "])
def test_reason_required(current: Status, target: Status, reason: str | None) -> None:
    with pytest.raises(ReasonRequired):
        validate_transition(current, target, Actor.OFFICER, sensitive=False, reason=reason)


@pytest.mark.parametrize("actor", [Actor.AGENT, Actor.SYSTEM])
@pytest.mark.parametrize("current", list(Status))
def test_sensitive_never_closed_by_agent_or_system(current: Status, actor: Actor) -> None:
    with pytest.raises(SensitiveCloseForbidden):
        validate_transition(current, Status.CLOSED, actor, sensitive=True, reason="Done")


def test_citizen_can_close_sensitive_complaint() -> None:
    validate_transition(
        Status.RESOLVED_PENDING_CONFIRMATION,
        Status.CLOSED,
        Actor.CITIZEN,
        sensitive=True,
    )


def test_role_mapping() -> None:
    assert actor_for_role("citizen") is Actor.CITIZEN
    assert actor_for_role("officer") is Actor.OFFICER
    assert actor_for_role("admin") is Actor.OFFICER
    with pytest.raises(TransitionNotAllowed):
        actor_for_role("service")
