import pytest

from app.observability import masking
from app.observability.masking import mask_event, mask_text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("call +91 98765 43210", "call ******3210"),
        ("call 9876543210", "call ******3210"),
        ("from asha.k@example.com", "from a***@example.com"),
        ("id 1234 5678 9012", "id [ID_REDACTED]"),
        ("pan ABCDE1234F", "pan [ID_REDACTED]"),
        ("account 123456789012345", "account [ID_REDACTED]"),
        ("your code is 482913", "your code is [REDACTED]"),
        ("/track?token=abc123&page=2", "/track?token=[REDACTED]&page=2"),
    ],
)
def test_text_patterns(raw: str, expected: str) -> None:
    assert mask_text(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "Authorization: Bearer abc.def-secret",
        "Cookie: a=1; session=secret",
        "postgresql://civic:secret@db:5432/civic",
        "failed [parameters: ('secret',)] (Background on this error at: x)",
        "DETAIL:  Key (phone_hash)=(secret) already exists.",
        "input_value='secret', input_type=str",
    ],
)
def test_secrets_and_echoed_input_are_removed(raw: str) -> None:
    assert "secret" not in mask_text(raw)


def test_fields_are_masked_by_key() -> None:
    event = {
        "event": "signin",
        "phone": "+919876543210",
        "email": "asha@example.com",
        "otp": 482913,
        "accessToken": "abc",
        "full_name": "Asha Kale",
        "address": "12 Station Road",
        "nested": [{"api_key": "abc"}],
        "tokens_in": 120,
        "trace_id": "0" * 32,
    }
    assert mask_event(None, "info", event) == {
        "event": "signin",
        "phone": "******3210",
        "email": "a***@example.com",
        "otp": "[REDACTED]",
        "accessToken": "[REDACTED]",
        "full_name": "[NAME]",
        "address": "[ADDRESS]",
        "nested": [{"api_key": "[REDACTED]"}],
        "tokens_in": 120,
        "trace_id": "0" * 32,
    }


def test_bodies_complaint_text_and_unknown_objects_are_dropped() -> None:
    event = {"body": "x", "text_masked": "x", "request": object(), "count": 1}
    assert mask_event(None, "info", event) == {"count": 1}


def test_field_is_dropped_when_masking_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(text: str) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(masking, "mask_text", broken)
    assert mask_event(None, "info", {"detail": "9876543210", "count": 1}) == {}
