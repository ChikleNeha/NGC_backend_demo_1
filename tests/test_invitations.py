from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import func, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import admin_invitations, auth
from app.api.deps import AuthServices
from app.api.errors import register_error_handlers
from app.auth.admin_guard import add_staff
from app.auth.crypto import FieldCipher, email_hash
from app.auth.delivery import NoopSmsSender
from app.auth.invitations import InvitationService
from app.auth.otp import OtpService
from app.auth.rate_limit import RateLimiter
from app.auth.sessions import SessionService
from app.config import Settings
from app.db.models import AuthSession

Db = async_sessionmaker[AsyncSession]
URL = "/v1/admin/staff/invitations"
ACCEPT = "/v1/auth/staff/accept_invitation"
INVITE = {"email": "a@civic.test", "role": "officer", "department_id": "D1"}


class FakeSender:
    token = ""

    async def send_code(self, to: str, code: str, minutes: int) -> None:
        return None

    async def send_invite(self, to: str, token: str, hours: int) -> None:
        self.token = token


@pytest.fixture
def sender() -> FakeSender:
    return FakeSender()


@pytest.fixture
def app(db: Db, auth_redis: Redis, auth_settings: Settings, sender: FakeSender) -> FastAPI:
    cipher = FieldCipher.from_settings(auth_settings)
    limiter = RateLimiter(auth_redis)
    application = FastAPI()
    register_error_handlers(application)
    application.include_router(auth.router)
    application.include_router(admin_invitations.router)
    application.state.auth = AuthServices(
        sessions=SessionService(db, auth_redis, auth_settings),
        otp=OtpService(db, limiter, cipher, sender, NoopSmsSender(), auth_settings),
        limiter=limiter,
        settings=auth_settings,
    )
    application.state.invitations = InvitationService(db, cipher, sender, auth_settings)
    return application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


async def sign_in(
    app: FastAPI, db: Db, settings: Settings, role: str, step_up: bool
) -> dict[str, str]:
    email = f"{role}-{step_up}@civic.test"
    async with db.begin() as session:
        await session.execute(
            text(
                "INSERT INTO departments (department_id, name) VALUES ('D1', 'Water')"
                " ON CONFLICT DO NOTHING"
            )
        )
        staff_id = await add_staff(
            session,
            FieldCipher.from_settings(settings),
            email=email,
            email_hash=email_hash(settings.phone_pepper, email),
            role=role,
            department_id=None,
        )
    issued = await app.state.auth.sessions.create("staff", staff_id, transport="bearer")
    if step_up:
        async with db.begin() as session:
            await session.execute(
                update(AuthSession)
                .where(AuthSession.session_id == issued.session_id)
                .values(step_up_at=func.now())
            )
    return {"Authorization": f"Bearer {issued.token}"}


async def test_invite_accept_and_list(
    app: FastAPI, client: AsyncClient, db: Db, auth_settings: Settings, sender: FakeSender
) -> None:
    headers = await sign_in(app, db, auth_settings, "admin", step_up=True)

    created = await client.post(URL, json=INVITE, headers=headers)
    assert created.status_code == 201
    assert sender.token not in created.text

    body = {"token": sender.token}
    assert (await client.post(ACCEPT, json=body)).status_code == 204
    assert (await client.post(ACCEPT, json=body)).status_code == 401

    listed = await client.get(URL, headers=headers)
    assert listed.json()["items"][0]["accepted_at"] is not None


@pytest.mark.parametrize(("role", "step_up"), [("admin", False), ("officer", True)])
async def test_invite_is_refused(
    app: FastAPI,
    client: AsyncClient,
    db: Db,
    auth_settings: Settings,
    role: str,
    step_up: bool,
) -> None:
    headers = await sign_in(app, db, auth_settings, role, step_up)
    assert (await client.post(URL, json=INVITE, headers=headers)).status_code == 403
    assert (await client.get(URL, headers=headers)).status_code == 403


async def test_invite_needs_sign_in(client: AsyncClient) -> None:
    assert (await client.post(URL, json=INVITE)).status_code == 401
