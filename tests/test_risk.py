"""Phase 7 Slice B: transparent risk scoring, workers, flags and scoped views."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import complaints, staff_complaints
from app.api.deps import AuthServices
from app.api.errors import AppError, ErrorCode, register_error_handlers
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models import (
    Category,
    Citizen,
    ClusterMember,
    Complaint,
    ComplaintCluster,
    ComplaintEvent,
    Department,
    Notification,
    Outbox,
    RiskScore,
    StaffDepartment,
    StaffUser,
)
from app.db.session import create_db_engine, create_session_factory
from app.domain.notifications import TOPIC_SLA_BREACH_RISK, NoopSender, handle_outbox_topic
from app.domain.risk import (
    compute_all_recurrence_risk,
    compute_all_sla_risk,
    compute_recurrence,
    compute_sla_breach,
    level_for,
    recompute_risk,
)
from app.domain.routing import change_status
from app.domain.state_machine import Actor, Status

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
CLEAN = text(
    "TRUNCATE complaints, complaint_events, promises, notifications, outbox,"
    " risk_scores, complaint_clusters, cluster_members, categories, departments,"
    " staff_users, staff_departments, review_items CASCADE"
)


@pytest_asyncio.fixture
async def db(migrated_url: str) -> AsyncIterator[Sessions]:
    engine = create_db_engine(SecretStr(migrated_url))
    factory = create_session_factory(engine)
    async with engine.begin() as connection:
        await connection.execute(CLEAN)
    yield factory
    async with engine.begin() as connection:
        await connection.execute(CLEAN)
    await engine.dispose()


async def _dept(db: Sessions, name: str = "Water") -> str:
    department_id = new_ulid()
    async with db.begin() as session:
        session.add(Department(department_id=department_id, name=name))
    return department_id


async def _category(db: Sessions, department_id: str, sla_days: int = 10) -> str:
    category_id = new_ulid()
    async with db.begin() as session:
        session.add(
            Category(
                category_id=category_id,
                category="Water Supply",
                subcategory="Leakage",
                responsible_department_id=department_id,
                sla_days=sla_days,
                sensitive=0,
                auto_resolution_allowed=0,
            )
        )
    return category_id


async def _complaint(
    db: Sessions,
    *,
    department_id: str | None,
    category_id: str | None,
    status: str = "in_progress",
    filed_at: datetime = NOW - timedelta(days=5),
    sla_due_at: datetime | None = None,
    locality: str | None = "Market",
    reopened_count: int = 0,
    text_masked: str = "Leak near 9876543210",
    sensitive: int = 0,
    identity_hidden: int = 0,
    resolved_at: datetime | None = None,
    closed_at: datetime | None = None,
) -> tuple[str, str]:
    complaint_id = new_ulid()
    public_id = f"GRV-{complaint_id[-7:]}"
    async with db.begin() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id,
                language="en",
                input_mode="text",
                text_original_enc=b"sealed",
                text_key_id="v1",
                text_masked=text_masked,
                category_id=category_id,
                department_id=department_id,
                locality=locality,
                taluka="Pune",
                status=status,
                filed_at=filed_at,
                status_changed_at=filed_at,
                sla_due_at=sla_due_at,
                reopened_count=reopened_count,
                sensitive=sensitive,
                identity_hidden=identity_hidden,
                resolved_at=resolved_at,
                closed_at=closed_at,
            )
        )
    return complaint_id, public_id


async def _staff(db: Sessions, role: str, department_id: str | None = None) -> str:
    staff_id = new_ulid()
    async with db.begin() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=staff_id,
                email_enc=b"x",
                email_key_id="v1",
                role=role,
                active=1,
            )
        )
        await session.flush()
        if department_id is not None:
            session.add(StaffDepartment(staff_id=staff_id, department_id=department_id))
    return staff_id


async def test_level_boundaries() -> None:
    assert level_for(0.399999) == "low"
    assert level_for(0.40) == "medium"
    assert level_for(0.699999) == "medium"
    assert level_for(0.70) == "high"
    assert level_for(1.0) == "high"


async def test_transparent_formula_and_boundaries(db: Sessions) -> None:
    dept = await _dept(db)
    cat = await _category(db, dept, sla_days=10)
    filed = NOW - timedelta(days=5)
    # One past breached out of two closed complaints -> 0.5 past breach rate.
    await _complaint(
        db,
        department_id=dept,
        category_id=cat,
        status="closed",
        filed_at=NOW - timedelta(days=20),
        sla_due_at=NOW - timedelta(days=10),
        closed_at=NOW - timedelta(days=5),
        resolved_at=NOW - timedelta(days=5),
    )
    await _complaint(
        db,
        department_id=dept,
        category_id=cat,
        status="closed",
        filed_at=NOW - timedelta(days=20),
        sla_due_at=NOW - timedelta(days=10),
        closed_at=NOW - timedelta(days=15),
        resolved_at=NOW - timedelta(days=15),
    )
    complaint_id, _ = await _complaint(
        db,
        department_id=dept,
        category_id=cat,
        filed_at=filed,
        sla_due_at=filed + timedelta(days=10),
    )
    async with db.begin() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        score, alerted = await compute_sla_breach(session, complaint, now=NOW)
    # 0.5*0.5 + 0.3*1.0 + 0.2*0.5 = 0.65 -> medium
    assert score.score == pytest.approx(0.65, abs=1e-4)
    assert score.level == "medium"
    assert alerted is False
    assert score.factors_json["age_ratio"] == pytest.approx(0.5)
    assert score.factors_json["department_open_load_percentile"] == pytest.approx(1.0)
    assert score.factors_json["category_past_breach_rate"] == pytest.approx(0.5)

    # Recurrence: 2 resolved in 90d = 0.7*(2/3) plus reopened 0.3 = 0.766...
    for _ in range(2):
        await _complaint(
            db,
            department_id=dept,
            category_id=cat,
            status="closed",
            filed_at=NOW - timedelta(days=40),
            resolved_at=NOW - timedelta(days=5),
            closed_at=NOW - timedelta(days=5),
            locality="River",
        )
    rec_id, _ = await _complaint(
        db,
        department_id=dept,
        category_id=cat,
        status="reopened",
        filed_at=NOW - timedelta(days=2),
        reopened_count=1,
        locality="River",
    )
    async with db.begin() as session:
        complaint = await session.get(Complaint, rec_id)
        assert complaint is not None
        rec, flagged = await compute_recurrence(session, complaint, now=NOW)
    assert rec.score == pytest.approx(0.7 * (2 / 3) + 0.3, abs=1e-4)
    assert rec.level == "high"
    assert flagged == 0
    assert rec.factors_json["resolved_same_category_and_locality_in_90d"] == 2
    assert rec.factors_json["reopened_at_least_once"] is True

    # Exactly 0.70 recurrence is high (3 resolved, not reopened).
    for _ in range(1):
        await _complaint(
            db,
            department_id=dept,
            category_id=cat,
            status="closed",
            filed_at=NOW - timedelta(days=30),
            resolved_at=NOW - timedelta(days=4),
            closed_at=NOW - timedelta(days=4),
            locality="River",
        )
    exact_id, _ = await _complaint(
        db,
        department_id=dept,
        category_id=cat,
        status="in_progress",
        filed_at=NOW - timedelta(days=1),
        locality="River",
    )
    async with db.begin() as session:
        complaint = await session.get(Complaint, exact_id)
        assert complaint is not None
        rec, _ = await compute_recurrence(session, complaint, now=NOW)
    assert rec.score == pytest.approx(0.70, abs=1e-4)
    assert rec.level == "high"


async def test_overdue_open_complaint_is_always_high(db: Sessions) -> None:
    dept = await _dept(db, "Water")
    other = await _dept(db, "Roads")
    cat = await _category(db, dept)
    # Make the current department's load percentile 0.5 (1 vs 3 open complaints).
    for _ in range(3):
        await _complaint(
            db,
            department_id=other,
            category_id=cat,
            filed_at=NOW - timedelta(days=1),
            sla_due_at=NOW + timedelta(days=5),
        )
    overdue_id, _ = await _complaint(
        db,
        department_id=dept,
        category_id=cat,
        filed_at=NOW - timedelta(days=10),
        sla_due_at=NOW - timedelta(days=2),
    )
    async with db.begin() as session:
        complaint = await session.get(Complaint, overdue_id)
        assert complaint is not None
        score, alerted = await compute_sla_breach(session, complaint, now=NOW)
    assert score.score < 0.70
    assert score.level == "high"
    assert score.factors_json["overdue_open"] is True
    assert alerted is False  # overdue, not before due


async def test_status_change_and_reopen_recompute(db: Sessions) -> None:
    dept = await _dept(db)
    cat = await _category(db, dept)
    cid, _ = await _complaint(
        db,
        department_id=dept,
        category_id=cat,
        status="in_progress",
        filed_at=NOW - timedelta(days=1),
        sla_due_at=NOW + timedelta(days=9),
    )
    async with db.begin() as session:
        complaint = await session.get(Complaint, cid)
        assert complaint is not None
        await change_status(session, complaint, Status.ESCALATED, Actor.SYSTEM)
        rows = list(await session.scalars(select(RiskScore).where(RiskScore.complaint_id == cid)))
        assert {row.kind for row in rows} == {"sla_breach", "recurrence"}

    # Reopen with enough occurrences raises recurrence to high via recompute.
    for _ in range(3):
        await _complaint(
            db,
            department_id=dept,
            category_id=cat,
            status="closed",
            filed_at=NOW - timedelta(days=30),
            resolved_at=NOW - timedelta(days=3),
            closed_at=NOW - timedelta(days=3),
            locality="Market",
        )
    async with db.begin() as session:
        complaint = await session.get(Complaint, cid)
        assert complaint is not None
        complaint.status = "reopened"
        complaint.reopened_count = 1
        await session.flush()
        sla, rec = await recompute_risk(session, complaint, now=NOW)
    assert sla.kind == "sla_breach"
    assert rec.kind == "recurrence"
    assert rec.level == "high"


async def test_worker_idempotent_and_before_due_officer_alert(db: Sessions) -> None:
    dept = await _dept(db)
    officer = await _staff(db, "officer", dept)
    cat = await _category(db, dept, sla_days=10)
    filed = NOW - timedelta(days=8)
    cid, public_id = await _complaint(
        db,
        department_id=dept,
        category_id=cat,
        status="in_progress",
        filed_at=filed,
        sla_due_at=filed + timedelta(days=10),  # 2 days before due
    )
    async with db.begin() as session:
        report = await compute_all_sla_risk(session, now=NOW)
        rerun = await compute_all_sla_risk(session, now=NOW)
    assert report.computed >= 1
    assert report.alerts == 1
    assert rerun.alerts == 0
    async with db.begin() as session:
        outboxes = list(
            await session.scalars(
                select(Outbox).where(
                    Outbox.topic == TOPIC_SLA_BREACH_RISK,
                    Outbox.payload["complaint_id"].astext == cid,
                )
            )
        )
        assert len(outboxes) == 1
        handled = await handle_outbox_topic(session, outboxes[0], sender=NoopSender())
        assert handled == 1
        notifications = list(
            await session.scalars(select(Notification).where(Notification.recipient_id == officer))
        )
        assert len(notifications) == 1
        assert public_id in notifications[0].body
        assert "9876543210" not in notifications[0].body
        assert notifications[0].recipient_id == officer


async def test_high_recurrence_flags_cluster_and_audits_once(db: Sessions) -> None:
    dept = await _dept(db)
    cat = await _category(db, dept)
    for _ in range(3):
        await _complaint(
            db,
            department_id=dept,
            category_id=cat,
            status="closed",
            filed_at=NOW - timedelta(days=30),
            resolved_at=NOW - timedelta(days=3),
            closed_at=NOW - timedelta(days=3),
            locality="Market",
        )
    cid, _ = await _complaint(
        db,
        department_id=dept,
        category_id=cat,
        status="reopened",
        filed_at=NOW - timedelta(days=1),
        reopened_count=1,
        locality="Market",
    )
    other_id, _ = await _complaint(
        db,
        department_id=dept,
        category_id=cat,
        status="in_progress",
        filed_at=NOW - timedelta(days=1),
        locality="Market",
    )
    cluster_id = new_ulid()
    async with db.begin() as session:
        session.add(
            ComplaintCluster(
                cluster_id=cluster_id,
                category_id=cat,
                department_id=dept,
                status="open",
                member_count=2,
                sealed=False,
                first_seen_at=NOW,
                last_seen_at=NOW,
                shared_summary="Complaints: 2 grouped duplicate(s).",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        await session.flush()
        for member in (cid, other_id):
            session.add(ClusterMember(cluster_id=cluster_id, complaint_id=member))
    async with db.begin() as session:
        report = await compute_all_recurrence_risk(session, now=NOW)
        rerun = await compute_all_recurrence_risk(session, now=NOW)
    assert report.clusters_flagged == 1
    assert rerun.clusters_flagged == 0
    async with db.begin() as session:
        cluster = await session.get(ComplaintCluster, cluster_id)
        assert cluster is not None and cluster.root_cause_review_flagged is True
        assert cluster.root_cause_review_at is not None
        events = list(
            await session.scalars(
                select(ComplaintEvent).where(ComplaintEvent.action == "cluster_root_cause_flagged")
            )
        )
        assert len(events) == 1
        assert events[0].detail_json
        assert events[0].detail_json["cluster_id"] == cluster_id
        assert events[0].detail_json["level"] == "high"


class FakeSessions:
    def __init__(self) -> None:
        self.principals: dict[str, Principal] = {}

    def add(
        self,
        token: str,
        subject_id: str,
        role: str,
        department_ids: tuple[str, ...] = (),
    ) -> None:
        self.principals[token] = Principal(
            session_id=new_ulid(),
            subject_type="staff" if role != "citizen" else "citizen",
            subject_id=subject_id,
            role=role,
            department_ids=department_ids,
            remember=False,
            device_hash=None,
            step_up_at=None,
            transport="bearer",
        )

    async def resolve(self, token: str, device: str | None) -> Principal:
        if token not in self.principals:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return self.principals[token]


class FakeLimiter:
    async def hit(self, rules: object) -> SimpleNamespace:
        return SimpleNamespace(raise_if_blocked=lambda: None, headers=lambda: {})


async def test_dept_scope_risk_and_no_citizen_or_sealed_leakage(
    db: Sessions, auth_settings: Settings
) -> None:
    dept_a = await _dept(db, "Water A")
    dept_b = await _dept(db, "Water B")
    cat_a = await _category(db, dept_a)
    cat_b = await _category(db, dept_b)
    filed = NOW - timedelta(days=8)
    c_a, public_a = await _complaint(
        db,
        department_id=dept_a,
        category_id=cat_a,
        filed_at=filed,
        sla_due_at=filed + timedelta(days=10),
        text_masked="Leak near secret 9876543210",
        sensitive=1,
        identity_hidden=1,
    )
    c_b, public_b = await _complaint(
        db,
        department_id=dept_b,
        category_id=cat_b,
        filed_at=filed,
        sla_due_at=filed + timedelta(days=10),
        text_masked="Road crack near 9123456780",
    )
    async with db.begin() as session:
        for cid in (c_a, c_b):
            complaint = await session.get(Complaint, cid)
            assert complaint is not None
            await compute_sla_breach(session, complaint, now=NOW, alert=False)

    sessions = FakeSessions()
    citizen_id = new_ulid()
    sessions.add("officer-a", new_ulid(), "officer", (dept_a,))
    sessions.add("admin-1", new_ulid(), "admin")
    sessions.add("citizen-1", citizen_id, "citizen")
    async with db.begin() as session:
        session.add(
            Citizen(
                citizen_id=citizen_id,
                phone_hash=new_ulid(),
                phone_enc=b"x",
                phone_key_id="v1",
                phone_last4="3210",
            )
        )
        await session.flush()
        complaint = await session.get(Complaint, c_a)
        assert complaint is not None
        complaint.citizen_id = citizen_id

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(staff_complaints.router)
    app.include_router(complaints.router)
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
    headers_a = {"Authorization": "Bearer officer-a"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listed = await client.get("/v1/staff/complaints", headers=headers_a)
        assert listed.status_code == 200
        items = listed.json()["items"]
        assert {item["public_id"] for item in items} == {public_a}
        assert items[0]["risk_level"] is not None
        assert items[0]["risk_score"] is not None
        assert "9876543210" not in listed.text
        assert items[0]["masked_snippet"] is None

        detail = await client.get(f"/v1/staff/complaints/{public_a}", headers=headers_a)
        assert detail.status_code == 200
        assert detail.json()["risk_level"] is not None
        assert detail.json()["text_masked"] is None
        assert "9876543210" not in detail.text

        hidden = await client.get(f"/v1/staff/complaints/{public_b}", headers=headers_a)
        assert hidden.status_code == 404

        admin_list = await client.get(
            "/v1/staff/complaints", headers={"Authorization": "Bearer admin-1"}
        )
        assert admin_list.status_code == 200
        assert {item["public_id"] for item in admin_list.json()["items"]} == {
            public_a,
            public_b,
        }

        citizen_view = await client.get(
            f"/v1/complaints/{public_a}",
            headers={"Authorization": "Bearer citizen-1"},
        )
        assert citizen_view.status_code == 200
        body = citizen_view.json()
        assert "risk_level" not in body
        assert "risk_score" not in body
        assert "9876543210" not in citizen_view.text
