"""Conversation state machine (spec 8.4).

States: open, awaiting_clarification, awaiting_confirmation, handed_off, closed.
A conversation idle for 24 hours closes. A confirmation expires after 10 minutes.
A handed off conversation accepts messages but the assistant stays silent except for
acknowledgements.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

IDLE_TTL = timedelta(hours=24)
CONFIRMATION_TTL = timedelta(minutes=10)
CONVERSATION_RETENTION = timedelta(days=90)


class ConversationState(StrEnum):
    OPEN = "open"
    AWAITING_CLARIFICATION = "awaiting_clarification"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    HANDED_OFF = "handed_off"
    CLOSED = "closed"


ACTIVE_STATES = frozenset(
    {
        ConversationState.OPEN,
        ConversationState.AWAITING_CLARIFICATION,
        ConversationState.AWAITING_CONFIRMATION,
        ConversationState.HANDED_OFF,
    }
)

# Allowed target states from each state. Closed is terminal.
TRANSITIONS: dict[ConversationState, frozenset[ConversationState]] = {
    ConversationState.OPEN: frozenset(
        {
            ConversationState.AWAITING_CLARIFICATION,
            ConversationState.AWAITING_CONFIRMATION,
            ConversationState.HANDED_OFF,
            ConversationState.CLOSED,
        }
    ),
    ConversationState.AWAITING_CLARIFICATION: frozenset(
        {
            ConversationState.OPEN,
            ConversationState.AWAITING_CONFIRMATION,
            ConversationState.HANDED_OFF,
            ConversationState.CLOSED,
        }
    ),
    ConversationState.AWAITING_CONFIRMATION: frozenset(
        {
            ConversationState.OPEN,
            ConversationState.AWAITING_CLARIFICATION,
            ConversationState.HANDED_OFF,
            ConversationState.CLOSED,
        }
    ),
    ConversationState.HANDED_OFF: frozenset({ConversationState.CLOSED}),
    ConversationState.CLOSED: frozenset(),
}


class InvalidTransition(ValueError):
    """Raised when a state move is not in the state machine."""


def can_transition(current: str, target: str) -> bool:
    try:
        source = ConversationState(current)
        destination = ConversationState(target)
    except ValueError:
        return False
    return destination in TRANSITIONS[source]


def is_idle(updated_at: datetime, now: datetime) -> bool:
    return now - updated_at >= IDLE_TTL


def should_close_for_idle(updated_at: datetime, now: datetime) -> bool:
    """A conversation idle for 24 hours closes (spec 8.4)."""
    return is_idle(updated_at, now)


def confirmation_expired(created_at: datetime, now: datetime) -> bool:
    """A pending confirmation expires after 10 minutes (spec 8.4, 8.5)."""
    return now - created_at >= CONFIRMATION_TTL


def assistant_is_silent(state: str) -> bool:
    """A handed off conversation accepts messages; the assistant only acknowledges."""
    return state == ConversationState.HANDED_OFF.value


def transition(
    conversation: Any,
    target: str,
    now: datetime,
) -> str:
    """Move a conversation row to `target`, raising InvalidTransition when not allowed."""
    current = str(conversation.state)
    if not can_transition(current, target):
        raise InvalidTransition(f"{current} -> {target} is not allowed")
    conversation.state = target
    conversation.updated_at = now
    if target == ConversationState.CLOSED.value:
        conversation.closed_at = now
    return target


def close_if_idle(conversation: Any, now: datetime) -> bool:
    """Close the conversation when it has been idle for 24 hours. Returns True if closed."""
    if conversation.state == ConversationState.CLOSED.value:
        return False
    if not should_close_for_idle(conversation.updated_at, now):
        return False
    transition(conversation, ConversationState.CLOSED.value, now)
    return True
