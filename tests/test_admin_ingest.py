"""Admin CSV ingest API against a real Postgres (needs Docker)."""

import csv
import io
import logging
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from structlog.testing import capture_logs

from app.api import admin_ingest, reference, staff_complaints
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import FieldCipher, new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    Complaint,
    ComplaintEvent,
    Department,
    HistoricalDetail,
    IngestJob,
    Notification,
    Outbox,
    StaffUser,
)
from app.domain.ingest import MAX_UPLOAD_BYTES

pytestmark = pytest.mark.asyncio

ADMIN_ID = "T5-ADMIN"
TOKEN = "admin-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

HISTORY_HEADER = [
    "grievance_id",
    "complaint_text",
    "category_id",
    "department_id",
    "broad_location_taluka",
    "broad_location_locality",
    "submission_date",
    "resolution_date",
    "status",
    "resolution_text",
    "citizen_feedback",
    "priority",
    "sla_days",
    "sensitive",
    "identity_hiding",
    "resolution_actor",
    "ai_auto_closed",
    "data_origin",
]


class FakeSessions:
    def __init__(self) -> None:
        self.principal = Principal(
            session_id=new_ulid(),
            subject_type="staff",
            subject_id=ADMIN_ID,
            role="admin",
            department_ids=(),
            remember=False,
            device_hash=None,
            step_up_at=datetime.now(UTC),
            transport="bearer",
        )

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token != TOKEN:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principal


class FakeLimiter:
    async def hit(self, rules: object) -> SimpleNamespace:
        return SimpleNamespace(raise_if_blocked=lambda: None, headers=lambda: {})


@pytest.fixture
def sessions() -> FakeSessions:
    return FakeSessions()


@pytest_asyncio.fixture
async def db(migrated_url: str) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(migrated_url)
    async with engine.connect() as connection:
        transaction = await connection.begin()
        async with AsyncSession(
            bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
        ) as session:
            session.add(
                StaffUser(
                    staff_id=ADMIN_ID,
                    email_hash=ADMIN_ID,
                    email_enc=b"x",
                    email_key_id="v1",
                    role="admin",
                )
            )
            await session.commit()
            yield session
        await transaction.rollback()
    await engine.dispose()


@pytest_asyncio.fixture
async def client(
    db: AsyncSession, auth_settings: Settings, sessions: FakeSessions
) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(admin_ingest.router)
    app.include_router(staff_complaints.router)
    app.include_router(reference.router)
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=FakeLimiter(),  # type: ignore[arg-type]
        settings=auth_settings,
    )

    async def override_db() -> AsyncIterator[AsyncSession]:
        yield db

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


def csv_bytes(
    header: Sequence[str], rows: Sequence[Sequence[str]] = (), *, bom: bool = False
) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    data = buffer.getvalue().encode("utf-8")
    return b"\xef\xbb\xbf" + data if bom else data


DEPARTMENT_DATA = csv_bytes(
    ["department_id", "department_name", "mock_webhook_id"],
    [["T5-D1", "Public Works", "MOCK-WEBHOOK-T5-1"]],
)
CATEGORY_DATA = csv_bytes(
    [
        "category_id",
        "category",
        "responsible_department_id",
        "sla_days",
        "sensitive",
        "identity_hiding",
        "default_priority",
        "auto_resolution_allowed",
    ],
    [["T5-C1", "Roads", "T5-D1", "5", "False", "False", "HIGH", "True"]],
)


def upload_headers(key: str | None = None) -> dict[str, str]:
    return {**AUTH, "Idempotency-Key": key or str(uuid.uuid4())}


async def upload(
    client: AsyncClient,
    kind: str,
    content: bytes,
    *,
    filename: str = "departments.csv",
    content_type: str = "text/csv",
    key: str | None = None,
    headers: dict[str, str] | None = None,
) -> Response:
    return await client.post(
        f"/v1/admin/ingest/{kind}",
        files={"file": (filename, content, content_type)},
        headers=upload_headers(key) if headers is None else headers,
    )


async def job_count(db: AsyncSession) -> int:
    return await db.scalar(select(func.count()).select_from(IngestJob)) or 0


async def audit_count(db: AsyncSession) -> int:
    count = await db.scalar(
        select(func.count())
        .select_from(ComplaintEvent)
        .where(ComplaintEvent.action == "csv_ingested", ComplaintEvent.complaint_id.is_(None))
    )
    return count or 0


async def test_upload_creates_job_and_audit(client: AsyncClient, db: AsyncSession) -> None:
    jobs_before = await job_count(db)
    audits_before = await audit_count(db)

    response = await upload(client, "departments", DEPARTMENT_DATA, filename="../../evil.csv")

    assert response.status_code == 202
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"job_id", "status"}
    assert body["status"] == "uploaded"

    job = await db.get(IngestJob, body["job_id"])
    assert job is not None
    assert job.file_kind == "departments"
    assert job.filename == "evil.csv"
    assert job.rows_ok == 1
    assert job.rows_rejected == 0
    assert job.errors_json is None
    assert job.created_by == ADMIN_ID
    assert await db.get(Department, "T5-D1") is not None
    assert await job_count(db) == jobs_before + 1
    assert await audit_count(db) == audits_before + 1

    event = await db.scalar(
        select(ComplaintEvent)
        .where(ComplaintEvent.action == "csv_ingested")
        .order_by(ComplaintEvent.event_id.desc())
    )
    assert event is not None
    assert event.complaint_id is None
    assert event.actor_type == "admin"
    assert event.actor_id == ADMIN_ID
    assert event.detail_json == {
        "job_id": job.job_id,
        "kind": "departments",
        "rows_ok": 1,
        "rows_rejected": 0,
    }


async def test_rows_with_errors_still_return_202(client: AsyncClient, db: AsyncSession) -> None:
    data = csv_bytes(
        ["department_id", "department_name"],
        [["T5-D2", "Good"], ["T5-D3", ""]],
    )
    response = await upload(client, "departments", data)
    assert response.status_code == 202
    job = await db.get(IngestJob, response.json()["job_id"])
    assert job is not None
    assert job.rows_ok == 1
    assert job.rows_rejected == 1
    assert job.errors_json == [{"row": 3, "error": "department_name is required."}]
    assert await db.get(Department, "T5-D2") is not None
    assert await db.get(Department, "T5-D3") is None


async def test_reupload_is_idempotent(client: AsyncClient, db: AsyncSession) -> None:
    first = await upload(client, "departments", DEPARTMENT_DATA)
    second = await upload(client, "departments", DEPARTMENT_DATA)
    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["job_id"] != second.json()["job_id"]
    jobs = [
        await db.get(IngestJob, first.json()["job_id"]),
        await db.get(IngestJob, second.json()["job_id"]),
    ]
    assert all(job is not None and job.rows_ok == 1 for job in jobs)
    count = await db.scalar(
        select(func.count()).select_from(Department).where(Department.department_id == "T5-D1")
    )
    assert count == 1


async def test_history_upload_encrypts_and_commits(
    client: AsyncClient, db: AsyncSession, auth_settings: Settings
) -> None:
    assert (await upload(client, "departments", DEPARTMENT_DATA)).status_code == 202
    assert (
        await upload(client, "categories", CATEGORY_DATA, filename="categories.csv")
    ).status_code == 202

    history = csv_bytes(
        HISTORY_HEADER,
        [
            [
                "T5-G1",
                "Broken street light near the school.",
                "T5-C1",
                "T5-D1",
                "Hingna",
                "Ward 4",
                "2025-07-01",
                "2025-07-03",
                "Closed",
                "Repaired the light.",
                "Satisfied",
                "HIGH",
                "5",
                "False",
                "False",
                "HUMAN_OFFICER",
                "False",
                "SYNTHETIC_DEMO",
            ]
        ],
        bom=True,
    )
    response = await upload(client, "history", history, filename="history.csv")
    assert response.status_code == 202
    job = await db.get(IngestJob, response.json()["job_id"])
    assert job is not None
    assert job.file_kind == "history"
    assert job.rows_ok == 1
    assert job.rows_rejected == 0

    complaint = await db.get(Complaint, "T5-G1")
    assert complaint is not None
    assert complaint.status == "closed"
    assert complaint.data_origin == "synthetic_demo"
    cipher = FieldCipher.from_settings(auth_settings)
    assert (
        cipher.decrypt(
            complaint.text_key_id,
            complaint.text_original_enc,
            "complaints.text_original:T5-G1",
        )
        == "Broken street light near the school."
    )
    detail = await db.get(HistoricalDetail, "T5-G1")
    assert detail is not None
    assert detail.resolution_text == "Repaired the light."
    assert detail.resolution_actor == "HUMAN_OFFICER"

    localities = await client.get("/v1/reference/localities")
    assert localities.status_code == 200
    assert {"taluka": "Hingna", "locality": "Ward 4"} in localities.json()


async def test_idempotency_key_replays_and_conflicts(client: AsyncClient, db: AsyncSession) -> None:
    jobs_before = await job_count(db)
    audits_before = await audit_count(db)
    key = str(uuid.uuid4())

    first = await upload(client, "departments", DEPARTMENT_DATA, key=key)
    second = await upload(client, "departments", DEPARTMENT_DATA, key=key)

    assert first.status_code == 202
    assert second.status_code == 202
    assert second.json() == first.json()
    assert await job_count(db) == jobs_before + 1
    assert await audit_count(db) == audits_before + 1

    other_data = csv_bytes(["department_id", "department_name"], [["T5-DX", "Different content"]])
    conflict = await upload(client, "departments", other_data, key=key)
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "CONFLICT"

    other_kind = await upload(client, "categories", DEPARTMENT_DATA, key=key)
    assert other_kind.status_code == 409
    assert await job_count(db) == jobs_before + 1

    missing = await upload(client, "departments", DEPARTMENT_DATA, headers=AUTH)
    assert missing.status_code == 422
    assert missing.json()["code"] == "VALIDATION_ERROR"
    assert await job_count(db) == jobs_before + 1
    assert await audit_count(db) == audits_before + 1


async def test_import_sends_no_notifications_or_webhooks(
    client: AsyncClient, db: AsyncSession
) -> None:
    outbox_before = await db.scalar(select(func.count()).select_from(Outbox))
    notifications_before = await db.scalar(select(func.count()).select_from(Notification))

    assert (await upload(client, "departments", DEPARTMENT_DATA)).status_code == 202
    assert (
        await upload(client, "categories", CATEGORY_DATA, filename="categories.csv")
    ).status_code == 202
    history = csv_bytes(
        HISTORY_HEADER,
        [
            [
                "T5-G-QUIET",
                "Quiet import.",
                "T5-C1",
                "T5-D1",
                "Hingna",
                "Ward 4",
                "2025-07-01",
                "",
                "Submitted",
                "",
                "",
                "LOW",
                "5",
                "False",
                "False",
                "NOT_RESOLVED",
                "False",
                "SYNTHETIC_DEMO",
            ]
        ],
    )
    assert (await upload(client, "history", history, filename="history.csv")).status_code == 202

    assert await db.scalar(select(func.count()).select_from(Outbox)) == outbox_before
    assert await db.scalar(select(func.count()).select_from(Notification)) == notifications_before


async def test_imported_history_public_id_works_on_staff_route(
    client: AsyncClient, db: AsyncSession
) -> None:
    assert (await upload(client, "departments", DEPARTMENT_DATA)).status_code == 202
    history = csv_bytes(
        HISTORY_HEADER,
        [
            [
                "GRV-00001",
                "Imported history row.",
                "",
                "T5-D1",
                "Hingna",
                "Ward 4",
                "2025-07-01",
                "",
                "In Progress",
                "",
                "",
                "MEDIUM",
                "5",
                "False",
                "False",
                "NOT_RESOLVED",
                "False",
                "SYNTHETIC_DEMO",
            ]
        ],
    )
    uploaded = await upload(client, "history", history, filename="history.csv")
    assert uploaded.status_code == 202

    response = await client.post(
        "/v1/staff/complaints/GRV-00001/transition",
        json={"to_status": "resolved_pending_confirmation"},
        headers=upload_headers(),
    )
    assert response.status_code == 200, response.text
    assert response.json()["public_id"] == "GRV-00001"
    assert response.json()["status"] == "resolved_pending_confirmation"


async def test_history_text_is_never_logged(
    client: AsyncClient,
    db: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = "HISTORY-SECRET-MARKER-91f2"
    assert (await upload(client, "departments", DEPARTMENT_DATA)).status_code == 202
    history = csv_bytes(
        HISTORY_HEADER,
        [
            [
                "T5-G-LOG",
                f"My complaint mentions {marker}.",
                "",
                "T5-D1",
                "Hingna",
                "Ward 4",
                "2025-07-01",
                "2025-07-03",
                "Closed",
                f"Resolution mentions {marker}.",
                f"Feedback mentions {marker}.",
                "HIGH",
                "5",
                "False",
                "False",
                "HUMAN_OFFICER",
                "False",
                "SYNTHETIC_DEMO",
            ]
        ],
    )
    caplog.set_level(logging.INFO)
    with capture_logs() as logs:
        response = await upload(client, "history", history, filename="history.csv")

    assert response.status_code == 202
    assert marker not in response.text
    output = capsys.readouterr()
    for seen in (caplog.text, str(logs), output.out, output.err):
        assert marker not in seen


async def test_requires_admin_with_fresh_step_up(
    client: AsyncClient, db: AsyncSession, sessions: FakeSessions
) -> None:
    jobs_before = await job_count(db)
    audits_before = await audit_count(db)

    response = await upload(client, "departments", DEPARTMENT_DATA, headers={})
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHENTICATED"

    sessions.principal = replace(sessions.principal, role="officer")
    response = await upload(client, "departments", DEPARTMENT_DATA)
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"

    sessions.principal = replace(sessions.principal, role="admin", step_up_at=None)
    response = await upload(client, "departments", DEPARTMENT_DATA)
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"

    sessions.principal = replace(
        sessions.principal, step_up_at=datetime.now(UTC) - timedelta(minutes=11)
    )
    response = await upload(client, "departments", DEPARTMENT_DATA)
    assert response.status_code == 403

    assert await job_count(db) == jobs_before
    assert await audit_count(db) == audits_before
    assert await db.get(Department, "T5-D1") is None


async def test_unknown_kind_is_422(client: AsyncClient, db: AsyncSession) -> None:
    jobs_before = await job_count(db)
    response = await upload(client, "citizens", DEPARTMENT_DATA)
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert await job_count(db) == jobs_before


async def test_bad_files_are_422_without_a_job(client: AsyncClient, db: AsyncSession) -> None:
    jobs_before = await job_count(db)
    audits_before = await audit_count(db)
    cases: list[Response] = [
        await client.post(
            "/v1/admin/ingest/departments",
            content=DEPARTMENT_DATA,
            headers={**upload_headers(), "Content-Type": "text/csv"},
        ),
        await client.post(
            "/v1/admin/ingest/departments",
            content=b"--x--\r\n",
            headers={**upload_headers(), "Content-Type": "multipart/form-data"},
        ),
        await client.post(
            "/v1/admin/ingest/departments",
            files={"other": ("departments.csv", DEPARTMENT_DATA, "text/csv")},
            headers=upload_headers(),
        ),
        await upload(client, "departments", DEPARTMENT_DATA, filename="departments.txt"),
        await upload(client, "departments", DEPARTMENT_DATA, content_type="application/pdf"),
        await upload(client, "departments", b""),
        await upload(client, "departments", b"department_id,department_name\r\nD1,\xff\xfe"),
        await upload(client, "departments", b"department_name\r\nOnly name\r\n"),
        await upload(client, "departments", b'department_id,department_name\r\n"D1,x\r\n'),
        await upload(
            client,
            "departments",
            b"department_id,department_name\r\n" + b"x" * (MAX_UPLOAD_BYTES + 1),
        ),
    ]
    for response in cases:
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "VALIDATION_ERROR"

    many = await client.post(
        "/v1/admin/ingest/departments",
        files=[
            ("file", ("a.csv", DEPARTMENT_DATA, "text/csv")),
            ("file", ("b.csv", DEPARTMENT_DATA, "text/csv")),
        ],
        headers=upload_headers(),
    )
    assert many.status_code == 422
    assert many.json()["code"] == "VALIDATION_ERROR"

    assert await job_count(db) == jobs_before
    assert await audit_count(db) == audits_before
    assert await db.get(Department, "T5-D1") is None
