"""Seed and demo layer against a real Postgres (needs Docker)."""

import csv
import io
import re
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import FieldCipher
from app.config import Environment, Settings
from app.db.models import (
    Category,
    Complaint,
    Department,
    EscalationAssignment,
    HistoricalDetail,
    IngestJob,
    Promise,
    StaffDepartment,
    StaffUser,
)
from app.domain.demo import reset_demo, seed_demo
from app.domain.routing import pick_officer

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
DEVANAGARI = re.compile("[\u0900-\u097f]")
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


@pytest.fixture
def cipher(auth_settings: Settings) -> FieldCipher:
    return FieldCipher.from_settings(auth_settings)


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


def csv_bytes(header: Sequence[str], rows: Sequence[Sequence[str]]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def write_datasets(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "department_directory-test.csv").write_bytes(
        csv_bytes(
            [
                "department_id",
                "department_name",
                "service_scope",
                "contact_email_demo",
                "mock_webhook_id",
            ],
            [
                ["TD-D1", "Public Works", "Roads", "demo1@example.invalid", "MOCK-W1"],
                ["TD-D2", "Water Supply", "Water", "demo2@example.invalid", "MOCK-W2"],
            ],
        )
    )
    (directory / "grievance_category_master-test.csv").write_bytes(
        csv_bytes(
            [
                "category_id",
                "category",
                "subcategory",
                "responsible_department_id",
                "default_assignee",
                "sla_days",
                "sensitive",
                "identity_hiding",
                "default_priority",
                "auto_resolution_allowed",
            ],
            [
                [
                    "TD-C1",
                    "Roads",
                    "Potholes",
                    "TD-D1",
                    "Public Works - Duty Officer (Demo)",
                    "2",
                    "False",
                    "False",
                    "HIGH",
                    "True",
                ],
                [
                    "TD-C2",
                    "Water",
                    "Leakage",
                    "TD-D2",
                    "Water Supply - Duty Officer (Demo)",
                    "5",
                    "False",
                    "False",
                    "MEDIUM",
                    "True",
                ],
            ],
        )
    )
    (directory / "mock_grievance_history-test.csv").write_bytes(
        csv_bytes(
            HISTORY_HEADER,
            [
                [
                    "TD-H1",
                    "Old complaint one",
                    "TD-C1",
                    "TD-D1",
                    "Test Taluka",
                    "Test Ward",
                    "2025-01-01",
                    "",
                    "Submitted",
                    "",
                    "",
                    "MEDIUM",
                    "2",
                    "False",
                    "False",
                    "NOT_RESOLVED",
                    "False",
                    "SYNTHETIC_DEMO",
                ],
                [
                    "TD-H2",
                    "Old complaint two",
                    "TD-C2",
                    "TD-D2",
                    "Test Taluka",
                    "Test Ward Two",
                    "2025-01-02",
                    "2025-01-05",
                    "Closed",
                    "Fixed",
                    "Good",
                    "HIGH",
                    "5",
                    "False",
                    "False",
                    "HUMAN_OFFICER",
                    "False",
                    "SYNTHETIC_DEMO",
                ],
            ],
        )
    )
    return directory


async def test_seed_loads_reference_demo_officers_and_layer(
    db: AsyncSession, cipher: FieldCipher, auth_settings: Settings, tmp_path: Path
) -> None:
    datasets = write_datasets(tmp_path)
    departments_before = (await db.scalar(select(func.count()).select_from(Department))) or 0
    categories_before = (await db.scalar(select(func.count()).select_from(Category))) or 0
    jobs_before = (await db.scalar(select(func.count()).select_from(IngestJob))) or 0
    details_before = (await db.scalar(select(func.count()).select_from(HistoricalDetail))) or 0
    report = await seed_demo(
        db, datasets_dir=datasets, cipher=cipher, settings=auth_settings, now=NOW
    )

    assert report.departments_ok == 2
    assert report.departments_rejected == 0
    assert report.categories_ok == 2
    assert report.categories_rejected == 0
    assert report.history_ok == 2
    assert report.history_rejected == 0
    assert report.demo_officers == 6
    assert report.burst_complaints == 11
    assert report.near_deadline_cases == 3
    assert report.multilingual_cases == 2

    assert await db.scalar(select(func.count()).select_from(Department)) == departments_before + 2
    assert await db.scalar(select(func.count()).select_from(Category)) == categories_before + 2
    assert await db.scalar(select(func.count()).select_from(IngestJob)) == jobs_before + 3
    assert await db.scalar(select(func.count()).select_from(HistoricalDetail)) == details_before + 2

    officers = list(
        await db.scalars(
            select(StaffUser).where(StaffUser.synthetic_demo.is_(True)).order_by(StaffUser.name)
        )
    )
    assert [officer.name for officer in officers] == [
        "Public Works - Duty Officer (Demo)",
        "Public Works - Senior Officer (Demo)",
        "Public Works - Supervisor (Demo)",
        "Water Supply - Duty Officer (Demo)",
        "Water Supply - Senior Officer (Demo)",
        "Water Supply - Supervisor (Demo)",
    ]
    assert all(officer.role == "officer" and officer.active == 1 for officer in officers)
    officer_ids = [officer.staff_id for officer in officers]
    links = {
        (link.staff_id, link.department_id)
        for link in await db.scalars(
            select(StaffDepartment).where(StaffDepartment.staff_id.in_(officer_ids))
        )
    }
    td_departments = [
        "TD-D1" if o.name is not None and o.name.startswith("Public Works") else "TD-D2"
        for o in officers
    ]
    assert links == {
        (o.staff_id, department) for o, department in zip(officers, td_departments, strict=True)
    }
    assert await pick_officer(db, "TD-D1", officers[0].name) == officers[0].staff_id
    assert await pick_officer(db, "TD-D2", officers[3].name) == officers[3].staff_id
    assignments = list(
        await db.scalars(
            select(EscalationAssignment).order_by(
                EscalationAssignment.department_id, EscalationAssignment.level
            )
        )
    )
    assert [(row.department_id, row.level, row.staff_id) for row in assignments] == [
        ("TD-D1", 0, officers[0].staff_id),
        ("TD-D1", 1, officers[2].staff_id),
        ("TD-D1", 2, officers[1].staff_id),
        ("TD-D2", 0, officers[3].staff_id),
        ("TD-D2", 1, officers[5].staff_id),
        ("TD-D2", 2, officers[4].staff_id),
    ]

    closed = await db.get(Complaint, "TD-H2")
    assert closed is not None
    assert closed.data_origin == "synthetic_demo"
    assert closed.resolved_at == NOW
    assert closed.closed_at == NOW
    assert closed.filed_at == NOW - timedelta(days=3)
    submitted = await db.get(Complaint, "TD-H1")
    assert submitted is not None
    assert submitted.filed_at == NOW - timedelta(days=4)
    assert submitted.sla_due_at == submitted.filed_at + timedelta(days=2)

    bursts = list(
        await db.scalars(
            select(Complaint)
            .where(Complaint.complaint_id.like("DEMO-BURST-%"))
            .order_by(Complaint.complaint_id)
        )
    )
    assert len(bursts) == 11
    groups = Counter(complaint.complaint_id.split("-")[2] for complaint in bursts)
    assert groups == {"01": 4, "02": 4, "03": 3}
    assert all(complaint.data_origin == "synthetic_demo" for complaint in bursts)
    assert all(complaint.filed_at <= NOW for complaint in bursts)

    near = list(
        await db.scalars(
            select(Complaint)
            .where(Complaint.complaint_id.like("DEMO-DEADLINE-%"))
            .order_by(Complaint.complaint_id)
        )
    )
    assert len(near) == 3
    officer_id_set = set(officer_ids)
    for complaint in near:
        assert complaint.status == "in_progress"
        assert complaint.sla_due_at is not None
        assert NOW < complaint.sla_due_at <= NOW + timedelta(hours=18)
        assert complaint.assigned_staff_id in officer_id_set
        promises = list(
            await db.scalars(select(Promise).where(Promise.complaint_id == complaint.complaint_id))
        )
        resolution = next(promise for promise in promises if promise.kind == "resolution")
        assert resolution.due_at == complaint.sla_due_at

    multilingual = list(
        await db.scalars(
            select(Complaint)
            .where(Complaint.complaint_id.like("DEMO-MULTILINGUAL-%"))
            .order_by(Complaint.complaint_id)
        )
    )
    assert {complaint.language for complaint in multilingual} == {"hi", "mr"}
    for complaint in multilingual:
        plaintext = cipher.decrypt(
            complaint.text_key_id,
            complaint.text_original_enc,
            f"complaints.text_original:{complaint.complaint_id}",
        )
        assert DEVANAGARI.search(plaintext)
        assert DEVANAGARI.search(complaint.text_masked)
        promises = list(
            await db.scalars(select(Promise).where(Promise.complaint_id == complaint.complaint_id))
        )
        assert promises and any(DEVANAGARI.search(promise.text) for promise in promises)

    complaint_count = await db.scalar(select(func.count()).select_from(Complaint))
    staff_count = await db.scalar(select(func.count()).select_from(StaffUser))
    promise_count = await db.scalar(select(func.count()).select_from(Promise))

    again = await seed_demo(
        db, datasets_dir=datasets, cipher=cipher, settings=auth_settings, now=NOW
    )
    assert again == report
    assert await db.scalar(select(func.count()).select_from(Complaint)) == complaint_count
    assert await db.scalar(select(func.count()).select_from(StaffUser)) == staff_count
    assert await db.scalar(select(func.count()).select_from(Promise)) == promise_count


async def test_reset_restores_demo_layer(
    db: AsyncSession, cipher: FieldCipher, auth_settings: Settings, tmp_path: Path
) -> None:
    datasets = write_datasets(tmp_path)
    first = await seed_demo(
        db, datasets_dir=datasets, cipher=cipher, settings=auth_settings, now=NOW
    )
    db.add(
        Complaint(
            complaint_id="DEMO-EXTRA",
            public_id="DEMO-EXTRA",
            language="en",
            input_mode="text",
            text_original_enc=b"x",
            text_key_id="v1",
            text_masked="x",
            status="submitted",
            data_origin="synthetic_demo",
        )
    )
    await db.flush()
    assert await db.get(Complaint, "DEMO-EXTRA") is not None

    report = await reset_demo(
        db, datasets_dir=datasets, cipher=cipher, settings=auth_settings, now=NOW
    )

    assert report == first
    assert await db.get(Complaint, "DEMO-EXTRA") is None
    assert await db.scalar(select(func.count()).select_from(Complaint)) == 18
    assert (
        await db.scalar(
            select(func.count()).select_from(StaffUser).where(StaffUser.synthetic_demo.is_(True))
        )
        == 6
    )


async def test_seed_and_reset_are_refused_in_production(
    db: AsyncSession, cipher: FieldCipher, auth_settings: Settings, tmp_path: Path
) -> None:
    datasets = write_datasets(tmp_path)
    production = auth_settings.model_copy(update={"env": Environment.PRODUCTION})
    complaints_before = (await db.scalar(select(func.count()).select_from(Complaint))) or 0
    departments_before = (await db.scalar(select(func.count()).select_from(Department))) or 0

    for call in (seed_demo, reset_demo):
        with pytest.raises(AppError) as caught:
            await call(
                db,
                datasets_dir=datasets,
                cipher=cipher,
                settings=production,
                now=NOW,
            )
        assert caught.value.code is ErrorCode.FORBIDDEN

    assert await db.scalar(select(func.count()).select_from(Complaint)) == complaints_before
    assert await db.scalar(select(func.count()).select_from(Department)) == departments_before
