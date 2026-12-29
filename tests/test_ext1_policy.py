"""Ext1 Slice 1A: policy snapshots, validation, activation and reference switch."""

from __future__ import annotations

import asyncio
import csv
import io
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
    Department,
    FieldAnswer,
    InformationRequest,
    PolicyCategory,
    PolicyDepartment,
    PolicyField,
    PolicyLocalRule,
    PolicyVersion,
    StaffUser,
)
from app.domain.demo import seed_demo
from app.domain.policy import (
    apply_snapshot,
    content_hash,
    effective_policy,
    parse_snapshot,
    validate_snapshot,
)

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
