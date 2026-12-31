"""Phase 7 Slice A: duplicate clusters, cluster actions and autonomy dial."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import admin_autonomy, staff_clusters
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    Category,
    ClusterMember,
    Complaint,
    ComplaintCluster,
    ComplaintEvent,
    Department,
    PolicyAutonomy,
    PolicyCategory,
    PolicyVersion,
    ReviewItem,
)
from app.domain.assistant.tools.registry import (
    ToolContext,
    ToolErrorCode,
    execute_tool,
    reset_rate_limits,
)
from app.domain.assistant.tools.staff_tools import APPLY_CLUSTER_ACTION, GET_CLUSTER_SUMMARY

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(
        self,
        token: str,
        subject_id: str,
        role: str,
        department_ids: tuple[str, ...] = (),
        *,
        step_up: bool = False,
    ) -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type="staff",
            subject_id=subject_id,
            role=role,
            department_ids=department_ids,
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


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def headers_for(token: str, key: str | None = None) -> dict[str, str]:
    return {**bearer(token), "Idempotency-Key": key or new_ulid()}


@pytest.fixture(autouse=True)
async def _cleanup_cluster_rows(db: Sessions) -> AsyncIterator[None]:
    """Remove seeded reference/policy rows so shared migrated databases stay isolated."""
    yield
    async with db.begin() as session:
        await session.execute(
            text(
                "TRUNCATE policy_versions, categories, departments, complaints,"
                " complaint_events, complaint_clusters, cluster_members, review_items,"
                " automation_triggers CASCADE"
            )
        )


@pytest.fixture
def sessions() -> FakeSessions:
    return FakeSessions()


@pytest_asyncio.fixture
async def client(
    db: Sessions,
    auth_settings: Settings,
    sessions: FakeSessions,
) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(staff_clusters.router)
    app.include_router(admin_autonomy.router)
    app.state.auth = AuthServices(
        sessions=sessions,  # type: ignore[arg-type]
        otp=None,  # type: ignore[arg-type]
        limiter=FakeLimiter(),  # type: ignore[arg-type]
        settings=auth_settings,
    )

    async def override_db() -> AsyncIterator[AsyncSession]:
        async with db() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


async def _seed_department(db: Sessions, name: str = "Water") -> str:
    dept_id = new_ulid()
    async with db() as session:
        session.add(Department(department_id=dept_id, name=name))
        await session.commit()
    return dept_id


async def _seed_category(
    db: Sessions,
    department_id: str,
    *,
    sensitive: int = 0,
    auto_resolution_allowed: int = 0,
) -> str:
    category_id = new_ulid()
    async with db() as session:
        session.add(
            Category(
                category_id=category_id,
                category="Water Supply",
                subcategory="Leakage",
                responsible_department_id=department_id,
                sla_days=3,
                sensitive=sensitive,
                auto_resolution_allowed=auto_resolution_allowed,
            )
        )
        await session.commit()
    return category_id


async def _seed_complaint(
    db: Sessions,
    *,
    department_id: str,
    category_id: str,
    text: str,
    sensitive: int = 0,
    identity_hidden: int = 0,
    public_id: str | None = None,
) -> str:
    complaint_id = new_ulid()
    async with db() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id or f"GRV-{new_ulid()[-6:]}",
                language="en",
                input_mode="text",
                text_original_enc=b"x",
                text_key_id="v1",
                text_masked=text,
                category_id=category_id,
                department_id=department_id,
                sensitive=sensitive,
                identity_hidden=identity_hidden,
                status="submitted",
                filed_at=datetime.now(UTC) - timedelta(days=1),
            )
        )
        await session.commit()
    return complaint_id


async def _seed_cluster(
    db: Sessions,
    *,
    department_id: str,
    category_id: str,
    complaint_ids: list[str],
    sealed: bool = False,
    status: str = "open",
) -> str:
    cluster_id = new_ulid()
    now = datetime.now(UTC)
    async with db() as session:
        session.add(
            ComplaintCluster(
                cluster_id=cluster_id,
                category_id=category_id,
                department_id=department_id,
                status=status,
                member_count=len(complaint_ids),
                sealed=sealed,
                first_seen_at=now - timedelta(hours=5),
                last_seen_at=now - timedelta(hours=1),
                shared_summary=f"Complaints: {len(complaint_ids)} grouped duplicate(s).",
                created_at=now,
                updated_at=now,
            )
        )
        await session.flush()
        for complaint_id in complaint_ids:
            session.add(
                ClusterMember(
                    cluster_id=cluster_id,
                    complaint_id=complaint_id,
                    added_at=now,
                )
            )
        await session.commit()
    return cluster_id


async def test_cluster_listing_scope_isolation(
    db: Sessions, client: AsyncClient, sessions: FakeSessions
) -> None:
    dept_a = await _seed_department(db, "Water A")
    dept_b = await _seed_department(db, "Water B")
    cat_a = await _seed_category(db, dept_a)
    cat_b = await _seed_category(db, dept_b)
    c_a = await _seed_complaint(
        db, department_id=dept_a, category_id=cat_a, text="Leak near market"
    )
    c_b = await _seed_complaint(
        db, department_id=dept_b, category_id=cat_b, text="Leak near school"
    )
    cluster_a = await _seed_cluster(
        db, department_id=dept_a, category_id=cat_a, complaint_ids=[c_a]
    )
    cluster_b = await _seed_cluster(
        db, department_id=dept_b, category_id=cat_b, complaint_ids=[c_b]
    )

    sessions.add("officer-a", new_ulid(), "officer", (dept_a,))
    sessions.add("admin-1", new_ulid(), "admin")

    officer_list = await client.get("/v1/staff/clusters", headers=bearer("officer-a"))
    assert officer_list.status_code == 200
    officer_ids = {item["cluster_id"] for item in officer_list.json()["items"]}
    assert officer_ids == {cluster_a}
    assert "age_hours" in officer_list.json()["items"][0]
    assert officer_list.json()["items"][0]["size"] == 1

    admin_list = await client.get("/v1/staff/clusters", headers=bearer("admin-1"))
    assert admin_list.status_code == 200
    admin_ids = {item["cluster_id"] for item in admin_list.json()["items"]}
    assert {cluster_a, cluster_b} <= admin_ids

    hidden = await client.get(f"/v1/staff/clusters/{cluster_b}", headers=bearer("officer-a"))
    assert hidden.status_code == 404
    visible = await client.get(f"/v1/staff/clusters/{cluster_a}", headers=bearer("officer-a"))
    assert visible.status_code == 200
    assert visible.json()["shared_summary"]


async def test_cluster_action_whitelist_idempotency_and_audit(
    db: Sessions, client: AsyncClient, sessions: FakeSessions
) -> None:
    dept = await _seed_department(db)
    cat = await _seed_category(db, dept)
    c1 = await _seed_complaint(db, department_id=dept, category_id=cat, text="Leak one")
    c2 = await _seed_complaint(db, department_id=dept, category_id=cat, text="Leak two")
    c3 = await _seed_complaint(db, department_id=dept, category_id=cat, text="Leak three")
    cluster_id = await _seed_cluster(
        db, department_id=dept, category_id=cat, complaint_ids=[c1, c2]
    )
    sessions.add("officer-1", new_ulid(), "officer", (dept,))

    unknown = await client.post(
        f"/v1/staff/clusters/{cluster_id}/actions",
        headers=headers_for("officer-1"),
        json={"action": "drop_everything"},
    )
    assert unknown.status_code == 422

    merge = await client.post(
        f"/v1/staff/clusters/{cluster_id}/actions",
        headers=headers_for("officer-1", "idem-merge"),
        json={"action": "merge_members", "complaint_ids": [c3]},
    )
    assert merge.status_code == 200
    assert merge.json()["applied"] is True
    assert merge.json()["member_count"] == 3

    mark = await client.post(
        f"/v1/staff/clusters/{cluster_id}/actions",
        headers=headers_for("officer-1", "idem-mark"),
        json={"action": "mark_duplicate"},
    )
    assert mark.status_code == 200
    assert mark.json()["status"] == "duplicate"

    replay = await client.post(
        f"/v1/staff/clusters/{cluster_id}/actions",
        headers=headers_for("officer-1", "idem-mark"),
        json={"action": "mark_duplicate"},
    )
    assert replay.status_code == 200
    assert replay.json() == mark.json()

    async with db() as session:
        rows = list(
            await session.scalars(
                select(ComplaintEvent).where(ComplaintEvent.action == "cluster_action")
            )
        )
        marked = [
            row
            for row in rows
            if row.detail_json
            and row.detail_json.get("cluster_id") == cluster_id
            and row.detail_json.get("action") == "mark_duplicate"
        ]
        merges = [
            row
            for row in rows
            if row.detail_json
            and row.detail_json.get("cluster_id") == cluster_id
            and row.detail_json.get("action") == "merge_members"
        ]
    assert len(marked) == 1  # replay does not duplicate the audit row
    assert marked[0].policy_rule
    assert len(merges) == 1


async def _seed_active_policy(
    db: Sessions,
    *,
    department_id: str,
    category_id: str,
    level: int,
    ceiling: int,
    rule_id: str | None = None,
) -> str:
    version_id = new_ulid()
    async with db() as session:
        await session.execute(
            update(PolicyVersion)
            .where(PolicyVersion.status == "active")
            .values(status="superseded")
        )
        await session.flush()
        session.add(
            PolicyVersion(
                policy_version_id=version_id,
                version=time.time_ns() % 1_000_000_000 + 500,
                content_hash=new_ulid(),
                status="active",
                errors_json=None,
                activated_by="test",
                activated_at=datetime.now(UTC),
                created_at=datetime.now(UTC),
            )
        )
        await session.flush()
        session.add(
            PolicyCategory(
                policy_version_id=version_id,
                category_id=category_id,
                category="Water Supply",
                subcategory="Leakage",
                responsible_department_id=department_id,
                responsible_department="Water",
                default_assignee=None,
                sla_days=3,
                sensitive=False,
                identity_hiding=False,
                default_priority=None,
                auto_resolution_allowed=True,
                policy_note=None,
                required_fields=[],
                evidence_mode=None,
                escalation_hours=None,
            )
        )
        session.add(
            PolicyAutonomy(
                policy_version_id=version_id,
                department_id=department_id,
                category_id=category_id,
                level=level,
                ceiling=ceiling,
                rule_id=rule_id or f"autonomy:{version_id}:{department_id}:{category_id}:L{level}",
                updated_by=None,
                updated_at=datetime.now(UTC),
            )
        )
        await session.commit()
    return version_id


async def test_autonomy_dial_gating_and_admin_change(
    db: Sessions, client: AsyncClient, sessions: FakeSessions
) -> None:
    dept = await _seed_department(db)
    cat = await _seed_category(db, dept, auto_resolution_allowed=1)
    c1 = await _seed_complaint(db, department_id=dept, category_id=cat, text="Leak one")
    c2 = await _seed_complaint(db, department_id=dept, category_id=cat, text="Leak two")
    cluster_id = await _seed_cluster(
        db, department_id=dept, category_id=cat, complaint_ids=[c1, c2]
    )
    version_id = await _seed_active_policy(
        db, department_id=dept, category_id=cat, level=0, ceiling=2
    )
    sessions.add("officer-1", new_ulid(), "officer", (dept,))

    gated = await client.post(
        f"/v1/staff/clusters/{cluster_id}/actions",
        headers=headers_for("officer-1"),
        json={"action": "confirm"},
    )
    assert gated.status_code == 200
    assert gated.json()["outcome"] == "require_review"
    assert gated.json()["applied"] is False
    review_id = gated.json()["review_id"]
    assert review_id is not None
    async with db() as session:
        review = await session.get(ReviewItem, review_id)
        assert review is not None
        assert review.rule.startswith(f"autonomy:{version_id}")
        cluster = await session.get(ComplaintCluster, cluster_id)
        assert cluster is not None and cluster.status == "open"

    admin_id = new_ulid()
    sessions.add("admin-no-step", admin_id, "admin")
    denied = await client.patch(
        "/v1/admin/autonomy",
        headers=bearer("admin-no-step"),
        json={"department_id": dept, "category_id": cat, "level": 2},
    )
    assert denied.status_code == 403

    sessions.add("admin-step", admin_id, "admin", step_up=True)
    read = await client.get("/v1/admin/autonomy", headers=bearer("admin-step"))
    assert read.status_code == 200
    assert any(row["category_id"] == cat for row in read.json())

    changed = await client.patch(
        "/v1/admin/autonomy",
        headers=bearer("admin-step"),
        json={"department_id": dept, "category_id": cat, "level": 2},
    )
    assert changed.status_code == 200
    assert changed.json()["level"] == 2
    assert changed.json()["rule_id"].endswith(":L2")

    allowed = await client.post(
        f"/v1/staff/clusters/{cluster_id}/actions",
        headers=headers_for("officer-1", "idem-confirm-2"),
        json={"action": "confirm"},
    )
    assert allowed.status_code == 200
    assert allowed.json()["outcome"] == "auto"
    assert allowed.json()["applied"] is True
    assert allowed.json()["status"] == "confirmed"
    assert allowed.json()["rule_id"].endswith(":L2")

    async with db() as session:
        events = list(
            await session.scalars(
                select(ComplaintEvent).where(ComplaintEvent.action == "autonomy_changed")
            )
        )
        assert any(event.policy_rule == changed.json()["rule_id"] for event in events)
        action_events = list(
            await session.scalars(
                select(ComplaintEvent).where(ComplaintEvent.action == "cluster_action")
            )
        )
        assert all(event.policy_rule for event in action_events)


async def test_sealed_and_sensitive_member_redaction(
    db: Sessions,
    client: AsyncClient,
    sessions: FakeSessions,
    auth_settings: Settings,
) -> None:
    dept = await _seed_department(db)
    cat = await _seed_category(db, dept)
    secret_public = "GRV-90001"
    open_public = "GRV-90002"
    secret_id = await _seed_complaint(
        db,
        department_id=dept,
        category_id=cat,
        text="Secret caller 9876543210 says something private",
        sensitive=1,
        identity_hidden=1,
        public_id=secret_public,
    )
    open_id = await _seed_complaint(
        db,
        department_id=dept,
        category_id=cat,
        text="Pipeline leak near market",
        public_id=open_public,
    )
    cluster_id = await _seed_cluster(
        db,
        department_id=dept,
        category_id=cat,
        complaint_ids=[secret_id, open_id],
        sealed=False,
    )
    sessions.add("officer-1", new_ulid(), "officer", (dept,))

    detail = await client.get(f"/v1/staff/clusters/{cluster_id}", headers=bearer("officer-1"))
    assert detail.status_code == 200
    members = {item["public_id"]: item for item in detail.json()["members"]}
    assert members[secret_public]["sealed"] is True
    assert members[secret_public]["masked_snippet"] is None
    assert members[open_public]["masked_snippet"] == "Pipeline leak near market"
    assert "9876543210" not in detail.text
    assert "purpose" not in detail.text

    reset_rate_limits()
    ctx = ToolContext(
        principal=sessions.principals["officer-1"],
        conversation_id="cluster-test",
        turn_id="t1",
        language="en",
        turn_deadline=time.monotonic() + 25,
        trace_id="trace-1",
        settings=auth_settings,
    )
    async with db() as session:
        envelope, _record = await execute_tool(
            GET_CLUSTER_SUMMARY,
            {"cluster_id": cluster_id},
            ctx,
            session_factory=lambda: None,
            session=session,
        )
    assert envelope.ok
    data = envelope.data
    assert data["sealed_member_count"] == 1
    assert all(item["public_id"] != secret_public for item in data["masked_members"])

    async with db() as session:
        blocked, _record = await execute_tool(
            APPLY_CLUSTER_ACTION,
            {"cluster_id": cluster_id, "action": "confirm"},
            ctx,
            session_factory=lambda: None,
            session=session,
        )
    assert not blocked.ok
    assert blocked.error.code == ToolErrorCode.POLICY_BLOCKED

    async with db() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(ComplaintEvent)
            .where(ComplaintEvent.action == "cluster_action")
        )
    assert count == 0
