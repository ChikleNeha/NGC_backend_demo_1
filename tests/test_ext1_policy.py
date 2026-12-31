"""Ext1 Slice 1A: policy snapshots, validation, activation and reference switch."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api import admin_policy, reference
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import FieldCipher, new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    Category,
    Citizen,
    Complaint,
    ComplaintEvent,
    Department,
    FieldAnswer,
    InformationRequest,
    Outbox,
    PolicyCategory,
    PolicyDepartment,
    PolicyField,
    PolicyLocalRule,
    PolicyVersion,
    Promise,
    StaffDepartment,
    StaffUser,
    WorkOrder,
)
from app.domain.demo import seed_demo
from app.domain.intake import DraftFields, build_draft_view, start_session, update_draft
from app.domain.policy import (
    FieldDefinition,
    apply_snapshot,
    content_hash,
    effective_policy,
    effective_policy_from_snapshot,
    load_field_answers,
    parse_snapshot,
    store_field_answers,
    validate_field_value,
    validate_snapshot,
)
from app.domain.policy_check import check_policy_cases, load_snapshot_dir
from app.domain.promises import create_promises, ledger_is_intact
from app.domain.submit import SubmitIn, submit_complaint

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[1]
DATASETS = ROOT / "doc" / "datasets"
POLICY_ROOT = ROOT / "doc" / "HackFusion_Policy_Updates"
V1_EMPTY_LOCAL = b"\xef\xbb\xbfcategory_id,taluka,department_id,sla_days,require_review\r\n"
V1_EMPTY_FIELDS = b"\xef\xbb\xbffield_id,prompt,type,constraint\r\n"


def version_files(name: str) -> dict[str, bytes]:
    directory = POLICY_ROOT / name
    return {
        file_name: (directory / file_name).read_bytes()
        for file_name in (
            "department_directory.csv",
            "grievance_category_master.csv",
            "local_rules.csv",
            "fields.csv",
        )
    }


def snapshot_for(name: str) -> Any:
    version = int(name.lstrip("Vv"))
    return parse_snapshot(version_files(name), version=version)


def v1_files() -> dict[str, bytes]:
    department = next(DATASETS.glob("department_directory*.csv"))
    category = next(DATASETS.glob("grievance_category_master*.csv"))
    return {
        "department_directory.csv": department.read_bytes(),
        "grievance_category_master.csv": category.read_bytes(),
        "local_rules.csv": V1_EMPTY_LOCAL,
        "fields.csv": V1_EMPTY_FIELDS,
    }


def v1_snapshot() -> Any:
    return parse_snapshot(v1_files(), version=1)


def replace_csv_cell(
    data: bytes, key_column: str, key_value: str, column: str, value: str
) -> bytes:
    text_value = data.decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text_value)))
    header = list(rows[0].keys())
    for row in rows:
        if row[key_column] == key_value:
            row[column] = value
            break
    else:
        raise AssertionError(f"no row with {key_column}={key_value}")
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=header, lineterminator="\r\n")
    writer.writeheader()
    writer.writerows(rows)
    return b"\xef\xbb\xbf" + buffer.getvalue().encode("utf-8")


def append_csv_rows(data: bytes, rows: Sequence[Sequence[str]]) -> bytes:
    text_value = data.decode("utf-8-sig")
    lines = [line for line in text_value.splitlines() if line.strip()]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    parsed = [next(csv.reader([lines[0]]))] + [next(csv.reader([line])) for line in lines[1:]]
    writer.writerows(parsed + [list(r) for r in rows])
    return b"\xef\xbb\xbf" + buffer.getvalue().encode("utf-8")


@pytest_asyncio.fixture
async def db(migrated_url: str) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(migrated_url)
    async with engine.connect() as connection:
        transaction = await connection.begin()
        async with AsyncSession(
            bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
        ) as session:
            yield session
        await transaction.rollback()
    await engine.dispose()


async def active_version(db: AsyncSession) -> PolicyVersion | None:
    return await db.scalar(select(PolicyVersion).where(PolicyVersion.status == "active"))


async def count_snapshot_rows(db: AsyncSession, policy_version_id: str) -> int:
    total = 0
    for model in (PolicyDepartment, PolicyCategory, PolicyLocalRule, PolicyField):
        total += int(
            await db.scalar(
                select(func.count())
                .select_from(model)
                .where(model.policy_version_id == policy_version_id)
            )
            or 0
        )
    return total


async def test_parse_and_validate_v2_v3_v4() -> None:
    v2 = snapshot_for("V2")
    v3 = snapshot_for("V3")
    v4 = snapshot_for("V4")
    assert validate_snapshot(v2, 1) == []
    assert validate_snapshot(v3, 2) == []
    assert validate_snapshot(v4, 3) == []
    assert (len(v2.departments), len(v2.categories), len(v2.local_rules), len(v2.fields)) == (
        28,
        40,
        160,
        4,
    )
    assert (len(v3.categories), len(v3.local_rules), len(v3.fields)) == (50, 200, 6)
    assert (len(v4.categories), len(v4.local_rules), len(v4.fields)) == (60, 240, 8)
    assert v2.fields[0].prompt == "Nearest public landmark"
    assert content_hash(v2) != content_hash(v3)
    # Version order is checked against the active version.
    assert any(error.code == "version_order" for error in validate_snapshot(v2, None))


async def test_effective_policy_c001_nanded_v1_to_v4(db: AsyncSession) -> None:
    filed_at = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)

    first = await apply_snapshot(db, v1_snapshot(), activated_by="admin-1")
    assert first.status == "active"
    policy_v1 = await effective_policy(db, first.policy_version_id, "C001", "Nanded")
    assert policy_v1.department_id == "D001"
    assert policy_v1.department_name == "Public Works Department"
    assert policy_v1.sla_days == 5
    assert policy_v1.sensitive is False
    assert policy_v1.require_review is False
    assert policy_v1.required_fields == ()
    assert policy_v1.evidence_mode is None
    assert policy_v1.escalation_hours == (24, 12)
    assert policy_v1.due_date(filed_at) == filed_at + timedelta(days=5)

    second = await apply_snapshot(db, snapshot_for("V2"), activated_by="admin-1")
    assert second.status == "active"
    policy_v2 = await effective_policy(db, second.policy_version_id, "C001", "Nanded")
    assert policy_v2.department_id == "D021"
    assert policy_v2.department_name == "Road Inspection Cell"
    assert policy_v2.sla_days == 4
    assert policy_v2.required_fields == ("landmark",)
    assert [field.field_id for field in policy_v2.field_definitions] == ["landmark"]
    assert policy_v2.field_definitions[0].prompt == "Nearest public landmark"

    third = await apply_snapshot(db, snapshot_for("V3"), activated_by="admin-1")
    policy_v3 = await effective_policy(db, third.policy_version_id, "C001", "Nanded")
    assert policy_v3.department_id == "D021"
    assert policy_v3.sla_days == 2
    assert policy_v3.required_fields == ("landmark", "access_blocked")
    assert policy_v3.evidence_mode == "before_after"
    assert policy_v3.escalation_hours == (24, 12)

    fourth = await apply_snapshot(db, snapshot_for("V4"), activated_by="admin-1")
    policy_v4 = await effective_policy(db, fourth.policy_version_id, "C001", "Nanded")
    assert policy_v4.department_id == "D021"
    assert policy_v4.sla_days == 3
    assert policy_v4.required_fields == ("landmark", "access_blocked", "days_seen")
    assert policy_v4.evidence_mode == "before_after"
    assert policy_v4.escalation_hours == (12, 6)


async def test_local_rule_overrides_and_cannot_remove_protections(db: AsyncSession) -> None:
    await apply_snapshot(db, v1_snapshot(), activated_by="admin-1")
    result = await apply_snapshot(db, snapshot_for("V2"), activated_by="admin-1")
    version_id = result.policy_version_id

    bhokar = await effective_policy(db, version_id, "C001", "Bhokar")
    assert bhokar.department_id == "D001"
    assert bhokar.sla_days == 3
    assert bhokar.assignee == "Public Works Department - Duty Officer (Demo)"
    assert bhokar.require_review is False

    hadgaon = await effective_policy(db, version_id, "C001", "Hadgaon")
    assert hadgaon.department_id == "D001"
    assert hadgaon.sla_days == 3
    assert hadgaon.require_review is True

    nanded = await effective_policy(db, version_id, "C001", "Nanded")
    assert nanded.department_id == "D021"
    assert nanded.sla_days == 4
    assert nanded.require_review is False

    # C005/Hadgaon has local require_review=False, but the master category is protected.
    protected = await effective_policy(db, version_id, "C005", "Hadgaon")
    assert protected.sensitive is True
    assert protected.identity_hiding is True
    assert protected.auto_resolution_allowed is False
    assert protected.require_review is True


@pytest.mark.parametrize(
    ("filename", "expected_code", "expected_row"),
    [
        ("duplicate_id.csv", "duplicate_key", 52),
        ("unknown_department.csv", "unknown_department", 9),
        ("unknown_field.csv", "unknown_field", 8),
        ("unsafe_closure.csv", "unsafe_closure", 18),
    ],
)
async def test_each_invalid_v3_is_rejected_and_leaves_v2_active(
    db: AsyncSession, filename: str, expected_code: str, expected_row: int
) -> None:
    await apply_snapshot(db, v1_snapshot(), activated_by="admin-1")
    v2 = await apply_snapshot(db, snapshot_for("V2"), activated_by="admin-1")
    files = version_files("V3")
    files["grievance_category_master.csv"] = (POLICY_ROOT / "invalid_V3" / filename).read_bytes()
    snapshot = parse_snapshot(files, version=3)
    rejected = await apply_snapshot(db, snapshot, activated_by="admin-1")
    assert rejected.status == "rejected"
    assert rejected.policy_version_id != v2.policy_version_id
    match = [error for error in rejected.errors if error.code == expected_code]
    assert match, rejected.errors
    assert match[0].file == "grievance_category_master.csv"
    assert match[0].row == expected_row
    assert await count_snapshot_rows(db, rejected.policy_version_id) == 0
    active = await active_version(db)
    assert active is not None and active.policy_version_id == v2.policy_version_id
    assert (
        int(
            await db.scalar(
                select(func.count())
                .select_from(PolicyVersion)
                .where(
                    PolicyVersion.policy_version_id == rejected.policy_version_id,
                    PolicyVersion.status == "rejected",
                )
            )
            or 0
        )
        == 1
    )
    stored = await db.get(PolicyVersion, rejected.policy_version_id)
    assert stored is not None and stored.errors_json
    assert stored.errors_json[0]["code"] == expected_code

    valid = await apply_snapshot(db, snapshot_for("V3"), activated_by="admin-1")
    assert valid.status == "active"
    active_after = await active_version(db)
    assert active_after is not None
    assert active_after.policy_version_id == valid.policy_version_id


async def test_invalid_snapshots_fail_atomically_and_record_rejections(db: AsyncSession) -> None:
    v1 = await apply_snapshot(db, v1_snapshot(), activated_by="admin-1")
    v2_files = version_files("V2")

    wrong_order = parse_snapshot(v2_files, version=3)
    # Build snapshots and expected codes below; each attempt is applied separately.
    attempts: list[tuple[Any, str]] = [
        (wrong_order, "version_order"),
        (
            parse_snapshot({k: v for k, v in v2_files.items() if k != "fields.csv"}, version=2),
            "missing_file",
        ),
        (
            parse_snapshot({**v2_files, "fields.csv": b"\xff\xfe\x00"}, version=2),
            "bad_encoding",
        ),
        (
            parse_snapshot(
                {
                    **v2_files,
                    "fields.csv": b"\xef\xbb\xbffield_id,prompt\r\nlandmark,Landmark\r\n",
                },
                version=2,
            ),
            "bad_header",
        ),
        (
            parse_snapshot(
                {
                    **v2_files,
                    "grievance_category_master.csv": replace_csv_cell(
                        v2_files["grievance_category_master.csv"],
                        "category_id",
                        "C001",
                        "sla_days",
                        "0",
                    ),
                },
                version=2,
            ),
            "nonpositive_sla",
        ),
        (
            parse_snapshot(
                {
                    **v2_files,
                    "local_rules.csv": append_csv_rows(
                        v2_files["local_rules.csv"],
                        [["C001", "Bhokar", "D001", "3", "False"]],
                    ),
                },
                version=2,
            ),
            "duplicate_local_rule",
        ),
        (
            parse_snapshot(
                {
                    **v2_files,
                    "fields.csv": replace_csv_cell(
                        v2_files["fields.csv"], "field_id", "affected_sites", "constraint", "bad"
                    ),
                },
                version=2,
            ),
            "bad_constraint",
        ),
        (
            parse_snapshot(
                {
                    **v2_files,
                    "local_rules.csv": replace_csv_cell(
                        v2_files["local_rules.csv"], "category_id", "C001", "taluka", "Atlantis"
                    ),
                },
                version=2,
            ),
            "broken_reference",
        ),
    ]
    for snapshot, expected_code in attempts:
        result = await apply_snapshot(db, snapshot, activated_by="admin-1")
        assert result.status == "rejected", expected_code
        assert any(error.code == expected_code for error in result.errors), (
            expected_code,
            result.errors,
        )
        assert await count_snapshot_rows(db, result.policy_version_id) == 0
        active = await active_version(db)
        assert active is not None and active.policy_version_id == v1.policy_version_id


async def test_replay_same_content_returns_existing_version(db: AsyncSession) -> None:
    v1 = await apply_snapshot(db, v1_snapshot(), activated_by="admin-1")
    early_replay = await apply_snapshot(db, v1_snapshot(), activated_by="admin-1")
    assert early_replay.policy_version_id == v1.policy_version_id

    first = await apply_snapshot(db, snapshot_for("V2"), activated_by="admin-1")
    second = await apply_snapshot(db, snapshot_for("V2"), activated_by="admin-1")
    assert second.policy_version_id == first.policy_version_id
    assert second.status == "active"
    assert (
        int(
            await db.scalar(
                select(func.count())
                .select_from(PolicyVersion)
                .where(PolicyVersion.version == 2, PolicyVersion.status != "rejected")
            )
            or 0
        )
        == 1
    )
    assert (
        int(
            await db.scalar(
                select(func.count())
                .select_from(PolicyVersion)
                .where(PolicyVersion.status == "active")
            )
            or 0
        )
        == 1
    )


async def test_concurrent_applies_create_one_activation(migrated_url: str) -> None:
    engine = create_async_engine(migrated_url)
    created_ids: list[str] = []
    try:
        async with AsyncSession(engine) as setup:
            v1 = await apply_snapshot(setup, v1_snapshot(), activated_by="system:test")
            await setup.commit()
            created_ids.append(v1.policy_version_id)

        snapshot_a = snapshot_for("V2")
        snapshot_b = snapshot_for("V2")

        async def worker(snapshot: Any) -> Any:
            async with AsyncSession(engine) as session:
                result = await apply_snapshot(session, snapshot, activated_by="admin-concurrent")
                await session.commit()
                return result

        first, second = await asyncio.gather(worker(snapshot_a), worker(snapshot_b))
        created_ids.extend([first.policy_version_id, second.policy_version_id])
        assert first.status == "active"
        assert second.status == "active"
        assert first.policy_version_id == second.policy_version_id
        async with AsyncSession(engine) as check:
            count = await check.scalar(
                select(func.count())
                .select_from(PolicyVersion)
                .where(PolicyVersion.version == 2, PolicyVersion.status != "rejected")
            )
            active_count = await check.scalar(
                select(func.count())
                .select_from(PolicyVersion)
                .where(PolicyVersion.status == "active")
            )
            assert count == 1
            assert active_count == 1
    finally:
        unique_ids = sorted(set(created_ids))
        async with engine.begin() as connection:
            if unique_ids:
                for model in (
                    PolicyField,
                    PolicyLocalRule,
                    PolicyCategory,
                    PolicyDepartment,
                ):
                    await connection.execute(
                        delete(model).where(model.policy_version_id.in_(unique_ids))
                    )
                await connection.execute(
                    delete(PolicyVersion).where(PolicyVersion.policy_version_id.in_(unique_ids))
                )
        await engine.dispose()


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(
        self,
        token: str,
        subject_id: str,
        role: str,
        *,
        step_up: bool = False,
    ) -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type="staff" if role != "citizen" else "citizen",
            subject_id=subject_id,
            role=role,
            department_ids=(),
            remember=False,
            device_hash=None,
            step_up_at=datetime.now(UTC) if step_up else None,
            transport="bearer",
        )

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token not in self.principals:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principals[token]


class FakeLimiter:
    async def hit(self, rules: object) -> SimpleNamespace:
        return SimpleNamespace(raise_if_blocked=lambda: None, headers=lambda: {})


class FakeCache:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.data[key] = value

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self.data.pop(key, None)


ADMIN_ID = "T1-ADMIN"
ADMIN = "admin-token"
ADMIN_FRESH = "admin-fresh-token"
ADMIN_STALE = "admin-stale-token"
OFFICER = "officer-token"


@pytest_asyncio.fixture
async def api_client(
    migrated_url: str, auth_settings: Settings
) -> AsyncIterator[tuple[AsyncClient, AsyncSession, FakeSessions, FakeCache]]:
    engine = create_async_engine(migrated_url)
    connection = await engine.connect()
    transaction = await connection.begin()
    session = AsyncSession(
        bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
    )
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

    sessions = FakeSessions()
    sessions.add(ADMIN, ADMIN_ID, "admin", step_up=True)
    sessions.add(ADMIN_FRESH, ADMIN_ID, "admin", step_up=True)
    sessions.add(ADMIN_STALE, ADMIN_ID, "admin", step_up=False)
    sessions.add(OFFICER, "T1-OFFICER", "officer", step_up=False)
    cache = FakeCache()

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(admin_policy.router)
    app.include_router(reference.router)
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=FakeLimiter(),  # type: ignore[arg-type]
        settings=auth_settings,
    )
    app.state.redis_clients = (None, cache)

    async def override_db() -> AsyncIterator[AsyncSession]:
        yield session

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http, session, sessions, cache

    await session.close()
    await transaction.rollback()
    await connection.close()
    await engine.dispose()


def auth(token: str, key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def multipart_files(name: str, *, version: int) -> list[tuple[str, tuple[str, bytes, str]]]:
    files = version_files(name)
    return [
        (
            file_name.removesuffix(".csv"),
            (file_name, files[file_name], "text/csv"),
        )
        for file_name in (
            "department_directory.csv",
            "grievance_category_master.csv",
            "local_rules.csv",
            "fields.csv",
        )
    ]


async def apply_http(
    client: AsyncClient,
    listname: str,
    *,
    version: int,
    token: str = ADMIN,
    key: str | None = None,
    extra_files: Sequence[tuple[str, tuple[str, bytes, str]]] = (),
) -> Any:
    files = multipart_files(listname, version=version) + list(extra_files)
    return await client.post(
        "/v1/admin/policy/apply",
        data={"version": str(version)},
        files=files,
        headers=auth(token, key or str(uuid.uuid4())),
    )


async def test_admin_policy_apply_auth_step_up_and_idempotency(
    api_client: tuple[AsyncClient, AsyncSession, FakeSessions, FakeCache],
) -> None:
    client, session, _, cache = api_client
    v1 = await apply_snapshot(session, v1_snapshot(), activated_by="system:test")
    await session.commit()

    unauth = await client.post(
        "/v1/admin/policy/apply",
        data={"version": "2"},
        files=multipart_files("V2", version=2),
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert unauth.status_code == 401
    forbidden = await apply_http(client, "V2", version=2, token=OFFICER)
    assert forbidden.status_code == 403
    stale = await apply_http(client, "V2", version=2, token=ADMIN_STALE)
    assert stale.status_code == 403
    missing_key = await client.post(
        "/v1/admin/policy/apply",
        data={"version": "2"},
        files=multipart_files("V2", version=2),
        headers=auth(ADMIN),
    )
    assert missing_key.status_code == 422

    key = str(uuid.uuid4())
    first = await apply_http(client, "V2", version=2, key=key)
    assert first.status_code == 200, first.text
    body = first.json()
    assert set(body) == {
        "policy_version_id",
        "version",
        "status",
        "content_hash",
        "activated_at",
        "re_evaluated",
    }
    assert body["version"] == 2
    assert body["status"] == "active"
    assert body["re_evaluated"] == 0
    assert len(body["content_hash"]) == 64

    replay = await apply_http(client, "V2", version=2, key=key)
    assert replay.status_code == 200
    assert replay.json()["policy_version_id"] == body["policy_version_id"]

    same_content_new_key = await apply_http(client, "V2", version=2, token=ADMIN_FRESH)
    assert same_content_new_key.status_code == 200
    assert same_content_new_key.json()["policy_version_id"] == body["policy_version_id"]
    stored = await session.get(PolicyVersion, body["policy_version_id"])
    assert stored is not None and stored.activated_by == ADMIN_ID

    # Reference endpoint switches additively and cache is keyed by active version.
    categories = await client.get("/v1/reference/categories")
    assert categories.status_code == 200
    items = categories.json()
    assert len(items) == 40
    c001 = next(item for item in items if item["category_id"] == "C001")
    assert c001["category_id"] == "C001"
    assert c001["policy_version"] == 2
    assert c001["required_fields"] == [
        {
            "field_id": "landmark",
            "prompt": "Nearest public landmark",
            "type": "text",
            "constraint": None,
        }
    ]
    assert c001["evidence_mode"] is None
    assert f"cc:ref:categories:{body['policy_version_id']}" in cache.data

    v3 = await apply_http(client, "V3", version=3, token=ADMIN_FRESH)
    assert v3.status_code == 200, v3.text
    assert f"cc:ref:categories:{body['policy_version_id']}" not in cache.data
    categories_v3 = await client.get("/v1/reference/categories")
    assert categories_v3.status_code == 200
    c001_v3 = next(item for item in categories_v3.json() if item["category_id"] == "C001")
    assert c001_v3["policy_version"] == 3
    assert c001_v3["evidence_mode"] == "before_after"
    assert [field["field_id"] for field in c001_v3["required_fields"]] == [
        "landmark",
        "access_blocked",
    ]
    assert v1.status == "active"


async def test_admin_policy_rejections_no_row_text_and_version_log(
    api_client: tuple[AsyncClient, AsyncSession, FakeSessions, FakeCache],
) -> None:
    client, session, _, _ = api_client
    await apply_snapshot(session, v1_snapshot(), activated_by="system:test")
    v2 = await apply_snapshot(session, snapshot_for("V2"), activated_by="system:test")
    await session.commit()

    bad_files = version_files("V3")
    bad_master = replace_csv_cell(
        bad_files["grievance_category_master.csv"],
        "category_id",
        "C017",
        "policy_note",
        "SECRET-CITIZEN-TEXT-DO-NOT-ECHO",
    )
    lines = bad_master.decode("utf-8-sig").splitlines()
    header = next(csv.reader([lines[0]]))
    rows = list(csv.DictReader(io.StringIO(bad_master.decode("utf-8-sig"))))
    for row in rows:
        if row["category_id"] == "C017":
            row["auto_resolution_allowed"] = "True"
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=header, lineterminator="\r\n")
    writer.writeheader()
    writer.writerows(rows)
    bad_files["grievance_category_master.csv"] = b"\xef\xbb\xbf" + buffer.getvalue().encode("utf-8")
    files = [
        (
            file_name.removesuffix(".csv"),
            (file_name, bad_files[file_name], "text/csv"),
        )
        for file_name in (
            "department_directory.csv",
            "grievance_category_master.csv",
            "local_rules.csv",
            "fields.csv",
        )
    ]
    response = await client.post(
        "/v1/admin/policy/apply",
        data={"version": "3"},
        files=files,
        headers=auth(ADMIN, str(uuid.uuid4())),
    )
    assert response.status_code == 422
    body = response.json()
    assert set(body) == {"code", "detail", "errors"}
    assert body["code"] == "VALIDATION_ERROR"
    assert body["errors"]
    assert body["errors"][0]["code"] == "unsafe_closure"
    assert body["errors"][0]["file"] == "grievance_category_master.csv"
    assert body["errors"][0]["row"] == 18
    assert "SECRET-CITIZEN-TEXT" not in response.text
    active = await active_version(session)
    assert active is not None and active.policy_version_id == v2.policy_version_id

    # policy_cases.csv and unknown files are rejected.
    with_policy_cases = await apply_http(
        client,
        "V3",
        version=3,
        extra_files=[("policy_cases", ("policy_cases.csv", b"category_id,taluka\n", "text/csv"))],
    )
    assert with_policy_cases.status_code == 422
    assert any(
        error["code"] == "unknown_file" and error["file"] == "policy_cases.csv"
        for error in with_policy_cases.json()["errors"]
    )
    unknown = await apply_http(
        client,
        "V3",
        version=3,
        extra_files=[("surprise", ("surprise.csv", b"a,b\n1,2\n", "text/csv"))],
    )
    assert unknown.status_code == 422
    assert any(error["code"] == "unknown_file" for error in unknown.json()["errors"])

    # Version log is admin-only, newest first, and detail includes errors/snapshot summary.
    assert (await client.get("/v1/admin/policy/versions", headers=auth(OFFICER))).status_code == 403
    log = await client.get("/v1/admin/policy/versions", headers=auth(ADMIN_STALE))
    assert log.status_code == 200
    rows = log.json()
    assert rows[0]["id"] != rows[-1]["id"]
    rejected_rows = [row for row in rows if row["status"] == "rejected"]
    assert rejected_rows and rejected_rows[0]["error_count"] >= 1
    rejected_id = rejected_rows[0]["id"]
    detail = await client.get(f"/v1/admin/policy/versions/{rejected_id}", headers=auth(ADMIN_STALE))
    assert detail.status_code == 200
    detail_body = detail.json()
    assert detail_body["errors_json"]
    assert detail_body["snapshot"] == {
        "departments": 0,
        "categories": 0,
        "local_rules": 0,
        "fields": 0,
    }
    active_detail = await client.get(
        f"/v1/admin/policy/versions/{v2.policy_version_id}", headers=auth(ADMIN_STALE)
    )
    assert active_detail.status_code == 200
    assert active_detail.json()["snapshot"] == {
        "departments": 28,
        "categories": 40,
        "local_rules": 160,
        "fields": 4,
    }
    missing = await client.get(
        "/v1/admin/policy/versions/does-not-exist", headers=auth(ADMIN_STALE)
    )
    assert missing.status_code == 404


async def test_reference_fallback_without_active_snapshot(api_client: Any) -> None:
    client, session, _, _ = api_client
    async with session.begin_nested():
        pass
    session.add(Department(department_id="TD-D1", name="Test"))
    await session.flush()
    session.add(
        Category(
            category_id="TD-C1",
            category="Roads",
            subcategory=None,
            responsible_department_id="TD-D1",
            sla_days=5,
            sensitive=0,
            identity_hiding=0,
            auto_resolution_allowed=1,
        )
    )
    await session.commit()
    response = await client.get("/v1/reference/categories")
    assert response.status_code == 200
    items = response.json()
    assert {
        "category_id": "TD-C1",
        "category": "Roads",
        "subcategory": None,
    } in items
    assert all(set(item) == {"category_id", "category", "subcategory"} for item in items)


async def test_seed_builds_v1_and_reuses_it(db: AsyncSession, auth_settings: Settings) -> None:
    cipher = FieldCipher.from_settings(auth_settings)
    report = await seed_demo(
        db,
        datasets_dir=DATASETS,
        cipher=cipher,
        settings=auth_settings,
        now=datetime(2026, 12, 29, 12, 0, tzinfo=UTC),
    )
    assert report.departments_ok == 20
    assert report.categories_ok == 30
    versions = list(
        await db.scalars(select(PolicyVersion).where(PolicyVersion.status != "rejected"))
    )
    assert len(versions) == 1
    active = versions[0]
    assert active.version == 1
    assert active.activated_by == "system:seed"
    assert active.activated_at is not None
    assert await count_snapshot_rows(db, active.policy_version_id) == 50
    categories = list(
        await db.scalars(
            select(PolicyCategory).where(
                PolicyCategory.policy_version_id == active.policy_version_id
            )
        )
    )
    assert len(categories) == 30
    assert all(category.required_fields == [] for category in categories)
    assert all(category.evidence_mode is None for category in categories)
    assert all(category.escalation_hours is None for category in categories)
    assert (
        int(
            await db.scalar(
                select(func.count())
                .select_from(PolicyField)
                .where(PolicyField.policy_version_id == active.policy_version_id)
            )
            or 0
        )
        == 0
    )
    assert (
        int(
            await db.scalar(
                select(func.count())
                .select_from(PolicyLocalRule)
                .where(PolicyLocalRule.policy_version_id == active.policy_version_id)
            )
            or 0
        )
        == 0
    )

    await seed_demo(
        db,
        datasets_dir=DATASETS,
        cipher=cipher,
        settings=auth_settings,
        now=datetime(2026, 12, 29, 12, 0, tzinfo=UTC),
    )
    versions_after = list(
        await db.scalars(select(PolicyVersion).where(PolicyVersion.status != "rejected"))
    )
    assert [row.policy_version_id for row in versions_after] == [active.policy_version_id]


async def test_empty_optional_tables_reference_and_field_answer_tables_exist(
    db: AsyncSession,
) -> None:
    # Guard that the additive tables are queryable even before any snapshot is used.
    assert await db.scalar(select(func.count()).select_from(InformationRequest)) == 0
    assert await db.scalar(select(func.count()).select_from(FieldAnswer)) == 0
    assert await db.scalar(text("SELECT 1")) == 1


# --- Slice 1B: open cases, fields and new intake ---


async def _make_complaint(
    db: AsyncSession,
    *,
    policy_version_id: str,
    category_id: str = "C001",
    taluka: str = "Nanded",
    status: str = "submitted",
    filed_at: datetime | None = None,
    department_id: str = "D001",
    sensitive: int = 0,
    identity_hidden: int = 0,
    old_sla_days: int = 5,
    with_promises: bool = True,
    with_work_order: bool = True,
) -> Complaint:
    complaint_id = new_ulid()
    filed = filed_at or (datetime.now(UTC) - timedelta(days=1))
    complaint = Complaint(
        complaint_id=complaint_id,
        public_id=f"GRV-{uuid.uuid4().hex[:10].upper()}",
        language="en",
        input_mode="text",
        text_original_enc=b"x",
        text_key_id="v1",
        text_masked="masked",
        category_id=category_id,
        department_id=department_id,
        taluka=taluka,
        locality="Ward 1",
        sensitive=sensitive,
        identity_hidden=identity_hidden,
        status=status,
        status_changed_at=filed,
        filed_at=filed,
        sla_due_at=filed + timedelta(days=old_sla_days),
        policy_version_id=policy_version_id,
        data_origin="synthetic_demo",
    )
    db.add(complaint)
    await db.flush()
    if with_promises:
        await create_promises(
            db,
            complaint_id=complaint_id,
            language="en",
            filed_at=filed,
            sla_days=old_sla_days,
        )
    if with_work_order:
        db.add(
            WorkOrder(
                id=new_ulid(),
                complaint_id=complaint_id,
                department_id=department_id,
                status="ready",
                policy_version_id=policy_version_id,
            )
        )
    await db.flush()
    return complaint


async def _events(db: AsyncSession, complaint_id: str) -> list[ComplaintEvent]:
    return list(
        await db.scalars(
            select(ComplaintEvent)
            .where(ComplaintEvent.complaint_id == complaint_id)
            .order_by(ComplaintEvent.event_id)
        )
    )


async def _info_requests(db: AsyncSession, complaint_id: str) -> list[InformationRequest]:
    return list(
        await db.scalars(
            select(InformationRequest)
            .where(InformationRequest.complaint_id == complaint_id)
            .order_by(InformationRequest.created_at, InformationRequest.request_id)
        )
    )


async def _promises(db: AsyncSession, complaint_id: str) -> list[Promise]:
    return list(
        await db.scalars(
            select(Promise).where(Promise.complaint_id == complaint_id).order_by(Promise.seq)
        )
    )


async def _work_orders(db: AsyncSession, complaint_id: str) -> list[WorkOrder]:
    return list(
        await db.scalars(
            select(WorkOrder)
            .where(WorkOrder.complaint_id == complaint_id)
            .order_by(WorkOrder.created_at, WorkOrder.id)
        )
    )


async def test_field_validation_rules_exact() -> None:
    text = FieldDefinition("landmark", "p", "text", None)
    assert validate_field_value(text, "Main square")
    assert not validate_field_value(text, "   ")
    assert not validate_field_value(text, 3)
    assert not validate_field_value(text, None)

    integer = FieldDefinition("affected_sites", "p", "integer", "1..500")
    assert validate_field_value(integer, 1)
    assert validate_field_value(integer, 500)
    assert not validate_field_value(integer, 0)
    assert not validate_field_value(integer, 501)
    assert not validate_field_value(integer, 1.0)
    assert not validate_field_value(integer, True)
    assert not validate_field_value(integer, "12")

    boolean = FieldDefinition("recurring", "p", "boolean", None)
    assert validate_field_value(boolean, True)
    assert validate_field_value(boolean, False)
    assert not validate_field_value(boolean, 1)
    assert not validate_field_value(boolean, "true")

    enum = FieldDefinition("impact", "p", "enum", "single|street|area|district")
    assert validate_field_value(enum, "district")
    assert not validate_field_value(enum, " district")
    assert not validate_field_value(enum, "other")


async def test_v2_activation_on_open_c001_case_and_replay(
    db: AsyncSession, auth_settings: Settings
) -> None:
    cipher = FieldCipher.from_settings(auth_settings)
    v1 = await apply_snapshot(db, v1_snapshot(), activated_by="system:test")
    filed_at = datetime.now(UTC) - timedelta(days=1)
    complaint = await _make_complaint(
        db,
        policy_version_id=v1.policy_version_id,
        filed_at=filed_at,
        status="submitted",
    )
    complaint_id = complaint.complaint_id
    public_id = complaint.public_id
    old_promises = await _promises(db, complaint.complaint_id)
    old_resolution = next(p for p in old_promises if p.kind == "resolution")
    old_text, old_due = old_resolution.text, old_resolution.due_at
    old_order_id = (await _work_orders(db, complaint.complaint_id))[0].id

    v2 = await apply_snapshot(db, snapshot_for("V2"), activated_by="system:test")
    assert v2.status == "active"
    assert v2.re_evaluated == 1

    await db.refresh(complaint)
    assert complaint.complaint_id == complaint_id
    assert complaint.public_id == public_id
    assert complaint.filed_at == filed_at
    assert complaint.policy_version_id == v2.policy_version_id
    assert complaint.department_id == "D021"
    assert complaint.sla_due_at == filed_at + timedelta(days=4)
    assert complaint.status == "submitted"

    promises = await _promises(db, complaint.complaint_id)
    assert ledger_is_intact(promises)
    resolutions = [p for p in promises if p.kind == "resolution"]
    assert len(resolutions) == 2
    assert resolutions[0].promise_id == old_resolution.promise_id
    assert resolutions[0].text == old_text
    assert resolutions[0].due_at == old_due
    assert resolutions[0].status == "superseded"
    assert resolutions[0].reason == "policy_change"
    assert resolutions[1].status == "pending"
    assert resolutions[1].due_at == filed_at + timedelta(days=4)
    assert resolutions[1].reason == "policy_change"

    orders = await _work_orders(db, complaint.complaint_id)
    assert len(orders) == 2
    old_order = next(o for o in orders if o.id == old_order_id)
    new_order = next(o for o in orders if o.id != old_order_id)
    assert old_order.status == "superseded"
    assert new_order.status == "ready"
    assert new_order.department_id == "D021"
    assert new_order.policy_version_id == v2.policy_version_id

    requests = await _info_requests(db, complaint.complaint_id)
    assert len(requests) == 1
    assert requests[0].field_ids == ["landmark"]
    assert requests[0].reason == "missing_required"
    assert requests[0].status == "open"
    assert requests[0].policy_version_id == v2.policy_version_id
    notifications = list(
        await db.scalars(select(Outbox).where(Outbox.topic == "notification.information_request"))
    )
    assert any(n.payload.get("complaint_id") == complaint.complaint_id for n in notifications)

    events = await _events(db, complaint.complaint_id)
    assert sum(e.action == "policy_re_evaluated" for e in events) == 1
    audit = next(e for e in events if e.action == "policy_re_evaluated")
    assert audit.reason == "policy_change"
    assert audit.detail_json is not None
    assert audit.detail_json["missing_fields"] == ["landmark"]

    # Replay is idempotent: same version row, no duplicate rows or events.
    replay = await apply_snapshot(db, snapshot_for("V2"), activated_by="system:test")
    assert replay.policy_version_id == v2.policy_version_id
    assert replay.re_evaluated == 1
    assert len(await _promises(db, complaint.complaint_id)) == len(promises)
    assert len(await _work_orders(db, complaint.complaint_id)) == 2
    assert len(await _info_requests(db, complaint.complaint_id)) == 1
    assert (
        sum(e.action == "policy_re_evaluated" for e in await _events(db, complaint.complaint_id))
        == 1
    )

    # The loop advances idempotently through a new policy version too.
    v3 = await apply_snapshot(db, snapshot_for("V3"), activated_by="system:test")
    assert v3.re_evaluated == 1
    await db.refresh(complaint)
    assert complaint.policy_version_id == v3.policy_version_id
    assert complaint.department_id == "D021"
    assert complaint.sla_due_at == filed_at + timedelta(days=2)
    requests = await _info_requests(db, complaint.complaint_id)
    v3_requests = [r for r in requests if r.policy_version_id == v3.policy_version_id]
    assert len(v3_requests) == 1
    assert v3_requests[0].field_ids == ["landmark", "access_blocked"]
    assert v3_requests[0].reason == "missing_required"
    assert len(await _work_orders(db, complaint.complaint_id)) == 2
    assert cipher is not None


async def test_overdue_case_is_immediately_overdue_with_reason(db: AsyncSession) -> None:
    v1 = await apply_snapshot(db, v1_snapshot(), activated_by="system:test")
    filed_at = datetime.now(UTC) - timedelta(days=20)
    complaint = await _make_complaint(db, policy_version_id=v1.policy_version_id, filed_at=filed_at)

    v2 = await apply_snapshot(db, snapshot_for("V2"), activated_by="system:test")
    assert v2.re_evaluated == 1
    await db.refresh(complaint)
    assert complaint.sla_due_at == filed_at + timedelta(days=4)
    assert complaint.status == "submitted"

    pending = [
        p
        for p in await _promises(db, complaint.complaint_id)
        if p.kind == "resolution" and p.status == "pending"
    ]
    assert len(pending) == 1
    assert pending[0].due_at == complaint.sla_due_at
    assert pending[0].reason == "policy_change_overdue"
    audit = next(
        e for e in await _events(db, complaint.complaint_id) if e.action == "policy_re_evaluated"
    )
    assert audit.reason == "policy_change_overdue"
    assert audit.detail_json is not None
    assert audit.detail_json["overdue"] is True
    assert audit.detail_json["overdue_reason"] == "policy_change"


async def test_department_unchanged_has_no_duplicate_work_order(db: AsyncSession) -> None:
    v1 = await apply_snapshot(db, v1_snapshot(), activated_by="system:test")
    filed_at = datetime.now(UTC) - timedelta(days=1)
    # V2 C001/Bhokar local rule keeps department D001.
    complaint = await _make_complaint(
        db,
        policy_version_id=v1.policy_version_id,
        taluka="Bhokar",
        filed_at=filed_at,
        department_id="D001",
    )
    order = (await _work_orders(db, complaint.complaint_id))[0]

    v2 = await apply_snapshot(db, snapshot_for("V2"), activated_by="system:test")
    assert v2.re_evaluated == 1
    await db.refresh(complaint)
    assert complaint.department_id == "D001"
    assert complaint.sla_due_at == filed_at + timedelta(days=3)
    orders = await _work_orders(db, complaint.complaint_id)
    assert len(orders) == 1
    assert orders[0].id == order.id
    assert orders[0].status == "ready"
    assert orders[0].policy_version_id == v1.policy_version_id


async def test_resolved_pending_confirmation_reevaluated_closed_rejected_untouched(
    db: AsyncSession,
) -> None:
    v1 = await apply_snapshot(db, v1_snapshot(), activated_by="system:test")
    filed_at = datetime.now(UTC) - timedelta(days=1)
    pending = await _make_complaint(
        db,
        policy_version_id=v1.policy_version_id,
        status="resolved_pending_confirmation",
        filed_at=filed_at,
    )
    closed = await _make_complaint(
        db, policy_version_id=v1.policy_version_id, status="closed", filed_at=filed_at
    )
    rejected = await _make_complaint(
        db, policy_version_id=v1.policy_version_id, status="rejected", filed_at=filed_at
    )

    v2 = await apply_snapshot(db, snapshot_for("V2"), activated_by="system:test")
    assert v2.re_evaluated == 1

    await db.refresh(pending)
    assert pending.status == "resolved_pending_confirmation"
    assert pending.policy_version_id == v2.policy_version_id
    assert pending.department_id == "D021"
    assert pending.sla_due_at == filed_at + timedelta(days=4)
    assert len(await _info_requests(db, pending.complaint_id)) == 1
    assert len(await _work_orders(db, pending.complaint_id)) == 2

    for untouched in (closed, rejected):
        await db.refresh(untouched)
        original_status = untouched.status
        assert original_status in ("closed", "rejected")
        assert untouched.policy_version_id == v1.policy_version_id
        assert untouched.department_id == "D001"
        assert untouched.sla_due_at == filed_at + timedelta(days=5)
        assert await _info_requests(db, untouched.complaint_id) == []
        assert len(await _work_orders(db, untouched.complaint_id)) == 1
        assert not any(
            e.action == "policy_re_evaluated" for e in await _events(db, untouched.complaint_id)
        )


async def test_v4_affected_sites_250_becomes_invalid_and_status_stays(
    db: AsyncSession, auth_settings: Settings
) -> None:
    cipher = FieldCipher.from_settings(auth_settings)
    await apply_snapshot(db, v1_snapshot(), activated_by="system:test")
    await apply_snapshot(db, snapshot_for("V2"), activated_by="system:test")
    v3 = await apply_snapshot(db, snapshot_for("V3"), activated_by="system:test")
    filed_at = datetime.now(UTC) - timedelta(days=1)
    complaint = await _make_complaint(
        db,
        policy_version_id=v3.policy_version_id,
        category_id="C002",
        status="in_progress",
        filed_at=filed_at,
        department_id="D001",
    )
    await store_field_answers(
        db,
        owner_type="complaint",
        owner_id=complaint.complaint_id,
        answers={"affected_sites": 250, "access_blocked": True},
        cipher=cipher,
    )

    v4 = await apply_snapshot(db, snapshot_for("V4"), activated_by="system:test", cipher=cipher)
    assert v4.re_evaluated == 1
    await db.refresh(complaint)
    assert complaint.status == "in_progress"
    requests = await _info_requests(db, complaint.complaint_id)
    v4_requests = [r for r in requests if r.policy_version_id == v4.policy_version_id]
    assert len(v4_requests) == 1
    assert "affected_sites" in v4_requests[0].field_ids
    assert "days_seen" in v4_requests[0].field_ids
    assert v4_requests[0].reason == "policy_change"
    audit = [
        e for e in await _events(db, complaint.complaint_id) if e.action == "policy_re_evaluated"
    ][-1]
    assert audit.detail_json is not None
    assert "affected_sites" in audit.detail_json["invalid_fields"]
    assert "days_seen" in audit.detail_json["missing_fields"]


async def test_impact_district_valid_under_v3_v4_invalid_under_v2(
    db: AsyncSession, auth_settings: Settings
) -> None:
    cipher = FieldCipher.from_settings(auth_settings)
    v1 = await apply_snapshot(db, v1_snapshot(), activated_by="system:test")
    filed_at = datetime.now(UTC) - timedelta(days=1)
    complaint = await _make_complaint(
        db,
        policy_version_id=v1.policy_version_id,
        category_id="C004",
        filed_at=filed_at,
        department_id="D002",
    )
    await store_field_answers(
        db,
        owner_type="complaint",
        owner_id=complaint.complaint_id,
        answers={"impact": "district", "affected_sites": 10},
        cipher=cipher,
    )

    v2 = await apply_snapshot(db, snapshot_for("V2"), activated_by="system:test", cipher=cipher)
    requests = await _info_requests(db, complaint.complaint_id)
    v2_request = next(r for r in requests if r.policy_version_id == v2.policy_version_id)
    assert v2_request.field_ids == ["impact"]
    assert v2_request.reason == "invalid_answer"

    v3 = await apply_snapshot(db, snapshot_for("V3"), activated_by="system:test", cipher=cipher)
    requests = await _info_requests(db, complaint.complaint_id)
    assert not any(r.policy_version_id == v3.policy_version_id for r in requests)

    v4 = await apply_snapshot(db, snapshot_for("V4"), activated_by="system:test", cipher=cipher)
    requests = await _info_requests(db, complaint.complaint_id)
    v4_requests = [r for r in requests if r.policy_version_id == v4.policy_version_id]
    assert len(v4_requests) == 1
    assert v4_requests[0].field_ids == ["landmark"]
    audit = [
        e for e in await _events(db, complaint.complaint_id) if e.action == "policy_re_evaluated"
    ][-1]
    assert audit.detail_json is not None
    assert audit.detail_json["invalid_fields"] == []


async def test_sensitivity_and_identity_never_lowered(db: AsyncSession) -> None:
    v1 = await apply_snapshot(db, v1_snapshot(), activated_by="system:test")
    filed_at = datetime.now(UTC) - timedelta(days=1)
    # C005 gains sensitive + identity_hiding in V2; flags ratchet up.
    c005 = await _make_complaint(
        db, policy_version_id=v1.policy_version_id, category_id="C005", filed_at=filed_at
    )
    # Manually protected C001 must keep both flags through V2..V4.
    protected = await _make_complaint(
        db,
        policy_version_id=v1.policy_version_id,
        category_id="C001",
        filed_at=filed_at,
        sensitive=1,
        identity_hidden=1,
    )
    # C014 gains identity hiding only in V2.
    c014 = await _make_complaint(
        db, policy_version_id=v1.policy_version_id, category_id="C014", filed_at=filed_at
    )

    await apply_snapshot(db, snapshot_for("V2"), activated_by="system:test")
    await db.refresh(c005)
    await db.refresh(protected)
    await db.refresh(c014)
    assert (c005.sensitive, c005.identity_hidden) == (1, 1)
    assert (protected.sensitive, protected.identity_hidden) == (1, 1)
    assert (c014.sensitive, c014.identity_hidden) == (0, 1)

    await apply_snapshot(db, snapshot_for("V3"), activated_by="system:test")
    await apply_snapshot(db, snapshot_for("V4"), activated_by="system:test")
    for row in (c005, protected, c014):
        await db.refresh(row)
    assert (c005.sensitive, c005.identity_hidden) == (1, 1)
    assert (protected.sensitive, protected.identity_hidden) == (1, 1)
    assert (c014.sensitive, c014.identity_hidden) == (0, 1)


async def test_intake_draft_answers_encrypted_and_active_version_fields(
    db: AsyncSession, auth_settings: Settings
) -> None:
    cipher = FieldCipher.from_settings(auth_settings)
    await apply_snapshot(db, v1_snapshot(), activated_by="system:test")
    v2 = await apply_snapshot(db, snapshot_for("V2"), activated_by="system:test")
    citizen_id = new_ulid()
    db.add(
        Citizen(
            citizen_id=citizen_id,
            phone_hash=citizen_id,
            phone_enc=b"x",
            phone_key_id="v1",
            phone_last4="0000",
        )
    )
    await db.flush()
    session, _ = await start_session(
        db, language="en", filed_for_other=False, citizen_id=citizen_id
    )
    await update_draft(
        db,
        session,
        DraftFields.model_validate(
            {
                "description": "Pothole on main road",
                "category_id": "C001",
                "taluka": "Nanded",
                "locality": "Ward 1",
                "answers": {"landmark": "Main square"},
            }
        ),
        cipher,
    )
    view = await build_draft_view(db, session, cipher)
    assert [f["field_id"] for f in view.required_fields] == ["landmark"]
    assert view.required_fields[0]["prompt"] == "Nearest public landmark"
    assert view.answers == {"landmark": "Main square"}
    assert view.missing_required == []
    assert view.invalid_fields == []
    assert view.next_question_key is None
    assert view.evidence_mode is None

    raw = await db.get(FieldAnswer, ("intake", session.session_id, "landmark"))
    assert raw is not None
    assert b"Main square" not in raw.value_enc
    assert "Main square" not in session.draft_json.__str__()
    assert "answers" not in session.draft_json
    decrypted = await load_field_answers(
        db, owner_type="intake", owner_id=session.session_id, cipher=cipher
    )
    assert decrypted == {"landmark": "Main square"}

    # Activating V3 updates the draft vocabulary immediately (no stale cache).
    v3 = await apply_snapshot(db, snapshot_for("V3"), activated_by="system:test")
    view = await build_draft_view(db, session, cipher)
    assert [f["field_id"] for f in view.required_fields] == ["landmark", "access_blocked"]
    assert view.missing_required == ["access_blocked"]
    assert view.next_question_key == "access_blocked"
    assert view.evidence_mode == "before_after"
    assert view.answers == {"landmark": "Main square"}
    assert v2.policy_version_id != v3.policy_version_id

    await update_draft(
        db, session, DraftFields.model_validate({"answers": {"access_blocked": "yes"}}), cipher
    )
    view = await build_draft_view(db, session, cipher)
    assert view.invalid_fields == ["access_blocked"]
    assert view.next_question_key == "access_blocked"


async def test_submit_validates_active_fields_encrypts_answers_and_sets_policy(
    db: AsyncSession, auth_settings: Settings
) -> None:
    cipher = FieldCipher.from_settings(auth_settings)
    await apply_snapshot(db, v1_snapshot(), activated_by="system:test")
    v2 = await apply_snapshot(db, snapshot_for("V2"), activated_by="system:test")

    citizen_id = new_ulid()
    db.add(
        Citizen(
            citizen_id=citizen_id,
            phone_hash=citizen_id,
            phone_enc=b"x",
            phone_key_id="v1",
            phone_last4="0000",
        )
    )
    officer_id = new_ulid()
    db.add(
        StaffUser(
            staff_id=officer_id,
            email_hash=officer_id,
            email_enc=b"x",
            email_key_id="v1",
            role="officer",
        )
    )
    await db.flush()
    db.add(StaffDepartment(staff_id=officer_id, department_id="D021"))
    await db.flush()

    session, _ = await start_session(
        db, language="en", filed_for_other=False, citizen_id=citizen_id
    )
    base = {
        "description": "Pothole on main road",
        "category_id": "C001",
        "taluka": "Nanded",
        "locality": "Ward 1",
    }
    await update_draft(db, session, DraftFields.model_validate(base), cipher)
    with pytest.raises(AppError) as missing:
        await submit_complaint(
            db,
            session.session_id,
            SubmitIn(),
            citizen_id=citizen_id,
            token=None,
            cipher=cipher,
        )
    assert missing.value.code is ErrorCode.VALIDATION_ERROR
    assert missing.value.extra == {
        "missing_fields": ["landmark"],
        "invalid_fields": [],
    }

    await update_draft(
        db, session, DraftFields.model_validate({"answers": {"landmark": "  "}}), cipher
    )
    with pytest.raises(AppError) as invalid:
        await submit_complaint(
            db,
            session.session_id,
            SubmitIn(),
            citizen_id=citizen_id,
            token=None,
            cipher=cipher,
        )
    assert invalid.value.code is ErrorCode.VALIDATION_ERROR
    assert invalid.value.extra == {
        "missing_fields": [],
        "invalid_fields": ["landmark"],
    }

    await update_draft(
        db,
        session,
        DraftFields.model_validate({"answers": {"landmark": "Main square"}}),
        cipher,
    )
    result = await submit_complaint(
        db,
        session.session_id,
        SubmitIn(),
        citizen_id=citizen_id,
        token=None,
        cipher=cipher,
    )
    complaint = await db.scalar(select(Complaint).where(Complaint.public_id == result.public_id))
    assert complaint is not None
    assert complaint.policy_version_id == v2.policy_version_id
    assert complaint.department_id == "D021"
    assert complaint.sla_due_at == complaint.filed_at + timedelta(days=4)
    assert complaint.status == "assigned"
    raw = await db.get(FieldAnswer, ("complaint", complaint.complaint_id, "landmark"))
    assert raw is not None and b"Main square" not in raw.value_enc
    stored = await load_field_answers(
        db, owner_type="complaint", owner_id=complaint.complaint_id, cipher=cipher
    )
    assert stored == {"landmark": "Main square"}
    assert len(await _work_orders(db, complaint.complaint_id)) == 1
    order = (await _work_orders(db, complaint.complaint_id))[0]
    assert order.policy_version_id == v2.policy_version_id
    assert order.department_id == "D021"


async def test_pure_snapshot_resolver_matches_db_contract() -> None:
    v2 = snapshot_for("V2")
    policy = effective_policy_from_snapshot(v2, "C001", "Nanded")
    assert policy.department_id == "D021"
    assert policy.sla_days == 4
    assert policy.required_fields == ("landmark",)
    bhokar = effective_policy_from_snapshot(v2, "C001", "Bhokar")
    assert bhokar.department_id == "D001"
    assert bhokar.sla_days == 3
    v4 = snapshot_for("V4")
    c001 = effective_policy_from_snapshot(v4, "C001", "Nanded")
    assert c001.escalation_hours == (12, 6)
    assert c001.evidence_mode == "before_after"


# --- Slice 1C: local policy batch checker ---


def _write_policy_dir(tmp_path: Path, name: str) -> Path:
    directory = tmp_path / name
    directory.mkdir(parents=True, exist_ok=True)
    for file_name, payload in version_files(name).items():
        (directory / file_name).write_bytes(payload)
    return directory


def _write_cases(path: Path, rows: Sequence[dict[str, str]]) -> Path:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "test_id",
                "state",
                "submitted_on",
                "category_id",
                "taluka",
                "locality",
                "complaint_text",
                "answers_json",
            ],
            lineterminator="\r\n",
        )
        writer.writeheader()
        writer.writerows(rows)
    return path


async def test_policy_check_handmade_csv_modes_and_sampling(tmp_path: Path) -> None:
    directory = _write_policy_dir(tmp_path, "V2")
    rows = [
        {
            "test_id": "N1",
            "state": "NEW",
            "submitted_on": "2026-12-29",
            "category_id": "C001",
            "taluka": "Ardhapur",
            "locality": "Malegaon",
            "complaint_text": "pothole",
            "answers_json": json.dumps({"landmark": "Bus stand"}),
        },
        {
            "test_id": "O1",
            "state": "OPEN",
            "submitted_on": "2026-12-20",
            "category_id": "C002",
            "taluka": "Biloli",
            "locality": "Ward 1",
            "complaint_text": "footpath",
            "answers_json": json.dumps({"affected_sites": 280}),
        },
        {
            "test_id": "N2",
            "state": "NEW",
            "submitted_on": "2026-12-29",
            "category_id": "C002",
            "taluka": "Biloli",
            "locality": "Ward 1",
            "complaint_text": "footpath",
            "answers_json": json.dumps({"affected_sites": 999}),
        },
        {
            "test_id": "O2",
            "state": "OPEN",
            "submitted_on": "2026-12-20",
            "category_id": "C003",
            "taluka": "Degloor",
            "locality": "Ward 1",
            "complaint_text": "water",
            "answers_json": "{}",
        },
        {
            "test_id": "N1",
            "state": "NEW",
            "submitted_on": "2026-12-29",
            "category_id": "C001",
            "taluka": "Ardhapur",
            "locality": "Malegaon",
            "complaint_text": "pothole duplicate",
            "answers_json": json.dumps({"landmark": "Bus stand"}),
        },
    ]
    cases = _write_cases(tmp_path / "cases.csv", rows)
    snapshot = load_snapshot_dir(directory)

    report = check_policy_cases(snapshot, cases, mode="both")
    assert (report.checked, report.new_checked, report.open_checked) == (5, 3, 2)
    assert [item.test_id for item in report.mismatches] == ["N2", "O2"]
    assert report.exit_code == 1
    rendered = report.render()
    n2_line = next(line for line in rendered.splitlines() if "MISMATCH N2 " in line)
    assert "department=D001" in n2_line
    assert "due=2027-01-04" in n2_line
    assert "require_review=false" in n2_line
    assert "identity_protection=false" in n2_line
    assert "evidence_mode=original" in n2_line
    assert "escalation=24|12" in n2_line
    assert "invalid=affected_sites" in n2_line
    o2_line = next(line for line in rendered.splitlines() if "MISMATCH O2 " in line)
    assert "missing=recurring" in o2_line
    assert "due=2026-12-21" in o2_line
    assert "Summary: checked=5 NEW=3 OPEN=2 mismatches=2" in rendered

    new_only = check_policy_cases(snapshot, cases, mode="NEW")
    assert (new_only.checked, new_only.new_checked, new_only.open_checked) == (3, 3, 0)
    assert [item.test_id for item in new_only.mismatches] == ["N2"]
    open_only = check_policy_cases(snapshot, cases, mode="open")
    assert (open_only.checked, open_only.new_checked, open_only.open_checked) == (2, 0, 2)
    assert [item.test_id for item in open_only.mismatches] == ["O2"]

    sampled_a = check_policy_cases(snapshot, cases, mode="both", sample=2, seed=7)
    sampled_b = check_policy_cases(snapshot, cases, mode="both", sample=2, seed=7)
    assert sampled_a.checked == 2
    assert sampled_a.render() == sampled_b.render()
    empty = check_policy_cases(snapshot, cases, mode="both", sample=0)
    assert empty.checked == 0 and empty.mismatches == ()
    assert empty.exit_code == 0

    valid_cases = _write_cases(tmp_path / "valid.csv", [rows[0], rows[1]])
    valid_report = check_policy_cases(snapshot, valid_cases, mode="both")
    assert valid_report.mismatches == ()
    assert valid_report.exit_code == 0
    assert "Summary: checked=2 NEW=1 OPEN=1 mismatches=0" in valid_report.render()


async def test_policy_check_supplied_samples_no_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for version in ("V2", "V3", "V4"):
        directory = POLICY_ROOT / version
        snapshot = load_snapshot_dir(directory)
        report = check_policy_cases(
            snapshot,
            directory / "policy_cases.csv",
            mode="both",
            sample=50,
            seed=11,
        )
        assert report.checked == 50
        assert report.new_checked + report.open_checked == 50
        rendered = report.render()
        assert "Summary: checked=50 " in rendered
        for item in report.mismatches:
            line = item.line()
            for key in (
                "department=",
                "due=",
                "require_review=",
                "identity_protection=",
                "evidence_mode=",
                "escalation=",
                "missing=",
                "invalid=",
            ):
                assert key in line
        new_sample = check_policy_cases(
            snapshot, directory / "policy_cases.csv", mode="NEW", sample=10, seed=3
        )
        assert new_sample.checked == 10 and new_sample.open_checked == 0
        open_sample = check_policy_cases(
            snapshot, directory / "policy_cases.csv", mode="OPEN", sample=10, seed=3
        )
        assert open_sample.checked == 10 and open_sample.new_checked == 0

    # CLI dispatch must not initialise a DB engine.
    import app.cli as cli

    def forbidden_engine(*args: object, **kwargs: object) -> object:
        raise AssertionError("policy-check must not create a DB engine")

    monkeypatch.setattr(cli, "create_db_engine", forbidden_engine)
    directory = _write_policy_dir(tmp_path, "V2")
    rows = [
        {
            "test_id": "N2",
            "state": "NEW",
            "submitted_on": "2026-12-29",
            "category_id": "C002",
            "taluka": "Biloli",
            "locality": "Ward 1",
            "complaint_text": "footpath",
            "answers_json": json.dumps({"affected_sites": 999}),
        }
    ]
    cases = _write_cases(tmp_path / "bad.csv", rows)
    monkeypatch.setattr(
        "sys.argv",
        [
            "python -m app.cli",
            "policy-check",
            "--version-dir",
            str(directory),
            "--cases",
            str(cases),
            "--mode",
            "NEW",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "MISMATCH N2 " in captured.out
    assert "Summary: checked=1" in captured.out
