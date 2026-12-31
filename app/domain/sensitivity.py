"""Sensitivity only ratchets up while a complaint is being drafted. Pure code.

Intake stores Flags on the server under SEEN_KEY in draft_json. Client input never
writes that key. Category flags always come from the Category Master.
"""

from collections.abc import Mapping
from dataclasses import dataclass

SEEN_KEY = "_seen_flags"
CARRIED_KEY = "carried_flags"
MIN_REASON_LENGTH = 5


@dataclass(frozen=True, slots=True)
class Flags:
    sensitive: bool = False
    identity_hiding: bool = False

    def __or__(self, other: "Flags") -> "Flags":
        return Flags(
            self.sensitive or other.sensitive,
            self.identity_hiding or other.identity_hiding,
        )

    @property
    def sealed(self) -> bool:
        return self.sensitive or self.identity_hiding

    def to_json(self) -> dict[str, bool]:
        return {"sensitive": self.sensitive, "identity_hiding": self.identity_hiding}

    @classmethod
    def from_json(cls, stored: Mapping[str, bool] | None) -> "Flags":
        stored = stored or {}
        return cls(bool(stored.get("sensitive")), bool(stored.get("identity_hiding")))


@dataclass(frozen=True, slots=True)
class Screening:
    flags: Flags
    review_rule: str | None  # None means no review is needed


def screen(seen: Flags, category: Flags | None) -> Screening:
    """Decide the flags and review rule at submit.

    `seen` is what the draft accumulated. `category` holds the latest chosen
    category's master flags, or None if no category is chosen.
    """
    flags = seen | (category or Flags())
    rule: str | None = None
    if category and category.sensitive:
        rule = "sensitive_category"
    elif category and category.identity_hiding:
        rule = "identity_hiding_category"
    elif flags.sealed:
        rule = "earlier_sensitive_choice"
    elif category is None:
        rule = "no_category"
    return Screening(flags, rule)


def clear_earlier_flags(category: Flags | None, reason: str) -> Flags:
    """An officer's clearance. It can't go below what the final category requires."""
    if len(reason.strip()) < MIN_REASON_LENGTH:
        raise ValueError("A reason of at least 5 characters is required")
    return category or Flags()
