"""Request dependencies: who is calling, CSRF, read limits and permissions."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request, Response

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import constant_time_equals, csrf_token
from app.auth.otp import OtpService
from app.auth.permissions import Permission, check
from app.auth.rate_limit import RateLimiter, Rule
from app.auth.sessions import Principal, SessionService
from app.config import Settings

SESSION_COOKIE = "cc_session"
CSRF_COOKIE = "cc_csrf"
CSRF_HEADER = "X-CSRF-Token"
DEVICE_HEADER = "X-Device-Id"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
READS = Rule("reads", 300, 60)


@dataclass(frozen=True)
class AuthServices:
    sessions: SessionService
    otp: OtpService
    limiter: RateLimiter
    settings: Settings


def get_auth(request: Request) -> AuthServices:
    services: AuthServices = request.app.state.auth
    return services


Auth = Annotated[AuthServices, Depends(get_auth)]


def client_ip(request: Request) -> str:
    # Behind a proxy, set uvicorn's forwarded-allow-ips or every caller shares one IP.
    return request.client.host if request.client else "unknown"


def device_id(request: Request) -> str | None:
    return request.headers.get(DEVICE_HEADER) or None


def session_token(request: Request) -> tuple[str, bool]:
    """Return (token, came_from_cookie)."""
    scheme, _, value = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "bearer" and value:
        return value, False
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie:
        return cookie, True
    raise AppError(ErrorCode.UNAUTHENTICATED)


async def current_principal(request: Request, response: Response, auth: Auth) -> Principal:
    token, from_cookie = session_token(request)
    if from_cookie and request.method not in SAFE_METHODS:
        sent = request.headers.get(CSRF_HEADER, "")
        expected = csrf_token(auth.settings.session_secret, token)
        if not (
            constant_time_equals(sent, expected)
            and constant_time_equals(request.cookies.get(CSRF_COOKIE, ""), expected)
        ):
            raise AppError(ErrorCode.FORBIDDEN, "The CSRF token is missing or wrong.")

    principal = await auth.sessions.resolve(token, device_id(request))
    if principal.transport != ("cookie" if from_cookie else "bearer"):
        raise AppError(ErrorCode.UNAUTHENTICATED)
    if request.method == "GET":
        decision = await auth.limiter.hit([(READS, principal.session_id)])
        decision.raise_if_blocked()
        response.headers.update(decision.headers())
    return principal


CurrentPrincipal = Annotated[Principal, Depends(current_principal)]


async def optional_principal(request: Request, response: Response, auth: Auth) -> Principal | None:
    """Resolve credentials when present; no credentials means a public caller."""
    if not request.headers.get("Authorization") and not request.cookies.get(SESSION_COOKIE):
        return None
    return await current_principal(request, response, auth)


OptionalPrincipal = Annotated[Principal | None, Depends(optional_principal)]


def require(permission: Permission) -> Callable[[Principal], Awaitable[Principal]]:
    async def dependency(principal: CurrentPrincipal) -> Principal:
        check(principal, permission)
        return principal

    return dependency
