import logging
import os
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from structlog.testing import capture_logs

from app.api import staff_complaints
from app.api.deps import AuthServices
from app.api.errors import register_error_handlers
from app.auth.crypto import csrf_token, keyed_hash
from app.db.models import (
    Category,
    Complaint,
    ComplaintEvent,
    Department,
    Outbox,
    Promise,
    ReviewItem,
    StaffDepartment,
    StaffUser,
    WorkOrder,
)
from app.domain.sensitivity import CARRIED_KEY

pytestmark = pytest.mark.asyncio

SECRET = SecretStr("test-secret")
QUEUE = "/v1/staff/review_queue"
URL = f"{QUEUE}/T-R1/decision"
CSRF = csrf_token(SECRET, "tok")
FILED = datetime(2026, 12, 1, 10, tzinfo=UTC)
APPROVE = {"decision": "approve", "reason": "Checked and correct"}
CLEAR = {"decision": "override", "reason": "Picked by mistake", "changes": {"sensitive": False}}


def override(**changes: object) -> dict[str, object]:
    return {"decision": "override", "reason": "Wrong category", "changes": changes}


class FakeSessions:
    def __init__(self) -> None:
        self.principal = SimpleNamespace(
            role="officer",
            subject_id="T-S1",
            session_id="s1",
            department_ids=("T-D1",),
            step_up_at=None,
            transport="cookie",
        )

    async def resolve(self, token: str, device: str | None) -> SimpleNamespace:
        return self.principal


class FakeLimiter:
    async def hit(self, rules: object) -> SimpleNamespace:
        return SimpleNamespace(raise_if_blocked=lambda: None, headers=lambda: {})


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
            for department_id in ("T-D1", "T-D2"):
                session.add(Department(department_id=department_id, name=department_id))
            session.add(
                StaffUser(
                    staff_id="T-S1",
                    email_hash="T-hash",
                    email_enc=b"x",
                    email_key_id="k1",
                    role="officer",
                )
            )
            await session.flush()
            session.add(StaffDepartment(staff_id="T-S1", department_id="T-D1"))
            for category_id, department_id, sensitive in (
                ("T-PLAIN", "T-D1", 0),
                ("T-SENS", "T-D1", 1),
                ("T-OTHER", "T-D2", 0),  # this department has no officer
            ):
                session.add(
                    Category(
                        category_id=category_id,
                        category="Test",
                        responsible_department_id=department_id,
                        sla_days=3,
                        sensitive=sensitive,
                    )
                )
            await session.flush()
            session.add(
                Complaint(
                    complaint_id="T-C1",
                    public_id="T-GRV-1",
                    language="en",
                    input_mode="text",
                    text_original_enc=b"x",
                    text_key_id="k1",
                    text_masked="masked",
                    status="flagged_for_review",
                    category_id="T-PLAIN",
                    department_id="T-D1",
                    sensitive=1,
                    filed_at=FILED,
                )
            )
            await session.flush()
            session.add(
                ReviewItem(
                    review_id="T-R1",
                    complaint_id="T-C1",
                    rule="earlier_sensitive_choice",
                    suggestion_json={CARRIED_KEY: {"sensitive": True}},
                )
            )
            await session.commit()  # releases a savepoint, still rolled back below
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
    app.include_router(staff_complaints.router)
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=FakeLimiter(),  # type: ignore[arg-type]
        settings=SimpleNamespace(session_secret=SECRET, phone_pepper=SECRET),  # type: ignore[arg-type]
    )
    app.dependency_overrides[staff_complaints.get_db] = lambda: db
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={"cc_session": "tok", "cc_csrf": CSRF},
    ) as http:
        yield http


async def post(client: AsyncClient, body: Mapping[str, object], csrf: str = CSRF) -> Response:
    return await client.post(URL, json=body, headers={"X-CSRF-Token": csrf})


async def listed(client: AsyncClient, **params: str) -> list[dict[str, object]]:
    response = await client.get(QUEUE, params=params)
    assert response.status_code == 200
    return [i for i in response.json()["items"] if i["review_id"] == "T-R1"]


async def load(db: AsyncSession) -> Complaint:
    db.expunge_all()
    return await db.get_one(Complaint, "T-C1")


async def count(db: AsyncSession, model: type[Promise] | type[WorkOrder]) -> int:
    rows = await db.scalars(select(model).where(model.complaint_id == "T-C1"))
    return len(list(rows))


async def topics(db: AsyncSession) -> list[str]:
    query = select(Outbox.topic).where(Outbox.payload["complaint_id"].astext == "T-C1")
    return list(await db.scalars(query))


async def untouched(db: AsyncSession) -> None:
    complaint = await load(db)
    item = await db.get_one(ReviewItem, "T-R1")
    assert (complaint.status, complaint.category_id, item.status) == (
        "flagged_for_review",
        "T-PLAIN",
        "open",
    )
    assert (await count(db, Promise), await count(db, WorkOrder), await topics(db)) == (0, 0, [])


async def unclassify(db: AsyncSession, *, triage: bool, sealed: bool = False) -> None:
    complaint = await db.get_one(Complaint, "T-C1")
    complaint.department_id = complaint.category_id = None
    complaint.sensitive = int(sealed)
    (await db.get_one(StaffUser, "T-S1")).is_triage = triage
    await db.commit()


async def test_approve_does_everything(client: AsyncClient, db: AsyncSession) -> None:
    assert (await post(client, APPROVE)).status_code == 200

    complaint = await load(db)
    assert (complaint.status, complaint.assigned_staff_id) == ("assigned", "T-S1")
    assert complaint.sla_due_at == FILED + timedelta(days=3)
    assert (await count(db, Promise), await count(db, WorkOrder)) == (3, 1)
    assert await topics(db) == ["webhook.department"]
    due = await db.scalar(
        select(Promise.due_at).where(Promise.complaint_id == "T-C1", Promise.kind == "resolution")
    )
    assert due == FILED + timedelta(days=3)  # from filed_at, not the review


async def test_double_decision(client: AsyncClient, db: AsyncSession) -> None:
    assert (await post(client, APPROVE)).status_code == 200
    assert (await post(client, APPROVE)).status_code == 409
    assert (await count(db, Promise), await count(db, WorkOrder)) == (3, 1)


async def test_new_category_sets_department_and_queues_without_officer(
    client: AsyncClient, db: AsyncSession
) -> None:
    assert (await post(client, override(category_id="T-OTHER"))).status_code == 200

    complaint = await load(db)
    assert complaint.department_id == "T-D2"
    assert (complaint.status, complaint.assigned_staff_id) == ("flagged_for_review", None)
    assert complaint.sensitive == 1  # not removed by the plain category
    assert (await count(db, Promise), await count(db, WorkOrder)) == (3, 0)
    assert sorted(await topics(db)) == ["admin_alert.no_officer", "department.reassigned"]


async def test_new_category_flags_apply(client: AsyncClient, db: AsyncSession) -> None:
    (await db.get_one(Complaint, "T-C1")).sensitive = 0
    await db.commit()

    assert (await post(client, override(category_id="T-SENS"))).status_code == 200
    assert (await load(db)).sensitive == 1


@pytest.mark.parametrize(
    "body",
    [
        override(category_id="T-MISSING"),
        override(category_id="T-OTHER", department_id="T-D2"),
        override(),
        APPROVE | {"changes": {"category_id": "T-SENS"}},
        override(category_id="T-SENS", sensitive=False),
        {"decision": "approve"},
        APPROVE | {"reason": "ok"},
    ],
)
async def test_invalid_requests(
    client: AsyncClient, db: AsyncSession, body: dict[str, object]
) -> None:
    assert (await post(client, body)).status_code == 422
    await untouched(db)


async def test_approve_without_category(client: AsyncClient, db: AsyncSession) -> None:
    (await db.get_one(Complaint, "T-C1")).category_id = None
    await db.commit()

    assert (await post(client, APPROVE)).status_code == 422
    assert await count(db, Promise) == 0


async def test_clears_the_carried_flag(client: AsyncClient, db: AsyncSession) -> None:
    assert (await post(client, CLEAR)).status_code == 200
    assert (await load(db)).sensitive == 0


async def test_reason_is_masked_and_only_its_hash_is_audited(
    client: AsyncClient, db: AsyncSession
) -> None:
    body = APPROVE | {"reason": "Caller 9876543210 confirmed"}

    assert (await post(client, body)).status_code == 200

    item = await db.get_one(ReviewItem, "T-R1")
    event = (
        await db.scalars(
            select(ComplaintEvent).where(
                ComplaintEvent.complaint_id == "T-C1", ComplaintEvent.action == "review_decision"
            )
        )
    ).one()
    assert item.decision_reason == "Caller [PHONE] confirmed"
    assert event.reason is None
    assert event.detail_json is not None
    assert event.detail_json["reason_hmac"] == keyed_hash(
        SECRET, "review_reason", item.decision_reason
    )


async def test_other_department_csrf_and_role(
    client: AsyncClient, db: AsyncSession, sessions: FakeSessions
) -> None:
    assert (await post(client, APPROVE, csrf="wrong")).status_code == 403
    sessions.principal.department_ids = ("T-D2",)
    assert (await post(client, APPROVE)).status_code == 404
    sessions.principal.role = "citizen"
    assert (await post(client, APPROVE)).status_code == 403
    await untouched(db)


async def test_failure_rolls_everything_back(
    client: AsyncClient, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail() -> None:
        raise RuntimeError("boom")

    with monkeypatch.context() as patch:
        patch.setattr(db, "commit", fail)
        with pytest.raises(RuntimeError):
            await post(client, APPROVE)
    await db.rollback()  # what closing the real session does

    await untouched(db)


async def test_non_triage_cannot_see_unclassified(
    client: AsyncClient, db: AsyncSession, sessions: FakeSessions
) -> None:
    await unclassify(db, triage=False)
    sessions.principal.step_up_at = datetime.now(UTC)

    for role in ("officer", "admin"):
        sessions.principal.role = role
        assert (await client.get(QUEUE, params={"unclassified": "true"})).status_code == 403
        assert (await post(client, override(category_id="T-PLAIN"))).status_code == 404


async def test_triage_reads_unsealed_text_after_step_up(
    client: AsyncClient, db: AsyncSession, sessions: FakeSessions
) -> None:
    await unclassify(db, triage=True)
    body = override(category_id="T-PLAIN")
    assert (await client.get(QUEUE, params={"unclassified": "true"})).status_code == 403
    assert (await post(client, body)).status_code == 403

    sessions.principal.step_up_at = datetime.now(UTC)

    assert (await listed(client, unclassified="true"))[0]["text_masked"] == "masked"
    assert (await post(client, body)).status_code == 200


async def test_sealed_text_appears_in_no_response_or_log(
    client: AsyncClient,
    db: AsyncSession,
    sessions: FakeSessions,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = "SEALED-MARKER-93f1"
    await unclassify(db, triage=True, sealed=True)
    complaint = await db.get_one(Complaint, "T-C1")
    complaint.text_masked = complaint.summary_ai = marker
    await db.commit()
    sessions.principal.step_up_at = datetime.now(UTC)
    caplog.set_level(logging.INFO)

    with capture_logs() as logs:
        queue = await client.get(QUEUE, params={"unclassified": "true"})
        decision = await post(client, override(category_id="T-PLAIN"))

    assert decision.status_code == 403
    item = next(i for i in queue.json()["items"] if i["review_id"] == "T-R1")
    assert set(item) == {
        "review_id",
        "public_id",
        "created_at",
        "language",
        "sensitive",
        "identity_hiding",
        "status",
    }
    audit = list(await db.scalars(select(ComplaintEvent.detail_json)))
    output = capsys.readouterr()
    for seen in (
        queue.text,
        decision.text,
        caplog.text,
        str(logs),
        output.out,
        output.err,
        str(audit),
    ):
        assert marker not in seen


async def test_decided_but_unassigned_stays_in_the_queue(
    client: AsyncClient, sessions: FakeSessions
) -> None:
    assert (await listed(client))[0]["text_masked"] is None
    assert (await post(client, override(category_id="T-OTHER"))).status_code == 200

    sessions.principal.role = "admin"
    assert (await listed(client))[0]["status"] == "overridden"


async def test_assigned_item_leaves_the_queue(client: AsyncClient) -> None:
    assert (await post(client, APPROVE)).status_code == 200
    assert await listed(client) == []
