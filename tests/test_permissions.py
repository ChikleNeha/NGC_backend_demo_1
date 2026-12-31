"""Permission checks for sealed reveal and staff reply (spec 5.6)."""

import pytest

from app.api.errors import AppError, ErrorCode
from app.auth.permissions import Permission, check
from app.auth.sessions import Principal


def _principal(role: str) -> Principal:
    return Principal(
        session_id="s1",
        subject_type="citizen" if role == "citizen" else "staff",
        subject_id="u1",
        role=role,
        department_ids=("d1",),
        remember=False,
        device_hash=None,
        step_up_at=None,
    )


@pytest.mark.parametrize("role", ["officer", "admin"])
@pytest.mark.parametrize("permission", [Permission.REQUEST_REVEAL, Permission.REPLY_TO_CITIZEN])
def test_staff_roles_can_request_reveal_and_reply(role: str, permission: Permission) -> None:
    check(_principal(role), permission)


@pytest.mark.parametrize("role", ["citizen", "service"])
@pytest.mark.parametrize("permission", [Permission.REQUEST_REVEAL, Permission.REPLY_TO_CITIZEN])
def test_other_roles_cannot_request_reveal_or_reply(role: str, permission: Permission) -> None:
    with pytest.raises(AppError) as exc:
        check(_principal(role), permission)
    assert exc.value.code is ErrorCode.FORBIDDEN
