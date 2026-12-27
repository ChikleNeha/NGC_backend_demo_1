"""Sign in, step up and session endpoints (spec 12.2)."""

from datetime import UTC, datetime
from typing import Annotated, Literal, Self

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.api.deps import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    Auth,
    AuthServices,
    CurrentPrincipal,
    client_ip,
    device_id,
    session_token,
)
from app.api.errors import AppError, ErrorCode
from app.auth.crypto import csrf_token
from app.auth.invitations import InvitationService
from app.auth.otp import CITIZEN_MINUTES, STAFF_MINUTES, OtpRequested
from app.auth.permissions import permissions_for
from app.auth.rate_limit import Rule
from app.auth.sessions import IssuedSession, Principal
from app.config import Settings

TRANSPORT_HEADER = "X-Session-Transport"
ACCEPT_IP = Rule("accept_invitation_ip", 10, 600)


def no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/v1/auth", tags=["auth"], dependencies=[Depends(no_store)])

Phone = Annotated[str, Field(pattern=r"^\+[1-9]\d{7,14}$")]
Email = Annotated[str, Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=254)]
Code = Annotated[str, Field(pattern=r"^\d{6}$")]
ChallengeId = Annotated[str, Field(min_length=26, max_length=26)]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CitizenRequest(Body):
    phone: Phone
    purpose: Literal["file", "track", "signin"]


class CitizenVerify(Body):
    challenge_id: ChallengeId
    phone: Phone
    code: Code
    remember: bool = False


class StaffRequest(Body):
    email: Email


class StaffVerify(Body):
    challenge_id: ChallengeId
    email: Email
    code: Code


class AcceptInvitation(Body):
    token: str = Field(min_length=20, max_length=100)


class StepUp(Body):
    challenge_id: ChallengeId | None = None
    code: Code | None = None

    @model_validator(mode="after")
    def both_or_neither(self) -> Self:
        if (self.challenge_id is None) != (self.code is None):
            raise ValueError("send challenge_id and code together")
        return self


class ChallengeOut(BaseModel):
    challenge_id: str
    expires_in: int


class SessionOut(BaseModel):
    expires_at: datetime
    csrf_token: str
    token: str | None = None


class MeOut(BaseModel):
    subject_type: str
    id: str
    role: str
    permissions: list[str]
    department_ids: list[str]


class SessionInfo(BaseModel):
    session_id: str
    created_at: datetime
    expires_at: datetime
    remember: bool
    current: bool


def _challenge(
    requested: OtpRequested, minutes: int, response: Response, tasks: BackgroundTasks
) -> ChallengeOut:
    response.headers.update(requested.headers)
    if requested.send is not None:
        tasks.add_task(requested.send)  # after the response, so timing tells nothing
    return ChallengeOut(challenge_id=requested.challenge_id, expires_in=minutes * 60)


def _cookie_domain(settings: Settings) -> str | None:
    # Browsers reject Domain=localhost.
    return None if settings.cookie_domain == "localhost" else settings.cookie_domain


def _session_out(issued: IssuedSession, response: Response, auth: AuthServices) -> SessionOut:
    csrf = csrf_token(auth.settings.session_secret, issued.token)
    if issued.transport == "bearer":
        return SessionOut(expires_at=issued.expires_at, csrf_token=csrf, token=issued.token)
    max_age = None
    if issued.remember:
        max_age = int((issued.expires_at - datetime.now(UTC)).total_seconds())
    for name, value, http_only in (
        (SESSION_COOKIE, issued.token, True),
        (CSRF_COOKIE, csrf, False),
    ):
        response.set_cookie(
            name,
            value,
            max_age=max_age,
            domain=_cookie_domain(auth.settings),
            secure=True,
            httponly=http_only,
            samesite="lax",
        )
    return SessionOut(expires_at=issued.expires_at, csrf_token=csrf)


def _wants_bearer(request: Request) -> bool:
    """A browser (Origin or session cookie present) never gets a token in a body."""
    return (
        request.headers.get(TRANSPORT_HEADER, "").lower() == "bearer"
        and "origin" not in request.headers
        and SESSION_COOKIE not in request.cookies
    )


def _transport(request: Request) -> str:
    return "bearer" if _wants_bearer(request) else "cookie"


@router.post("/citizen/otp/request")
async def citizen_request(
    body: CitizenRequest,
    request: Request,
    response: Response,
    tasks: BackgroundTasks,
    auth: Auth,
) -> ChallengeOut:
    requested = await auth.otp.request_citizen(
        body.phone, body.purpose, client_ip(request), device_id(request)
    )
    return _challenge(requested, CITIZEN_MINUTES, response, tasks)


@router.post("/citizen/otp/verify")
async def citizen_verify(
    body: CitizenVerify, request: Request, response: Response, auth: Auth
) -> SessionOut:
    if body.remember and not device_id(request):
        # Checked first, so the code is not used up by a request that cannot succeed.
        raise AppError(ErrorCode.VALIDATION_ERROR, "Staying signed in needs a device id.")
    citizen_id = await auth.otp.verify_citizen(
        body.challenge_id, body.phone, body.code, client_ip(request)
    )
    issued = await auth.sessions.create(
        "citizen",
        citizen_id,
        remember=body.remember,
        device_id=device_id(request),
        transport=_transport(request),
    )
    return _session_out(issued, response, auth)


@router.post("/staff/otp/request")
async def staff_request(
    body: StaffRequest,
    request: Request,
    response: Response,
    tasks: BackgroundTasks,
    auth: Auth,
) -> ChallengeOut:
    requested = await auth.otp.request_staff(body.email, client_ip(request), device_id(request))
    return _challenge(requested, STAFF_MINUTES, response, tasks)


@router.post("/staff/otp/verify")
async def staff_verify(
    body: StaffVerify, request: Request, response: Response, auth: Auth
) -> SessionOut:
    staff_id = await auth.otp.verify_staff(
        body.challenge_id, body.email, body.code, client_ip(request)
    )
    issued = await auth.sessions.create(
        "staff", staff_id, device_id=device_id(request), transport=_transport(request)
    )
    return _session_out(issued, response, auth)


@router.post("/staff/accept_invitation", status_code=204)
async def accept_invitation(body: AcceptInvitation, request: Request, auth: Auth) -> None:
    decision = await auth.limiter.hit([(ACCEPT_IP, auth.otp.client_hash("ip", client_ip(request)))])
    decision.raise_if_blocked()
    service: InvitationService = request.app.state.invitations
    await service.accept(body.token)


@router.post("/step_up")
async def step_up(
    body: StepUp,
    request: Request,
    response: Response,
    tasks: BackgroundTasks,
    principal: CurrentPrincipal,
    auth: Auth,
) -> ChallengeOut | SessionOut:
    if principal.subject_type != "staff":
        raise AppError(ErrorCode.FORBIDDEN)
    if body.challenge_id is None or body.code is None:
        requested = await auth.otp.request_step_up(
            principal.subject_id, client_ip(request), device_id(request)
        )
        return _challenge(requested, STAFF_MINUTES, response, tasks)
    if principal.transport == "bearer" and not _wants_bearer(request):
        # Checked before the code is used up.
        raise AppError(ErrorCode.FORBIDDEN, "Confirm from the client that signed in.")
    await auth.otp.verify_step_up(
        body.challenge_id, principal.subject_id, body.code, client_ip(request)
    )
    token, _ = session_token(request)
    issued = await auth.sessions.rotate_for_step_up(principal, token)
    return _session_out(issued, response, auth)


@router.post("/logout", status_code=204)
async def logout(response: Response, principal: CurrentPrincipal, auth: Auth) -> None:
    await auth.sessions.revoke(principal)
    for name in (SESSION_COOKIE, CSRF_COOKIE):
        response.delete_cookie(name, domain=_cookie_domain(auth.settings))


@router.get("/me")
async def me(principal: CurrentPrincipal) -> MeOut:
    return MeOut(
        subject_type=principal.subject_type,
        id=principal.subject_id,
        role=principal.role,
        permissions=[p.value for p in permissions_for(principal.role)],
        department_ids=list(principal.department_ids),
    )


def citizen_only(principal: CurrentPrincipal) -> Principal:
    if principal.role != "citizen":
        raise AppError(ErrorCode.FORBIDDEN)
    return principal


Citizen = Annotated[Principal, Depends(citizen_only)]


@router.get("/sessions")
async def list_sessions(principal: Citizen, auth: Auth) -> list[SessionInfo]:
    return [
        SessionInfo(
            session_id=row.session_id,
            created_at=row.created_at,
            expires_at=row.expires_at,
            remember=bool(row.remember),
            current=row.session_id == principal.session_id,
        )
        for row in await auth.sessions.list_active(principal)
    ]


@router.delete("/sessions", status_code=204)
async def revoke_other_sessions(principal: Citizen, auth: Auth) -> None:
    await auth.sessions.revoke_others(principal)
