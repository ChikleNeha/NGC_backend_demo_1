"""Permission matrix (spec 5.6), step up (5.4) and department scope (5.7)."""

from datetime import UTC, datetime, timedelta
from enum import StrEnum

from app.api.errors import AppError, ErrorCode
from app.auth.sessions import Principal

STEP_UP_WINDOW = timedelta(minutes=10)


class Permission(StrEnum):
    FILE_COMPLAINT = "file_complaint"
    READ_OWN_COMPLAINTS = "read_own_complaints"
    CONFIRM_RESOLUTION = "confirm_resolution"
    READ_DEPARTMENT_COMPLAINTS = "read_department_complaints"
    READ_ALL_COMPLAINTS = "read_all_complaints"
    REQUEST_REVEAL = "request_reveal"
    TRANSITION_STATUS = "transition_status"
    CLUSTER_ACTIONS = "cluster_actions"
    REVIEW_DECISIONS = "review_decisions"
    REPLY_TO_CITIZEN = "reply_to_citizen"
    STAFF_ASSISTANT = "staff_assistant"
    CHANGE_AUTONOMY = "change_autonomy"
    READ_REFERENCE = "read_reference"
    WRITE_REFERENCE = "write_reference"
    MANAGE_STAFF = "manage_staff"
    READ_OWN_AUDIT = "read_own_audit"
    READ_AUDIT = "read_audit"
    RUN_AGENTS = "run_agents"


P = Permission
_STAFF = frozenset({"officer", "admin"})
_ADMIN = frozenset({"admin"})
_CITIZEN = frozenset({"citizen"})

MATRIX: dict[Permission, frozenset[str]] = {
    P.FILE_COMPLAINT: _CITIZEN,
    P.READ_OWN_COMPLAINTS: _CITIZEN,
    P.CONFIRM_RESOLUTION: _CITIZEN,
    P.READ_DEPARTMENT_COMPLAINTS: _STAFF | {"service"},
    P.READ_ALL_COMPLAINTS: _ADMIN | {"service"},
    P.REQUEST_REVEAL: _STAFF,
    P.TRANSITION_STATUS: _STAFF | {"service"},  # the guard table limits each actor
    P.CLUSTER_ACTIONS: _STAFF,
    P.REVIEW_DECISIONS: _STAFF,
    P.REPLY_TO_CITIZEN: _STAFF,
    P.STAFF_ASSISTANT: _STAFF,
    P.CHANGE_AUTONOMY: _ADMIN,
    P.READ_REFERENCE: _STAFF | _CITIZEN,
    P.WRITE_REFERENCE: _ADMIN,
    P.MANAGE_STAFF: _ADMIN,
    P.READ_OWN_AUDIT: _STAFF,
    P.READ_AUDIT: _ADMIN,
    P.RUN_AGENTS: frozenset({"service"}),
}
NEEDS_STEP_UP = frozenset({P.CHANGE_AUTONOMY, P.WRITE_REFERENCE, P.MANAGE_STAFF})


def permissions_for(role: str) -> list[Permission]:
    return [permission for permission, roles in MATRIX.items() if role in roles]


def check(principal: Principal, permission: Permission) -> None:
    if principal.role not in MATRIX[permission]:
        raise AppError(ErrorCode.FORBIDDEN)
    if permission in NEEDS_STEP_UP and (
        principal.step_up_at is None or datetime.now(UTC) - principal.step_up_at > STEP_UP_WINDOW
    ):
        raise AppError(ErrorCode.FORBIDDEN, "Confirm with a fresh code first.")


def department_scope(principal: Principal) -> tuple[str, ...] | None:
    """Departments to filter by inside the SQL query. None means no filter (admin)."""
    if principal.role == "admin":
        return None
    if principal.role == "officer":
        return principal.department_ids  # empty means the officer sees nothing
    raise AppError(ErrorCode.FORBIDDEN)
