"""Phase 7 Slice F: admin reference CRUD and operational/admin endpoints."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api import admin_ops, admin_reference, reference
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    Category,
    Complaint,
    ComplaintEvent,
    Department,
    EvalCase,
    EvalResult,
    EvalRun,
    LLMUsage,
)
from app.domain.audit import append_event
from app.domain.eval import run_eval
from app.workers import tasks as worker_tasks

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(
        self,
        token: str,
        subject_id: str,
        role: str,
        *,
        step_up_at: datetime | None = None,
    ) -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type="citizen" if role == "citizen" else "staff",
            subject_id=subject_id,
            role=role,
            department_ids=(),
            remember=False,
            device_hash=None,
            step_up_at=step_up_at,
            transport="bearer",
        )

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token not in self.principals:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principals[token]


class FakeLimiter:
    async def hit(self, rules: object) -> SimpleNamespace:
        return SimpleNamespace(raise_if_blocked=lambda: None, headers=lambda: {})


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def db_factory(migrated_url: str) -> AsyncIterator[Sessions]:
    engine = create_async_engine(migrated_url)
    async with engine.connect() as connection:
        transaction = await connection.begin()
        factory = async_sessionmaker(
            bind=connection,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        )
        yield factory
        await transaction.rollback()
    await engine.dispose()


@pytest_asyncio.fixture
async def client(
    db_factory: Sessions,
    auth_settings: Settings,
) -> AsyncIterator[tuple[AsyncClient, FakeSessions]]:
    sessions = FakeSessions()
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(admin_reference.router)
    app.include_router(admin_ops.router)
    app.include_router(reference.router)
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=FakeLimiter(),  # type: ignore[arg-type]
        settings=auth_settings,
    )

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with db_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http, sessions


@pytest.fixture
def cache_invalidations(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    calls: list[str | None] = []

    async def fake_invalidate(cache: Any, *, old_version_id: str | None = None) -> None:
        calls.append(old_version_id)

    monkeypatch.setattr(admin_reference, "invalidate_reference_cache", fake_invalidate)
    monkeypatch.setattr(admin_ops, "invalidate_reference_cache", fake_invalidate)
    return calls


DEPARTMENT = {
    "department_id": "D-WATER",
    "name": "Water Board",
    "jurisdiction_type": "municipal",
    "contact_channel": "webhook",
    "webhook_id": "hook-1",
    "active": True,
    "service_scope": "water",
    "contact_email_demo": "demo@example.org",
}

CATEGORY = {
    "category_id": "C-WATER",
    "category": "Water Supply",
    "subcategory": "No water",
    "responsible_department_id": "D-WATER",
    "default_assignee": "Duty Desk",
    "sla_days": 3,
    "sensitive": False,
    "identity_hiding": False,
    "priority": "High",
    "auto_resolution_allowed": True,
}


async def audit_rows(factory: Sessions, action: str) -> list[ComplaintEvent]:
    async with factory() as session:
        rows = await session.scalars(
            select(ComplaintEvent)
            .where(ComplaintEvent.action == action)
            .order_by(ComplaintEvent.event_id)
        )
        return list(rows)


async def test_permissions_and_step_up(
    client: tuple[AsyncClient, FakeSessions],
    db_factory: Sessions,
) -> None:
    http, sessions = client
    sessions.add("officer", "O1", "officer", step_up_at=datetime.now(UTC))
    sessions.add("citizen", "C1", "citizen")
    sessions.add("no_step", "A1", "admin", step_up_at=None)
    sessions.add("stale", "A2", "admin", step_up_at=datetime.now(UTC) - timedelta(minutes=11))
    sessions.add("admin", "A3", "admin", step_up_at=datetime.now(UTC))

    for token in ("officer", "citizen"):
        assert (await http.get("/v1/admin/departments", headers=bearer(token))).status_code == 403
        assert (await http.get("/v1/admin/categories", headers=bearer(token))).status_code == 403
        assert (await http.get("/v1/admin/usage", headers=bearer(token))).status_code == 403
        assert (await http.get("/v1/admin/equity", headers=bearer(token))).status_code == 403
        assert (await http.get("/v1/admin/eval/runs", headers=bearer(token))).status_code == 403
        assert (
            await http.post(
                "/v1/admin/cache/purge",
                json={"target": "all"},
                headers=bearer(token),
            )
        ).status_code == 403

    for token in ("no_step", "stale"):
        response = await http.put("/v1/admin/departments", json=DEPARTMENT, headers=bearer(token))
        assert response.status_code == 403
        assert response.json()["code"] == "FORBIDDEN"
        response = await http.put("/v1/admin/categories", json=CATEGORY, headers=bearer(token))
        assert response.status_code == 403
        response = await http.post(
            "/v1/admin/cache/purge", json={"target": "all"}, headers=bearer(token)
        )
        assert response.status_code == 403
        assert (await http.get("/v1/admin/departments", headers=bearer(token))).status_code == 200

    created = await http.put("/v1/admin/departments", json=DEPARTMENT, headers=bearer("admin"))
    assert created.status_code == 200
    async with db_factory() as session:
        assert await session.get(Department, "D-WATER") is not None


async def test_reference_crud_validation_audit_and_public_fallback(
    client: tuple[AsyncClient, FakeSessions],
    db_factory: Sessions,
    cache_invalidations: list[str | None],
) -> None:
    http, sessions = client
    sessions.add("admin", "A1", "admin", step_up_at=datetime.now(UTC))
    headers = bearer("admin")

    assert (await http.get("/v1/admin/departments", headers=headers)).json() == []
    assert (await http.get("/v1/admin/categories", headers=headers)).json() == []

    # Validation errors are safe problem details and do not write anything.
    bad_extra = await http.put(
        "/v1/admin/departments",
        json={**DEPARTMENT, "unknown": "x"},
        headers=headers,
    )
    assert bad_extra.status_code == 422
    assert bad_extra.json()["code"] == "VALIDATION_ERROR"

    bad_sla = await http.put(
        "/v1/admin/categories",
        json={**CATEGORY, "sla_days": 0},
        headers=headers,
    )
    assert bad_sla.status_code == 422

    duplicate = await http.put(
        "/v1/admin/departments",
        json=[DEPARTMENT, DEPARTMENT],
        headers=headers,
    )
    assert duplicate.status_code == 422
    assert duplicate.json()["code"] == "VALIDATION_ERROR"

    empty = await http.put("/v1/admin/departments", json=[], headers=headers)
    assert empty.status_code == 422

    unknown_dept = await http.put("/v1/admin/categories", json=CATEGORY, headers=headers)
    assert unknown_dept.status_code == 422
    assert "responsible_department_id" in unknown_dept.json()["detail"]

    # Single create.
    dep_response = await http.put("/v1/admin/departments", json=DEPARTMENT, headers=headers)
    assert dep_response.status_code == 200
    dep_body = dep_response.json()
    assert dep_body["department_id"] == "D-WATER"
    assert dep_body["name"] == "Water Board"
    assert dep_body["contact_email_demo"] == "demo@example.org"

    # Sensitive categories may not allow auto resolution.
    unsafe = await http.put(
        "/v1/admin/categories",
        json={**CATEGORY, "sensitive": True, "auto_resolution_allowed": True},
        headers=headers,
    )
    assert unsafe.status_code == 422
    assert unsafe.json()["code"] == "VALIDATION_ERROR"

    # Batch create/upsert via {"items": ...} and update the department.
    cat_response = await http.put(
        "/v1/admin/categories",
        json={
            "items": [
                CATEGORY,
                {
                    **CATEGORY,
                    "category_id": "C-ROAD",
                    "category": "Road Repair",
                    "sensitive": True,
                    "auto_resolution_allowed": False,
                },
            ]
        },
        headers=headers,
    )
    assert cat_response.status_code == 200
    cat_body = cat_response.json()
    assert cat_body["created"] == 2 and cat_body["updated"] == 0
    assert [item["category_id"] for item in cat_body["items"]] == ["C-WATER", "C-ROAD"]
    assert cat_body["items"][0]["priority"] == "high"

    update_response = await http.put(
        "/v1/admin/departments",
        json={"items": [{**DEPARTMENT, "name": "Water Department"}]},
        headers=headers,
    )
    assert update_response.status_code == 200
    assert update_response.json()["created"] == 0
    assert update_response.json()["updated"] == 1
    assert update_response.json()["items"][0]["name"] == "Water Department"

    # Lists reflect the edits and use the public reference fallback unchanged.
    listed = await http.get("/v1/admin/categories", headers=headers)
    assert listed.status_code == 200
    assert {item["category_id"] for item in listed.json()} == {"C-WATER", "C-ROAD"}
    public = await http.get("/v1/reference/categories")
    assert public.status_code == 200
    assert {item["category_id"] for item in public.json()} == {"C-WATER", "C-ROAD"}
    assert set(public.json()[0]) == {"category_id", "category", "subcategory"}

    # Cache invalidated after both writes.
    assert len(cache_invalidations) == 3

    dep_audits = await audit_rows(db_factory, "departments_updated")
    assert len(dep_audits) == 2
    assert dep_audits[0].actor_id == "A1"
    assert dep_audits[0].detail_json == {
        "created": 1,
        "updated": 0,
        "department_ids": ["D-WATER"],
    }
    assert dep_audits[1].detail_json == {
        "created": 0,
        "updated": 1,
        "department_ids": ["D-WATER"],
    }
    cat_audits = await audit_rows(db_factory, "categories_updated")
    assert len(cat_audits) == 1
    assert cat_audits[0].detail_json == {
        "created": 2,
        "updated": 0,
        "category_ids": ["C-WATER", "C-ROAD"],
    }
    # Audit detail carries IDs/counts only, never names or contact data.
    assert "Water" not in str(cat_audits[0].detail_json)
    assert "demo@example.org" not in str(dep_audits[0].detail_json)


async def test_cache_purge_targets_audit_and_safe_failure(
    client: tuple[AsyncClient, FakeSessions],
    db_factory: Sessions,
    cache_invalidations: list[str | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, sessions = client
    sessions.add("admin", "A1", "admin", step_up_at=datetime.now(UTC))
    headers = bearer("admin")
    calls: list[tuple[str, ...] | None] = []
    monkeypatch.setattr(admin_ops, "_cache_client", lambda request: object())

    async def fake_purge(settings: Settings, *, patterns: Any = None) -> int:
        calls.append(tuple(patterns) if patterns is not None else None)
        return 4

    monkeypatch.setattr(admin_ops, "purge_search_caches", fake_purge)

    response = await http.post(
        "/v1/admin/cache/purge", json={"target": "semantic"}, headers=headers
    )
    assert response.status_code == 200
    assert response.json() == {"target": "semantic", "deleted": 4, "purged": 4, "count": 4}
    assert calls[-1] == ("cc:semantic:*",)

    response = await http.post(
        "/v1/admin/cache/purge", json={"scope": "retrieval"}, headers=headers
    )
    assert response.status_code == 200
    assert calls[-1] == ("cc:retrieval:*",)

    response = await http.post("/v1/admin/cache/purge", headers=headers)
    assert response.status_code == 200
    assert response.json()["target"] == "all"
    assert calls[-1] is None

    invalid = await http.post("/v1/admin/cache/purge", params={"scope": "bogus"}, headers=headers)
    assert invalid.status_code == 422
    assert invalid.json()["code"] == "VALIDATION_ERROR"

    async def failing_purge(settings: Settings, *, patterns: Any = None) -> int:
        raise ConnectionError("redis://secret@cache:6379 password=topsecret")

    monkeypatch.setattr(admin_ops, "purge_search_caches", failing_purge)
    failed = await http.post("/v1/admin/cache/purge", json={"target": "all"}, headers=headers)
    assert failed.status_code == 200
    assert failed.json()["deleted"] == 0
    assert "secret" not in failed.text
    assert "redis://" not in failed.text

    audits = await audit_rows(db_factory, "cache_purged")
    assert len(audits) == 4
    assert audits[0].detail_json == {"target": "semantic", "deleted": 4}
    assert all("secret" not in str(row.detail_json) for row in audits)
    assert len(cache_invalidations) == 4


async def test_usage_aggregates_without_actor_or_prompt_data(
    client: tuple[AsyncClient, FakeSessions],
    db_factory: Sessions,
) -> None:
    http, sessions = client
    sessions.add("admin", "A1", "admin")
    now = datetime.now(UTC)
    async with db_factory() as session:
        session.add_all(
            [
                LLMUsage(
                    id="u1",
                    route="understand",
                    model="model-a",
                    provider="provider-p1",
                    actor_id="SECRET-ACTOR-1",
                    actor_role="citizen",
                    tokens_in=100,
                    tokens_out=50,
                    tokens_cached=10,
                    latency_ms=20,
                    cost_estimate=0.25,
                    created_at=now,
                ),
                LLMUsage(
                    id="u2",
                    route="understand",
                    model="model-b",
                    provider="provider-p1",
                    actor_id="SECRET-ACTOR-2",
                    actor_role="staff",
                    tokens_in=200,
                    tokens_out=60,
                    tokens_cached=5,
                    latency_ms=30,
                    cost_estimate=0.5,
                    created_at=now,
                ),
                LLMUsage(
                    id="u3",
                    route="classify",
                    model="model-a",
                    provider="provider-p2",
                    actor_id="SECRET-ACTOR-3",
                    actor_role="staff",
                    tokens_in=30,
                    tokens_out=20,
                    tokens_cached=0,
                    latency_ms=10,
                    cost_estimate=0.1,
                    created_at=now,
                ),
                # Outside the requested one-day window.
                LLMUsage(
                    id="old",
                    route="understand",
                    model="model-a",
                    provider="provider-p1",
                    actor_role="citizen",
                    tokens_in=9999,
                    tokens_out=9999,
                    cost_estimate=99.0,
                    created_at=now - timedelta(days=5),
                ),
            ]
        )
        await session.commit()

    response = await http.get("/v1/admin/usage", params={"days": 1}, headers=bearer("admin"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["period_days"] == 1
    assert body["calls"] == 3
    assert body["tokens_in"] == 330
    assert body["tokens_out"] == 130
    assert body["tokens_cached"] == 15
    assert body["tokens_total"] == 460
    assert body["cost_estimate"] == pytest.approx(0.85)
    assert body["budget_mode"] == "normal"
    assert body["budget"]["mode"] == "normal"
    assert body["budget"]["global_token_cap"] > 0

    by_route = {item["route"]: item for item in body["by_route"]}
    assert set(by_route) == {"understand", "classify"}
    assert by_route["understand"]["calls"] == 2
    assert by_route["understand"]["tokens_in"] == 300
    assert by_route["understand"]["tokens_out"] == 110
    assert by_route["understand"]["tokens_total"] == 410
    assert by_route["understand"]["cost_estimate"] == pytest.approx(0.75)
    assert by_route["classify"]["tokens_total"] == 50

    by_model = {item["model"]: item for item in body["by_model"]}
    assert set(by_model) == {"model-a", "model-b"}
    assert by_model["model-a"]["calls"] == 2
    assert by_model["model-a"]["tokens_total"] == 200
    assert by_model["model-a"]["cost_estimate"] == pytest.approx(0.35)
    assert by_model["model-b"]["tokens_total"] == 260

    by_role = {item["actor_role"]: item for item in body["by_role"]}
    assert set(by_role) == {"staff", "citizen"}
    assert by_role["staff"]["calls"] == 2
    assert by_role["staff"]["tokens_total"] == 310
    assert by_role["staff"]["cost_estimate"] == pytest.approx(0.6)
    assert by_role["citizen"]["tokens_total"] == 150

    for secret in ("SECRET-ACTOR", "prompt", "message", "complaint"):
        assert secret not in response.text
    invalid = await http.get("/v1/admin/usage", params={"days": 0}, headers=bearer("admin"))
    assert invalid.status_code == 422


async def test_equity_aggregates_by_language_mode_and_locality(
    client: tuple[AsyncClient, FakeSessions],
    db_factory: Sessions,
) -> None:
    http, sessions = client
    sessions.add("admin", "A1", "admin")
    t0 = NOW
    async with db_factory() as session:

        def complaint(
            cid: str,
            *,
            language: str,
            mode: str,
            locality: str | None,
            status: str,
            resolved_at: datetime | None = None,
            text: str = "RAW-EQUITY-TEXT",
        ) -> Complaint:
            return Complaint(
                complaint_id=cid,
                public_id=f"GRV-{cid}",
                language=language,
                input_mode=mode,
                text_original_enc=b"sealed",
                text_key_id="v1",
                text_masked=text,
                locality=locality,
                status=status,
                filed_at=t0,
                resolved_at=resolved_at,
                closed_at=resolved_at if status == "closed" else None,
            )

        session.add_all(
            [
                complaint(
                    "c1",
                    language="en",
                    mode="text",
                    locality="North",
                    status="closed",
                    resolved_at=t0 + timedelta(hours=2),
                ),
                complaint(
                    "c2",
                    language="en",
                    mode="voice",
                    locality="North",
                    status="resolved_pending_confirmation",
                    resolved_at=t0 + timedelta(hours=4),
                ),
                complaint(
                    "c3",
                    language="mr",
                    mode="text",
                    locality="South",
                    status="in_progress",
                ),
                complaint(
                    "c4",
                    language="mr",
                    mode="voice",
                    locality=None,
                    status="closed",
                    resolved_at=t0 + timedelta(hours=6),
                ),
            ]
        )
        await session.flush()
        session.add(EvalRun(run_id="R1", started_at=t0, model=None, metrics_json="{}"))
        await session.flush()
        session.add_all(
            [
                EvalCase(
                    case_id="E1",
                    language="en",
                    text="RAW-CASE-TEXT-1",
                    expected_category_id=None,
                    expected_sensitive=0,
                    tag="basic",
                ),
                EvalCase(
                    case_id="E2",
                    language="en",
                    text="RAW-CASE-TEXT-2",
                    expected_category_id=None,
                    expected_sensitive=0,
                    tag="basic",
                ),
                EvalCase(
                    case_id="E3",
                    language="mr",
                    text="RAW-CASE-TEXT-3",
                    expected_category_id=None,
                    expected_sensitive=0,
                    tag="basic",
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                EvalResult(run_id="R1", case_id="E1", correct=1, predicted_sensitive=0),
                EvalResult(run_id="R1", case_id="E2", correct=0, predicted_sensitive=0),
                EvalResult(run_id="R1", case_id="E3", correct=1, predicted_sensitive=0),
            ]
        )
        await session.commit()

    response = await http.get("/v1/admin/equity", headers=bearer("admin"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total_complaints"] == 4
    assert body["resolved_complaints"] == 3
    assert body["resolution_rate"] == pytest.approx(0.75)

    by_language = {item["language"]: item for item in body["by_language"]}
    assert by_language["en"]["total"] == 2
    assert by_language["en"]["resolved"] == 2
    assert by_language["en"]["resolution_rate"] == 1.0
    assert by_language["en"]["avg_resolution_hours"] == pytest.approx(3.0)
    assert by_language["en"]["eval_cases"] == 2
    assert by_language["en"]["eval_correct"] == 1
    assert by_language["en"]["eval_accuracy"] == pytest.approx(0.5)
    assert by_language["mr"]["total"] == 2
    assert by_language["mr"]["resolved"] == 1
    assert by_language["mr"]["resolution_rate"] == pytest.approx(0.5)
    assert by_language["mr"]["eval_accuracy"] == pytest.approx(1.0)

    by_mode = {item["input_mode"]: item for item in body["by_input_mode"]}
    assert by_mode["text"]["total"] == 2
    assert by_mode["text"]["resolved"] == 1
    assert by_mode["text"]["avg_resolution_hours"] == pytest.approx(2.0)
    assert by_mode["voice"]["total"] == 2
    assert by_mode["voice"]["resolved"] == 2
    assert by_mode["voice"]["avg_resolution_hours"] == pytest.approx(5.0)

    by_locality = {item["locality"]: item for item in body["by_locality"]}
    assert by_locality["North"]["total"] == 2
    assert by_locality["North"]["avg_resolution_hours"] == pytest.approx(3.0)
    assert by_locality["South"]["resolved"] == 0
    assert by_locality[None]["total"] == 1
    assert by_locality[None]["avg_resolution_hours"] == pytest.approx(6.0)

    assert body["eval"]["cases"] == 3
    assert body["eval"]["correct"] == 2
    assert body["eval"]["accuracy"] == pytest.approx(2 / 3)
    for secret in ("RAW-EQUITY-TEXT", "RAW-CASE-TEXT", "GRV-"):
        assert secret not in response.text


async def test_eval_run_idempotency_execution_and_status(
    client: tuple[AsyncClient, FakeSessions],
    db_factory: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, sessions = client
    sessions.add("admin", "A1", "admin")
    sessions.add("officer", "O1", "officer")
    async with db_factory() as session:
        session.add(Department(department_id="D-EVAL", name="Eval Department"))
        await session.flush()
        session.add_all(
            [
                Category(
                    category_id="C-WATER",
                    category="Water Supply",
                    responsible_department_id="D-EVAL",
                    sla_days=3,
                    sensitive=0,
                    identity_hiding=0,
                    auto_resolution_allowed=1,
                ),
                Category(
                    category_id="C-ROAD",
                    category="Road Repair",
                    responsible_department_id="D-EVAL",
                    sla_days=3,
                    sensitive=1,
                    identity_hiding=1,
                    auto_resolution_allowed=0,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                EvalCase(
                    case_id="E1",
                    language="en",
                    text="water supply problem",
                    expected_category_id="C-WATER",
                    expected_sensitive=0,
                    tag="basic",
                ),
                EvalCase(
                    case_id="E2",
                    language="mr",
                    text="road repair needed",
                    expected_category_id="C-ROAD",
                    expected_sensitive=1,
                    tag="other",
                ),
            ]
        )
        await session.commit()

    enqueued: list[str] = []
    monkeypatch.setattr(worker_tasks, "enqueue_eval", enqueued.append)

    payload = {"tag": "basic", "limit": 10}
    idem_headers = {**bearer("admin"), "Idempotency-Key": "eval-key-1"}
    first = await http.post("/v1/admin/eval/runs", json=payload, headers=idem_headers)
    assert first.status_code == 202, first.text
    first_body = first.json()
    assert first_body["status"] == "queued"
    assert first_body["total_cases"] == 1
    assert first_body["completed_cases"] == 0
    assert first_body["results"] == []
    run_id = first_body["run_id"]
    assert enqueued == [run_id]

    # Same key and body replays the stored answer without enqueueing again.
    replay = await http.post("/v1/admin/eval/runs", json=payload, headers=idem_headers)
    assert replay.status_code == 202
    assert replay.json()["run_id"] == run_id
    assert enqueued == [run_id]

    # Same key with a different body conflicts.
    conflict = await http.post("/v1/admin/eval/runs", json={"tag": "other"}, headers=idem_headers)
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "CONFLICT"

    missing_key = await http.post("/v1/admin/eval/runs", json=payload, headers=bearer("admin"))
    assert missing_key.status_code == 422
    assert missing_key.json()["code"] == "VALIDATION_ERROR"

    invalid = await http.post(
        "/v1/admin/eval/runs",
        json={"tag": "not a valid tag!"},
        headers={**bearer("admin"), "Idempotency-Key": "eval-key-invalid"},
    )
    assert invalid.status_code == 422

    # The worker executes the run deterministically and stores only safe metrics/results.
    result = await run_eval(db_factory, run_id)
    assert result == {"run_id": run_id, "status": "completed", "evaluated": 1}

    fetched = await http.get(f"/v1/admin/eval/runs/{run_id}", headers=bearer("admin"))
    assert fetched.status_code == 200, fetched.text
    run_body = fetched.json()
    assert run_body["status"] == "completed"
    assert run_body["total_cases"] == 1
    assert run_body["completed_cases"] == 1
    assert run_body["metrics"]["accuracy"] == 1.0
    assert run_body["metrics"]["evaluated"] == 1
    assert run_body["metrics"]["sensitive_false_negative"] == 0
    assert len(run_body["results"]) == 1
    item = run_body["results"][0]
    assert item["case_id"] == "E1"
    assert item["predicted_category_id"] == "C-WATER"
    assert item["predicted_sensitive"] is False
    assert item["correct"] is True
    assert "water supply problem" not in fetched.text
    assert "road repair needed" not in fetched.text

    # Re-running is idempotent and does not add results or duplicate the audit event.
    again = await run_eval(db_factory, run_id)
    assert again["status"] == "completed"
    assert again["evaluated"] == 1
    async with db_factory() as session:
        result_count = await session.scalar(
            select(func.count(EvalResult.case_id)).where(EvalResult.run_id == run_id)
        )
    assert result_count == 1
    completed_events = [
        event
        for event in await audit_rows(db_factory, "eval_run_completed")
        if event.detail_json and event.detail_json.get("run_id") == run_id
    ]
    assert len(completed_events) == 1
    assert completed_events[0].actor_type == "system"
    assert completed_events[0].detail_json == {
        "run_id": run_id,
        "evaluated": 1,
        "correct": 1,
        "accuracy": 1.0,
    }

    created_events = [
        event
        for event in await audit_rows(db_factory, "eval_run_created")
        if event.detail_json and event.detail_json.get("run_id") == run_id
    ]
    assert created_events[0].detail_json == {"run_id": run_id, "total_cases": 1}

    listed = await http.get("/v1/admin/eval/runs", headers=bearer("admin"))
    assert listed.status_code == 200
    assert [entry["run_id"] for entry in listed.json()] == [run_id]
    assert "water supply problem" not in listed.text

    missing = await http.get("/v1/admin/eval/runs/NOPE", headers=bearer("admin"))
    assert missing.status_code == 404
    officer_list = await http.get("/v1/admin/eval/runs", headers=bearer("officer"))
    assert officer_list.status_code == 403
    officer_create = await http.post(
        "/v1/admin/eval/runs",
        json=payload,
        headers={**bearer("officer"), "Idempotency-Key": "eval-officer"},
    )
    assert officer_create.status_code == 403


async def test_trace_returns_masked_metadata_and_links_only(
    client: tuple[AsyncClient, FakeSessions],
    db_factory: Sessions,
) -> None:
    http, sessions = client
    sessions.add("admin", "A1", "admin")
    sessions.add("officer", "O1", "officer")
    complaint_id = new_ulid()
    public_id = "GRV-TRACE-1"
    trace_id = "trace-abc-123"
    async with db_factory() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id,
                language="en",
                input_mode="text",
                text_original_enc=b"RAW-ENCRYPTED-BYTES",
                text_key_id="v1",
                text_masked="RAW-COMPLAINT-BODY-123",
                status="in_progress",
                filed_at=NOW,
                status_changed_at=NOW,
            )
        )
        session.add(
            LLMUsage(
                id="u-trace",
                trace_id=trace_id,
                route="understand",
                model="model-a",
                provider="provider-p1",
                actor_id="SECRET-ACTOR-ID",
                actor_role="citizen",
                tokens_in=12,
                tokens_out=34,
                tokens_cached=1,
                latency_ms=55,
                cost_estimate=0.01,
                cache_status="miss",
                outcome="ok",
                prompt_version="prompt-v1",
                complaint_id=complaint_id,
                created_at=NOW,
            )
        )
        await session.flush()
        await append_event(
            session,
            complaint_id=complaint_id,
            actor_type="officer",
            actor_id="OFFICER-SECRET-ID",
            action="revealed",
            reason="RAW-REASON-9800000000",
            detail={
                "complaint_id": complaint_id,
                "text_hmac": "safe-text-hmac",
                "text": "RAW-DETAIL-TEXT",
                "email": "person@example.org",
                "phone": "9800000000",
                "sealed_text": "SEALED-TEXT",
                "token": "secret-token",
                "prompt": "RAW-PROMPT",
                "nested": {"secret": "hidden"},  # type: ignore[dict-item]
            },
            trace_id=trace_id,
        )
        await session.commit()

    response = await http.get(f"/v1/admin/traces/{trace_id}", headers=bearer("admin"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["trace_id"] == trace_id
    assert body["links"]["masked"] is True
    assert body["links"]["complaints"] == [{"complaint_id": complaint_id, "public_id": public_id}]
    assert len(body["usage"]) == 1
    usage = body["usage"][0]
    assert usage == {
        "usage_id": "u-trace",
        "route": "understand",
        "model": "model-a",
        "provider": "provider-p1",
        "actor_role": "citizen",
        "latency_ms": 55,
        "outcome": "ok",
        "cache_status": "miss",
        "prompt_version": "prompt-v1",
        "created_at": NOW.isoformat().replace("+00:00", "Z"),
    }
    assert len(body["events"]) == 1
    event = body["events"][0]
    assert event["action"] == "revealed"
    assert event["complaint_id"] == complaint_id
    assert event["detail"] == {
        "complaint_id": complaint_id,
        "text_hmac": "safe-text-hmac",
    }
    for secret in (
        "RAW-COMPLAINT-BODY-123",
        "RAW-ENCRYPTED-BYTES",
        "RAW-REASON",
        "RAW-DETAIL-TEXT",
        "RAW-PROMPT",
        "SEALED-TEXT",
        "person@example.org",
        "9800000000",
        "secret-token",
        "SECRET-ACTOR-ID",
        "OFFICER-SECRET-ID",
    ):
        assert secret not in response.text

    missing = await http.get("/v1/admin/traces/trace-missing", headers=bearer("admin"))
    assert missing.status_code == 404
    assert missing.json()["code"] == "NOT_FOUND"
    invalid = await http.get("/v1/admin/traces/bad%20trace", headers=bearer("admin"))
    assert invalid.status_code == 422
    officer = await http.get(f"/v1/admin/traces/{trace_id}", headers=bearer("officer"))
    assert officer.status_code == 403
