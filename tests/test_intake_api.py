"""Intake HTTP API against real Postgres and Redis (needs Docker)."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import intake
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import FieldCipher, new_ulid, token_hash
from app.auth.rate_limit import RateLimiter
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import Citizen, Complaint, IntakeSession
from app.domain.intake import DraftFields, start_session, update_draft
from app.main import create_app

Sessions = async_sessionmaker[AsyncSession]
FORMS = {"description": "No water for three days", "taluka": "Hingna", "locality": "Ward 4"}


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(self, token: str, subject_id: str, role: str = "citizen") -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type="citizen" if role == "citizen" else "staff",
            subject_id=subject_id,
            role=role,
            department_ids=(),
            remember=False,
            device_hash=None,
            step_up_at=None,
            transport="bearer",
        )

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token not in self.principals:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principals[token]


@pytest.fixture
def sessions() -> FakeSessions:
    return FakeSessions()


@pytest_asyncio.fixture
async def client(
    db: Sessions,
    auth_settings: Settings,
    auth_redis: object,
    sessions: FakeSessions,
) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(intake.router)
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=RateLimiter(auth_redis),  # type: ignore[arg-type]
        settings=auth_settings,
    )

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with db() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


async def add_citizen(db: Sessions) -> str:
    citizen_id = new_ulid()
    async with db() as session:
        session.add(
            Citizen(
                citizen_id=citizen_id,
                phone_hash=citizen_id,
                phone_enc=b"x",
                phone_key_id="v1",
                phone_last4="0000",
            )
        )
        await session.commit()
    return citizen_id


async def make_draft(
    db: Sessions, auth_settings: Settings, citizen_id: str, **fields: object
) -> str:
    cipher = FieldCipher.from_settings(auth_settings)
    async with db() as session:
        session_row, _ = await start_session(
            session, language="en", filed_for_other=False, citizen_id=citizen_id
        )
        await update_draft(
            session, session_row, DraftFields.model_validate(fields or FORMS), cipher
        )
        await session.commit()
        return session_row.session_id


async def anon_start(client: AsyncClient, key: str | None = None) -> dict[str, object]:
    response = await client.post(
        "/v1/intake/sessions",
        json={"language": "mr", "filed_for_other": False},
        headers={"Idempotency-Key": key or str(uuid.uuid4())},
    )
    assert response.status_code == 201
    body: dict[str, object] = response.json()
    return body


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_anonymous_start_returns_token_and_replays(client: AsyncClient, db: Sessions) -> None:
    key = str(uuid.uuid4())
    first = await anon_start(client, key)
    assert set(first) == {
        "session_id",
        "intake_token",
        "draft",
        "required_fields",
        "answers",
        "missing_required",
        "invalid_fields",
        "next_question_key",
        "evidence_mode",
    }
    assert first["draft"] == {}
    assert first["required_fields"] == []
    assert first["answers"] == {}
    assert first["invalid_fields"] == []
    assert first["evidence_mode"] is None
    assert first["missing_required"] == ["description", "taluka", "locality"]
    assert first["next_question_key"] == "ask_description"
    assert isinstance(first["intake_token"], str)

    again = await anon_start(client, key)
    assert again == first

    async with db() as session:
        row = await session.get(IntakeSession, first["session_id"])
        assert row is not None
        assert row.anon_token_hash == token_hash(first["intake_token"])
        assert row.citizen_id is None
        expected = datetime.now(UTC) + timedelta(hours=24)
        assert abs((row.expires_at - expected).total_seconds()) < 5


async def test_signed_in_start_has_no_token_and_staff_cannot_start(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    sessions.add("citizen-token", citizen)
    response = await client.post(
        "/v1/intake/sessions",
        json={"language": "en", "filed_for_other": False},
        headers={**bearer("citizen-token"), "Idempotency-Key": "start-signed-in"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["intake_token"] is None
    async with db() as session:
        row = await session.get(IntakeSession, body["session_id"])
        assert row is not None and row.citizen_id == citizen and row.anon_token_hash is None

    sessions.add("staff-token", "S1", role="officer")
    refused = await client.post(
        "/v1/intake/sessions",
        json={"language": "en", "filed_for_other": False},
        headers={**bearer("staff-token"), "Idempotency-Key": "start-staff"},
    )
    assert refused.status_code == 403


async def test_anonymous_patch_then_bind_on_first_sign_in(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    started = await anon_start(client)
    session_id, token = started["session_id"], started["intake_token"]
    assert isinstance(session_id, str) and isinstance(token, str)

    response = await client.patch(
        f"/v1/intake/sessions/{session_id}",
        json=FORMS,
        headers={"X-Intake-Token": token},
    )
    assert response.status_code == 200
    assert response.json() == {
        "draft": FORMS,
        "required_fields": [],
        "answers": {},
        "missing_required": [],
        "invalid_fields": [],
        "next_question_key": None,
        "evidence_mode": None,
    }

    extra = await client.patch(
        f"/v1/intake/sessions/{session_id}",
        json={"description": "x", "not_a_field": True},
        headers={"X-Intake-Token": token},
    )
    assert extra.status_code == 422

    citizen = await add_citizen(db)
    sessions.add("citizen-token", citizen)
    bound = await client.patch(
        f"/v1/intake/sessions/{session_id}",
        json={"affected_count": 3},
        headers={**bearer("citizen-token"), "X-Intake-Token": token},
    )
    assert bound.status_code == 200
    assert bound.json()["draft"]["affected_count"] == 3

    old_token = await client.patch(
        f"/v1/intake/sessions/{session_id}",
        json={"affected_count": 4},
        headers={"X-Intake-Token": token},
    )
    assert old_token.status_code == 404


async def test_submit_anonymous_draft_once_and_replay(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    started = await anon_start(client)
    session_id, token = started["session_id"], started["intake_token"]
    assert isinstance(session_id, str) and isinstance(token, str)
    patched = await client.patch(
        f"/v1/intake/sessions/{session_id}",
        json=FORMS,
        headers={"X-Intake-Token": token},
    )
    assert patched.status_code == 200

    citizen = await add_citizen(db)
    sessions.add("citizen-token", citizen)
    headers = {
        **bearer("citizen-token"),
        "X-Intake-Token": token,
        "Idempotency-Key": "submit-anon-draft",
    }
    body = {"discreet_messages": True, "filed_for_other": False, "email": None}

    first = await client.post(
        f"/v1/intake/sessions/{session_id}/submit", json=body, headers=headers
    )
    assert first.status_code == 200
    result = first.json()
    assert result["status"] == "flagged_for_review"  # no category yet: review first
    assert result["notification_queued"] is True
    assert result["public_id"].startswith("GRV-")
    assert result["promises"]

    again = await client.post(
        f"/v1/intake/sessions/{session_id}/submit", json=body, headers=headers
    )
    assert again.status_code == 200 and again.json() == result

    async with db() as session:
        count = await session.scalar(
            select(func.count()).select_from(Complaint).where(Complaint.citizen_id == citizen)
        )
        assert count == 1
        row = await session.get(IntakeSession, session_id)
        assert row is not None and row.status == "submitted" and row.citizen_id == citizen


async def test_submit_requires_citizen_and_consent_for_helper(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    sessions.add("citizen-token", citizen)
    started = await client.post(
        "/v1/intake/sessions",
        json={"language": "en", "filed_for_other": False},
        headers={**bearer("citizen-token"), "Idempotency-Key": "start-helper"},
    )
    session_id = started.json()["session_id"]
    patched = await client.patch(
        f"/v1/intake/sessions/{session_id}", json=FORMS, headers=bearer("citizen-token")
    )
    assert patched.status_code == 200

    body = {"filed_for_other": True, "consent_confirmed": False}
    no_auth = await client.post(
        f"/v1/intake/sessions/{session_id}/submit",
        json=body,
        headers={"Idempotency-Key": "no-auth"},
    )
    assert no_auth.status_code == 401

    no_consent = await client.post(
        f"/v1/intake/sessions/{session_id}/submit",
        json=body,
        headers={**bearer("citizen-token"), "Idempotency-Key": "with-consent"},
    )
    assert no_consent.status_code == 422

    # The failed request rolled back, so the same key can be used once consent is given.
    body["consent_confirmed"] = True
    accepted = await client.post(
        f"/v1/intake/sessions/{session_id}/submit",
        json=body,
        headers={**bearer("citizen-token"), "Idempotency-Key": "with-consent"},
    )
    assert accepted.status_code == 200
    async with db() as session:
        complaint = await session.scalar(
            select(Complaint).where(Complaint.public_id == accepted.json()["public_id"])
        )
        assert complaint is not None
        assert complaint.filed_by_helper == 1 and complaint.helper_consent_at is not None


async def test_failed_submit_frees_the_key_after_the_draft_is_completed(
    client: AsyncClient, db: Sessions, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    sessions.add("citizen-token", citizen)
    started = await client.post(
        "/v1/intake/sessions",
        json={"language": "en", "filed_for_other": False},
        headers={**bearer("citizen-token"), "Idempotency-Key": "start-retry"},
    )
    session_id = started.json()["session_id"]
    first_patch = await client.patch(
        f"/v1/intake/sessions/{session_id}",
        json={"description": "No water for three days"},
        headers=bearer("citizen-token"),
    )
    assert first_patch.status_code == 200

    headers = {**bearer("citizen-token"), "Idempotency-Key": "retry-after-422"}
    missing = await client.post(
        f"/v1/intake/sessions/{session_id}/submit", json={}, headers=headers
    )
    assert missing.status_code == 422

    second_patch = await client.patch(
        f"/v1/intake/sessions/{session_id}",
        json={"taluka": "Hingna", "locality": "Ward 4"},
        headers=bearer("citizen-token"),
    )
    assert second_patch.status_code == 200
    accepted = await client.post(
        f"/v1/intake/sessions/{session_id}/submit", json={}, headers=headers
    )
    assert accepted.status_code == 200


async def test_submit_is_limited_to_five_per_hour_per_citizen(
    client: AsyncClient, db: Sessions, auth_settings: Settings, sessions: FakeSessions
) -> None:
    citizen = await add_citizen(db)
    sessions.add("citizen-token", citizen)
    draft_ids = [await make_draft(db, auth_settings, citizen) for _ in range(6)]

    for index, session_id in enumerate(draft_ids[:5]):
        response = await client.post(
            f"/v1/intake/sessions/{session_id}/submit",
            json={},
            headers={**bearer("citizen-token"), "Idempotency-Key": f"submit-{index}"},
        )
        assert response.status_code == 200
        assert response.headers["ratelimit-limit"] == "5"

    blocked = await client.post(
        f"/v1/intake/sessions/{draft_ids[5]}/submit",
        json={},
        headers={**bearer("citizen-token"), "Idempotency-Key": "submit-blocked"},
    )
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "RATE_LIMITED"
    assert blocked.headers["retry-after"]

    # A replay of an accepted request still returns its result.
    replay = await client.post(
        f"/v1/intake/sessions/{draft_ids[0]}/submit",
        json={},
        headers={**bearer("citizen-token"), "Idempotency-Key": "submit-0"},
    )
    assert replay.status_code == 200


async def test_main_wires_intake_and_reference_routes_and_cors(
    auth_settings: Settings,
) -> None:
    settings = auth_settings.model_copy(
        update={
            "api_base_url": "http://localhost:8000",
            "database_url": SecretStr("postgresql+asyncpg://civic:civic@127.0.0.1:1/civic"),
            "redis_broker_url": SecretStr("redis://127.0.0.1:1/0"),
            "redis_cache_url": SecretStr("redis://127.0.0.1:1/1"),
            "cookie_domain": "localhost",
            "cors_origins": ["https://app.civic.test"],
            "sms_adapter": "noop",
            "smtp_url": SecretStr("smtp://127.0.0.1:1"),
            "smtp_from_email": "no-reply@civic.test",
        }
    )
    app = create_app(settings)
    paths = app.openapi()["paths"]
    assert "/v1/intake/sessions" in paths
    assert "/v1/intake/sessions/{session_id}" in paths
    assert "/v1/intake/sessions/{session_id}/submit" in paths
    assert "/v1/reference/categories" in paths
    assert "/v1/reference/localities" in paths

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://api.civic.test"
    ) as http:
        preflight = await http.options(
            "/v1/intake/sessions",
            headers={
                "Origin": "https://app.civic.test",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "idempotency-key,x-intake-token",
            },
        )
    assert preflight.status_code == 200
    allowed = preflight.headers["access-control-allow-headers"].lower()
    assert "idempotency-key" in allowed and "x-intake-token" in allowed
