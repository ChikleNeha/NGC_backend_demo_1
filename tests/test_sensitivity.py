import pytest

from app.domain.sensitivity import Flags, clear_earlier_flags, screen

PLAIN = Flags()
SENSITIVE = Flags(sensitive=True)
HIDDEN = Flags(identity_hiding=True)


@pytest.mark.parametrize("first", [SENSITIVE, HIDDEN])
@pytest.mark.parametrize("latest", [PLAIN, None])
def test_flags_survive_a_later_category_change(first: Flags, latest: Flags | None) -> None:
    seen = PLAIN
    for choice in (first, latest):
        seen = seen | (choice or Flags())
        seen = Flags.from_json(seen.to_json())  # as stored between requests

    result = screen(seen, latest)

    assert result.flags == first
    assert result.flags.sealed
    assert result.review_rule == "earlier_sensitive_choice"


def test_flags_accumulate() -> None:
    assert Flags(sensitive=True, identity_hiding=True) == SENSITIVE | HIDDEN


@pytest.mark.parametrize(
    ("category", "rule"),
    [
        (SENSITIVE, "sensitive_category"),
        (HIDDEN, "identity_hiding_category"),
        (None, "no_category"),
        (PLAIN, None),
    ],
)
def test_review_rule(category: Flags | None, rule: str | None) -> None:
    assert screen(PLAIN, category).review_rule == rule


def test_officer_clearance_drops_only_the_carried_flags() -> None:
    assert clear_earlier_flags(PLAIN, "Picked by mistake") == PLAIN
    assert clear_earlier_flags(SENSITIVE, "Picked by mistake") == SENSITIVE


@pytest.mark.parametrize("reason", ["", "    ", "ok"])
def test_officer_clearance_needs_a_reason(reason: str) -> None:
    with pytest.raises(ValueError, match="reason"):
        clear_earlier_flags(PLAIN, reason)
