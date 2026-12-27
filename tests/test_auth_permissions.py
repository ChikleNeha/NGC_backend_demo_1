from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.api.deps import AuthServices, require
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.auth.crypto import csrf_token
from app.auth.otp import OtpService
from app.auth.permissions import Permission as P
from app.auth.permissions import check, department_scope, permissions_for
from app.auth.rate_limit import Decision, RateLimiter, Rule
from app.auth.sessions import Principal, SessionService
from app.config import Settings

SECRET = SecretStr("s" * 40)


def principal(role: str, step_up_minutes: int | None = None) -> Principal:
    stepped = None
    if step_up_minutes is not None:
        stepped = datetime.now(UTC) - timedelta(minutes=step_up_minutes)
    subject_type = "citizen" if role == "citizen" else "staff"
    return Principal("s1", subject_type, "u1", role, ("d1",), False, None, stepped)


def test_matrix_per_role() -> None:
    assert set(permissions_for("citizen")) == {
        P.FILE_COMPLAINT,
        P.READ_OWN_COMPLAINTS,
        P.CONFIRM_RESOLUTION,
        P.READ_REFERENCE,
    }
    officer = {
        P.READ_DEPARTMENT_COMPLAINTS,
        P.REQUEST_REVEAL,
        P.TRANSITION_STATUS,
        P.CLUSTER_ACTIONS,
        P.REVIEW_DECISIONS,
        P.REPLY_TO_CITIZEN,
        P.STAFF_ASSISTANT,
        P.READ_REFERENCE,
        P.READ_OWN_AUDIT,
    }
    assert set(permissions_for("officer")) == officer
    assert set(permissions_for("admin")) == officer | {
        P.READ_ALL_COMPLAINTS,
        P.CHANGE_AUTONOMY,
        P.WRITE_REFERENCE,
        P.MANAGE_STAFF,
        P.READ_AUDIT,
    }


@pytest.mark.parametrize("minutes", [None, 11])
def test_sensitive_actions_need_a_recent_step_up(minutes: int | None) -> None:
    with pytest.raises(AppError):
        check(principal("admin", minutes), P.MANAGE_STAFF)
    check(principal("admin", 1), P.MANAGE_STAFF)


def test_department_scope() -> None:
    assert department_scope(principal("admin")) is None
    assert department_scope(principal("officer")) == ("d1",)
    with pytest.raises(AppError):
        department_scope(principal("citizen"))


class FakeSessions:
    async def resolve(self, token: str, device_id: str | None) -> Principal:
        role, _, suffix = token.partition("-")
        if role not in ("citizen", "officer"):
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return replace(principal(role), transport="cookie" if suffix == "cookie" else "bearer")


class FakeLimiter:
    async def hit(self, checks: list[tuple[Rule, str]]) -> Decision:
        return Decision(True, checks[0][0], 299, 60)


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    register_error_handlers(app)
    app.state.auth = AuthServices(
        sessions=cast(SessionService, FakeSessions()),
        otp=cast(OtpService, None),
        limiter=cast(RateLimiter, FakeLimiter()),
        settings=Settings.model_construct(session_secret=SECRET),
    )
    guard = [Depends(require(P.REPLY_TO_CITIZEN))]

    @app.get("/probe", dependencies=guard)
    @app.post("/probe", dependencies=guard)
    async def probe() -> None:
        return None

    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as http:
        yield http


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_authentication_and_role(client: AsyncClient) -> None:
    assert (await client.get("/probe")).status_code == 401
    assert (await client.get("/probe", headers=bearer("nope"))).status_code == 401
    assert (await client.get("/probe", headers=bearer("citizen"))).status_code == 403
    allowed = await client.get("/probe", headers=bearer("officer"))
    assert allowed.status_code == 200
    assert allowed.headers["RateLimit-Remaining"] == "299"
    assert (await client.post("/probe", headers=bearer("officer"))).status_code == 200


async def test_cookie_requests_need_csrf(client: AsyncClient) -> None:
    good = csrf_token(SECRET, "officer-cookie")
    client.cookies.set("cc_session", "officer-cookie")
    assert (await client.get("/probe")).status_code == 200
    assert (await client.post("/probe")).status_code == 403

    client.cookies.set("cc_csrf", good)
    assert (await client.post("/probe", headers={"X-CSRF-Token": "bad"})).status_code == 403
    assert (await client.post("/probe", headers={"X-CSRF-Token": good})).status_code == 200
