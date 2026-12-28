import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api import admin_staff
from app.api.deps import AuthServices
from app.api.errors import register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import csrf_token
from app.db.models import Complaint, ComplaintEvent, Outbox, StaffUser

pytestmark = pytest.mark.asyncio

SECRET = SecretStr("test-secret")
CSRF = csrf_token(SECRET, "tok")


class FakeSessions:
    def __init__(self) -> None:
        self.principal = SimpleNamespace(
            role="admin",
            subject_id="T-ADMIN",
            session_id="s1",
            step_up_at=datetime.now(UTC),
            transport="cookie",
        )

    async def resolve(self, token: str, device: str | None) -> SimpleNamespace:
        return self.principal


@pytest_asyncio.fixture
async def db() -> AsyncIterator[AsyncSession]:
    url = os.getenv("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL is not set")
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        transaction = await conn.begin()
        async with AsyncSession(
            bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
        ) as session:
            await session.execute(update(StaffUser).values(is_triage=False))
            for staff_id, role in (("T-OFF", "officer"), ("T-ADM2", "admin")):
                session.add(
                    StaffUser(
                        staff_id=staff_id,
                        email_hash=staff_id,
                        email_enc=b"x",
                        email_key_id="k1",
                        role=role,
                    )
                )
            await session.commit()
            yield session
        await transaction.rollback()
    await engine.dispose()


@pytest.fixture
def sessions() -> FakeSessions:
    return FakeSessions()


@pytest_asyncio.fixture
async def client(db: AsyncSession, sessions: FakeSessions) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(admin_staff.router)
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=None,  # type: ignore[arg-type]
        settings=SimpleNamespace(session_secret=SECRET),  # type: ignore[arg-type]
    )
    app.dependency_overrides[get_db] = lambda: db
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={"cc_session": "tok", "cc_csrf": CSRF},
    ) as http:
        yield http


async def patch(client: AsyncClient, staff_id: str, value: bool) -> Response:
    return await client.patch(
        f"/v1/admin/staff/{staff_id}",
        json={"is_triage": value},
        headers={"X-CSRF-Token": CSRF},
    )


async def audited(db: AsyncSession) -> int:
    rows = await db.scalars(select(ComplaintEvent).where(ComplaintEvent.action == "triage_changed"))
    return sum(1 for e in rows if e.detail_json and e.detail_json["staff_id"] == "T-OFF")


async def alerts(db: AsyncSession) -> int:
    rows = await db.scalars(select(Outbox).where(Outbox.topic == "admin_alert.no_triage_officer"))
    return len(list(rows))


async def test_set_is_audited_once(client: AsyncClient, db: AsyncSession) -> None:
    before = await audited(db)

    assert (await patch(client, "T-OFF", True)).status_code == 200
    assert (await patch(client, "T-OFF", True)).status_code == 200

    assert (await db.get_one(StaffUser, "T-OFF")).is_triage is True
    assert await audited(db) == before + 1


async def test_needs_admin_and_step_up(client: AsyncClient, sessions: FakeSessions) -> None:
    sessions.principal.step_up_at = None
    assert (await patch(client, "T-OFF", True)).status_code == 403
    sessions.principal.step_up_at = datetime.now(UTC)
    sessions.principal.role = "officer"
    assert (await patch(client, "T-OFF", True)).status_code == 403


async def test_target_must_be_an_officer(client: AsyncClient) -> None:
    assert (await patch(client, "T-ADM2", True)).status_code == 422
    assert (await patch(client, "T-missing", True)).status_code == 404


async def test_removing_the_last_one_alerts_if_items_wait(
    client: AsyncClient, db: AsyncSession
) -> None:
    db.add(
        Complaint(
            complaint_id="T-U1",
            public_id="T-GRV-U1",
            language="en",
            input_mode="text",
            text_original_enc=b"x",
            text_key_id="k1",
            text_masked="masked",
            status="flagged_for_review",
        )
    )
    await db.commit()
    before = await alerts(db)

    await patch(client, "T-OFF", True)
    assert (await patch(client, "T-OFF", False)).status_code == 200

    assert await alerts(db) == before + 1
