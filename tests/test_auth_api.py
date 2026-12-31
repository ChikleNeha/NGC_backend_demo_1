import re
import smtplib
from collections.abc import AsyncIterator
from email.message import EmailMessage
from typing import Any, ClassVar

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.crypto import FieldCipher, keyed_hash, new_ulid
from app.auth.otp import TEST_CODE, email_context
from app.config import Settings
from app.db.models import StaffUser
from app.main import create_app

Db = async_sessionmaker[AsyncSession]
PHONE = "+919876543210"
EMAIL = "admin@civic.test"
BEARER = {"X-Session-Transport": "bearer"}


class FakeSMTP:
    sent: ClassVar[list[EmailMessage]] = []

    def __init__(self, host: str, port: int, **kwargs: Any) -> None:
        self.host, self.port = host, port

    def __enter__(self) -> "FakeSMTP":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def starttls(self, **kwargs: Any) -> None:
        return None

    def login(self, username: str, password: str) -> None:
        return None

    def send_message(self, message: EmailMessage) -> None:
        self.sent.append(message)


def last_email_code() -> str:
    found = re.search(r"Your code is (\d{6})", FakeSMTP.sent[-1].get_content())
    assert found is not None
    return found.group(1)


@pytest.fixture
async def client(
    db: Db,
    auth_redis: Redis,
    auth_redis_url: str,
    migrated_url: str,
    auth_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncClient]:
    FakeSMTP.sent.clear()
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    settings = auth_settings.model_copy(
        update={
            "database_url": SecretStr(migrated_url),
            "redis_broker_url": SecretStr(auth_redis_url),
            "redis_cache_url": SecretStr(auth_redis_url),
            "cors_origins": ["https://app.civic.test"],
            "cookie_domain": "civic.test",
            "otp_test_mode": True,
            "sms_adapter": "noop",
            "smtp_url": SecretStr("smtp://127.0.0.1:1"),
            "smtp_from_email": "verified@brevo.test",
        }
    )
    app = create_app(settings)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app), base_url="https://api.civic.test") as http,
    ):
        yield http


async def sign_in(client: AsyncClient, headers: dict[str, str] | None = None) -> dict[str, str]:
    requested = await client.post(
        "/v1/auth/citizen/otp/request", json={"phone": PHONE, "purpose": "signin"}
    )
    verified = await client.post(
        "/v1/auth/citizen/otp/verify",
        json={"challenge_id": requested.json()["challenge_id"], "phone": PHONE, "code": TEST_CODE},
        headers=headers,
    )
    assert verified.status_code == 200
    body: dict[str, str] = verified.json()
    return body


async def add_staff(db: Db, settings: Settings, email: str = EMAIL) -> None:
    staff_id = new_ulid()
    encrypted = FieldCipher.from_settings(settings).encrypt(email, email_context(staff_id))
    async with db.begin() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=keyed_hash(settings.phone_pepper, "email", email),
                email_enc=encrypted.blob,
                email_key_id=encrypted.key_id,
                role="admin",
            )
        )


async def staff_sign_in(
    client: AsyncClient, headers: dict[str, str] | None = None, email: str = EMAIL
) -> dict[str, str]:
    requested = await client.post("/v1/auth/staff/otp/request", json={"email": email})
    verified = await client.post(
        "/v1/auth/staff/otp/verify",
        json={
            "challenge_id": requested.json()["challenge_id"],
            "email": email,
            "code": last_email_code(),
        },
        headers=headers,
    )
    assert verified.status_code == 200
    body: dict[str, str] = verified.json()
    return body


def proof(challenge_id: str) -> dict[str, str]:
    return {"challenge_id": challenge_id, "code": last_email_code()}


async def test_cookie_sign_in_and_logout(client: AsyncClient) -> None:
    session = await sign_in(client)
    assert session["token"] is None

    me = await client.get("/v1/auth/me")
    assert me.json()["role"] == "citizen"
    assert me.headers["Cache-Control"] == "no-store"

    assert (await client.post("/v1/auth/logout")).status_code == 403  # no CSRF header
    csrf = {"X-CSRF-Token": session["csrf_token"]}
    assert (await client.post("/v1/auth/logout", headers=csrf)).status_code == 204
    assert (await client.get("/v1/auth/me")).status_code == 401


async def test_bearer_sessions_can_be_listed_and_revoked(
    client: AsyncClient, auth_redis: Redis
) -> None:
    first = await sign_in(client, BEARER)
    await auth_redis.flushdb()  # skip the resend cooldown
    second = await sign_in(client, BEARER)
    old = {"Authorization": f"Bearer {first['token']}"}
    new = {"Authorization": f"Bearer {second['token']}"}

    listed = await client.get("/v1/auth/sessions", headers=new)
    assert sorted(item["current"] for item in listed.json()) == [False, True]
    assert (await client.delete("/v1/auth/sessions", headers=new)).status_code == 204
    assert (await client.get("/v1/auth/me", headers=old)).status_code == 401
    assert (await client.get("/v1/auth/me", headers=new)).status_code == 200


async def test_unknown_staff_looks_like_known_staff(client: AsyncClient) -> None:
    response = await client.post("/v1/auth/staff/otp/request", json={"email": "x@civic.test"})
    assert response.status_code == 200
    assert set(response.json()) == {"challenge_id", "expires_in"}
    assert "RateLimit-Limit" in response.headers


async def test_unknown_fields_are_rejected(client: AsyncClient) -> None:
    response = await client.post(
        "/v1/auth/staff/otp/request", json={"email": EMAIL, "role": "admin"}
    )
    assert response.status_code == 422


async def test_bearer_sign_in_sets_no_cookie(client: AsyncClient) -> None:
    session = await sign_in(client, BEARER)
    assert session["token"]
    assert not client.cookies


@pytest.mark.parametrize("browser_sign", ["origin", "cookie"])
async def test_browser_never_gets_a_token_in_the_body(
    client: AsyncClient, browser_sign: str
) -> None:
    headers = dict(BEARER)
    if browser_sign == "origin":
        headers["Origin"] = "https://app.civic.test"
    else:
        client.cookies.set("cc_session", "stale")
    assert (await sign_in(client, headers))["token"] is None


async def test_cookie_step_up(
    client: AsyncClient, db: Db, auth_settings: Settings, auth_redis: Redis
) -> None:
    await add_staff(db, auth_settings)
    session = await staff_sign_in(client)
    csrf = {"X-CSRF-Token": session["csrf_token"]}
    old = client.cookies["cc_session"]

    as_bearer = {"Authorization": f"Bearer {old}"}
    assert (await client.get("/v1/auth/me", headers=as_bearer)).status_code == 401

    await auth_redis.flushdb()  # skip the resend cooldown
    assert (await client.post("/v1/auth/step_up", json={})).status_code == 403  # no CSRF
    challenge = await client.post("/v1/auth/step_up", json={}, headers=csrf)
    assert challenge.status_code == 200
    again = await client.post("/v1/auth/step_up", json={}, headers=csrf)
    assert again.status_code == 429

    confirmed = await client.post(
        "/v1/auth/step_up",
        json=proof(challenge.json()["challenge_id"]),
        headers=csrf | BEARER,
    )
    assert confirmed.json()["token"] is None
    new = client.cookies["cc_session"]
    assert new != old

    for token, status in ((old, 401), (new, 200)):
        client.cookies.clear()
        client.cookies.set("cc_session", token)
        assert (await client.get("/v1/auth/me")).status_code == status


async def test_bearer_step_up(
    client: AsyncClient, db: Db, auth_settings: Settings, auth_redis: Redis
) -> None:
    await add_staff(db, auth_settings)
    session = await staff_sign_in(client, BEARER)
    old = {"Authorization": f"Bearer {session['token']}"} | BEARER
    await auth_redis.flushdb()
    challenge = await client.post("/v1/auth/step_up", json={}, headers=old)
    body = proof(challenge.json()["challenge_id"])

    from_browser = old | {"Origin": "https://app.civic.test"}
    refused = await client.post("/v1/auth/step_up", json=body, headers=from_browser)
    assert refused.status_code == 403

    confirmed = await client.post("/v1/auth/step_up", json=body, headers=old)
    new = {"Authorization": f"Bearer {confirmed.json()['token']}"}
    assert not client.cookies
    assert (await client.get("/v1/auth/me", headers=old)).status_code == 401
    assert (await client.get("/v1/auth/me", headers=new)).status_code == 200


async def test_step_up_code_is_bound_to_one_staff_member_and_purpose(
    client: AsyncClient, db: Db, auth_settings: Settings, auth_redis: Redis
) -> None:
    await add_staff(db, auth_settings)
    await add_staff(db, auth_settings, "b@civic.test")
    first = await staff_sign_in(client, BEARER)
    second = await staff_sign_in(client, BEARER, "b@civic.test")
    a = {"Authorization": f"Bearer {first['token']}"} | BEARER
    b = {"Authorization": f"Bearer {second['token']}"} | BEARER
    await auth_redis.flushdb()

    step_up = await client.post("/v1/auth/step_up", json={}, headers=a)
    body = proof(step_up.json()["challenge_id"])
    assert (await client.post("/v1/auth/step_up", json=body, headers=b)).status_code == 401

    await auth_redis.flushdb()
    signin = await client.post("/v1/auth/staff/otp/request", json={"email": EMAIL})
    body = proof(signin.json()["challenge_id"])
    assert (await client.post("/v1/auth/step_up", json=body, headers=a)).status_code == 401


async def test_step_up_needs_signed_in_staff(client: AsyncClient) -> None:
    assert (await client.post("/v1/auth/step_up", json={})).status_code == 401
    session = await sign_in(client, BEARER)
    citizen = {"Authorization": f"Bearer {session['token']}"}
    assert (await client.post("/v1/auth/step_up", json={}, headers=citizen)).status_code == 403
