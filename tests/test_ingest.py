"""CSV ingest domain against a real Postgres (needs Docker)."""

import csv
import io
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import FieldCipher
from app.config import Settings
from app.db.models import Category, Complaint, Department, HistoricalDetail, IngestJob
from app.domain.ingest import MAX_UPLOAD_BYTES, IngestKind, clean_filename, ingest_csv
from app.domain.masking import mask_text

pytestmark = pytest.mark.asyncio

DATASETS = Path(__file__).resolve().parents[1] / "doc" / "datasets"
DEPARTMENTS_CSV = DATASETS / "department_directory-CyhHxWN9.csv"
CATEGORIES_CSV = DATASETS / "grievance_category_master-BBrN-qEO.csv"
HISTORY_CSV = DATASETS / "mock_grievance_history-DQoWAPK0.csv"

HISTORY_HEADER = [
    "grievance_id",
    "complaint_text",
    "category_id",
    "category",
    "subcategory",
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


def csv_bytes(
    header: Sequence[str], rows: Sequence[Sequence[str]] = (), *, bom: bool = False
) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    data = buffer.getvalue().encode("utf-8")
    return b"\xef\xbb\xbf" + data if bom else data


async def ingest(
    db: AsyncSession,
    cipher: FieldCipher,
    kind: IngestKind,
    data: bytes,
    *,
    filename: str = "upload.csv",
    created_by: str | None = None,
) -> IngestJob:
    return await ingest_csv(
        db, kind=kind, filename=filename, data=data, cipher=cipher, created_by=created_by
    )


def history_row(grievance_id: str, **overrides: str) -> list[str]:
    values = {
        "grievance_id": grievance_id,
        "complaint_text": "A street light is not working near the market.",
        "category_id": "T5-CAT",
        "category": "Lights",
        "subcategory": "Street light",
        "department_id": "T5-DEPT",
        "broad_location_taluka": "Hingna",
        "broad_location_locality": "Ward 4",
        "submission_date": "2025-07-01",
        "resolution_date": "",
        "status": "Submitted",
        "resolution_text": "",
        "citizen_feedback": "",
        "priority": "MEDIUM",
        "sla_days": "5",
        "sensitive": "False",
        "identity_hiding": "False",
        "resolution_actor": "NOT_RESOLVED",
        "ai_auto_closed": "False",
        "data_origin": "SYNTHETIC_DEMO",
    }
    values.update(overrides)
    return [values[name] for name in HISTORY_HEADER]


async def add_reference_data(db: AsyncSession) -> None:
    db.add(Department(department_id="T5-DEPT", name="Test department"))
    await db.flush()
    db.add(
        Category(
            category_id="T5-CAT",
            category="Lights",
            responsible_department_id="T5-DEPT",
            sla_days=5,
        )
    )
    await db.flush()


async def test_departments_csv_maps_organizer_columns(
    db: AsyncSession, cipher: FieldCipher
) -> None:
    job = await ingest(
        db,
        cipher,
        IngestKind.DEPARTMENTS,
        DEPARTMENTS_CSV.read_bytes(),
        filename=r"C:\tmp\..\department_directory.csv",
        created_by=None,
    )

    assert job.job_id
    assert job.file_kind == "departments"
    assert job.filename == "department_directory.csv"
    assert job.rows_ok == 20
    assert job.rows_rejected == 0
    assert job.errors_json is None
    assert job.created_by is None

    d001 = await db.get(Department, "D001")
    assert d001 is not None
    assert d001.name == "Public Works Department"
    assert d001.service_scope == "Road maintenance, potholes, street infrastructure"
    assert d001.jurisdiction_type == "District-wide"
    assert d001.jurisdiction_mapping is not None
    assert d001.jurisdiction_mapping.startswith("All 16 sample talukas")
    assert d001.contact_email_demo == "demo-pwd@example.invalid"
    assert d001.contact_channel == "Mock email + mock webhook"
    assert d001.webhook_id == "MOCK-WEBHOOK-D001"
    assert d001.active == 1

    # Re-ingesting the same file is a no-op, and an inactive department stays inactive.
    d001.active = 0
    d001.name = "Old name"
    await db.flush()
    again = await ingest(db, cipher, IngestKind.DEPARTMENTS, DEPARTMENTS_CSV.read_bytes())
    assert again.rows_ok == 20
    assert again.rows_rejected == 0
    assert d001.name == "Public Works Department"
    assert d001.active == 0


async def test_categories_csv_maps_organizer_columns(db: AsyncSession, cipher: FieldCipher) -> None:
    departments = await ingest(db, cipher, IngestKind.DEPARTMENTS, DEPARTMENTS_CSV.read_bytes())
    assert departments.rows_rejected == 0

    job = await ingest(db, cipher, IngestKind.CATEGORIES, CATEGORIES_CSV.read_bytes())
    assert job.file_kind == "categories"
    assert job.rows_ok == 30
    assert job.rows_rejected == 0
    assert job.errors_json is None

    c001 = await db.get(Category, "C001")
    assert c001 is not None
    assert c001.category == "Roads and Infrastructure"
    assert c001.subcategory == "Potholes / damaged roads"
    assert c001.responsible_department_id == "D001"
    assert c001.default_assignee == "Public Works Department - Duty Officer (Demo)"
    assert c001.sla_days == 5
    assert c001.sensitive == 0
    assert c001.identity_hiding == 0
    assert c001.priority == "high"
    assert c001.auto_resolution_allowed == 1

    c010 = await db.get(Category, "C010")
    assert c010 is not None
    assert c010.sensitive == 1
    assert c010.identity_hiding == 1
    assert c010.priority == "critical"
    assert c010.auto_resolution_allowed == 0

    again = await ingest(db, cipher, IngestKind.CATEGORIES, CATEGORIES_CSV.read_bytes())
    assert again.rows_ok == 30
    assert again.rows_rejected == 0


async def test_category_rows_with_bad_references_or_flags_are_rejected(
    db: AsyncSession, cipher: FieldCipher
) -> None:
    db.add(Department(department_id="T5-DEPT", name="Test department"))
    await db.flush()
    header = [
        "category_id",
        "category",
        "responsible_department_id",
        "sla_days",
        "sensitive",
        "identity_hiding",
        "default_priority",
        "auto_resolution_allowed",
    ]
    data = csv_bytes(
        header,
        [
            ["T5-C-OK", "Good", "T5-DEPT", "5", "false", "0", "LOW", "yes"],
            ["T5-C-SENS", "Sensitive", "T5-DEPT", "5", "True", "True", "HIGH", "True"],
            ["T5-C-NODEPT", "No dept", "T5-MISSING", "5", "False", "False", "LOW", "True"],
            ["T5-C-BADBOOL", "Bad bool", "T5-DEPT", "5", "maybe", "False", "LOW", "True"],
            ["T5-C-SLA", "Bad SLA", "T5-DEPT", "0", "False", "False", "LOW", "True"],
            ["T5-C-OK", "Duplicate", "T5-DEPT", "5", "False", "False", "LOW", "True"],
            ["T5-C-SHORT", "Too few cells", "T5-DEPT"],
            ["", "Missing id", "T5-DEPT", "5", "False", "False", "LOW", "True"],
        ],
    )

    job = await ingest(db, cipher, IngestKind.CATEGORIES, data)

    assert job.rows_ok == 1
    assert job.rows_rejected == 7
    assert [error["row"] for error in job.errors_json or []] == [3, 4, 5, 6, 7, 8, 9]
    assert all(error["error"] for error in job.errors_json or [])
    loaded = await db.get(Category, "T5-C-OK")
    assert loaded is not None
    assert loaded.priority == "low"
    assert loaded.auto_resolution_allowed == 1
    assert await db.get(Category, "T5-C-SENS") is None


async def test_organizer_history_sample_loads_and_is_idempotent(
    db: AsyncSession, cipher: FieldCipher
) -> None:
    await ingest(db, cipher, IngestKind.DEPARTMENTS, DEPARTMENTS_CSV.read_bytes())
    await ingest(db, cipher, IngestKind.CATEGORIES, CATEGORIES_CSV.read_bytes())

    with HISTORY_CSV.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        header = reader.fieldnames
        assert header is not None
        all_rows = list(reader)

    predicates: list[Callable[[dict[str, str]], bool]] = [
        lambda row: row["status"] == "Submitted",
        lambda row: row["status"] == "In Progress",
        lambda row: row["status"] == "Resolved",
        lambda row: row["status"] == "Closed",
        lambda row: row["status"] == "Closed" and row["sensitive"] == "True",
        lambda row: row["status"] == "Resolved" and row["ai_auto_closed"] == "True",
    ]
    chosen: list[dict[str, str]] = []
    used: set[str] = set()
    for predicate in predicates:
        match = next(row for row in all_rows if predicate(row) and row["grievance_id"] not in used)
        chosen.append(match)
        used.add(match["grievance_id"])
    data = csv_bytes(header, [[row[name] for name in header] for row in chosen], bom=True)

    job = await ingest(db, cipher, IngestKind.HISTORY, data, filename="history.csv")
    assert job.file_kind == "history"
    assert job.rows_ok == len(chosen)
    assert job.rows_rejected == 0
    assert job.errors_json is None

    by_status: dict[str, list[dict[str, str]]] = {}
    for row in chosen:
        by_status.setdefault(row["status"], []).append(row)

    submitted = by_status["Submitted"][0]
    complaint = await db.get(Complaint, submitted["grievance_id"])
    assert complaint is not None
    assert complaint.public_id == submitted["grievance_id"]
    assert complaint.status == "submitted"
    assert complaint.data_origin == "synthetic_demo"
    assert complaint.filed_at == datetime.fromisoformat(submitted["submission_date"]).replace(
        tzinfo=UTC
    )
    assert complaint.sla_due_at == complaint.filed_at + timedelta(days=int(submitted["sla_days"]))
    assert complaint.status_changed_at == complaint.filed_at
    assert complaint.resolved_at is None
    assert complaint.closed_at is None
    assert complaint.urgency == submitted["priority"].lower()
    assert complaint.taluka == submitted["broad_location_taluka"]
    assert complaint.locality == submitted["broad_location_locality"]
    assert complaint.category_id == submitted["category_id"]
    assert complaint.department_id == submitted["department_id"]
    assert complaint.text_masked == mask_text(submitted["complaint_text"])
    assert complaint.text_original_enc != submitted["complaint_text"].encode()
    assert (
        cipher.decrypt(
            complaint.text_key_id,
            complaint.text_original_enc,
            f"complaints.text_original:{complaint.complaint_id}",
        )
        == submitted["complaint_text"]
    )
    assert complaint.sensitive == 0
    assert complaint.identity_hidden == 0
    detail = await db.get(HistoricalDetail, submitted["grievance_id"])
    assert detail is not None
    assert detail.resolution_actor == "NOT_RESOLVED"
    assert detail.resolution_text is None
    assert detail.ai_auto_closed == 0

    resolved = by_status["Resolved"][0]
    complaint = await db.get(Complaint, resolved["grievance_id"])
    assert complaint is not None
    assert complaint.status == "resolved_pending_confirmation"
    assert complaint.resolved_at is not None
    assert complaint.resolved_at == datetime.fromisoformat(resolved["resolution_date"]).replace(
        tzinfo=UTC
    )
    assert complaint.closed_at is None

    closed = by_status["Closed"][-1]
    assert closed["sensitive"] == "True"
    complaint = await db.get(Complaint, closed["grievance_id"])
    assert complaint is not None
    assert complaint.status == "closed"
    assert complaint.sensitive == 1
    assert complaint.identity_hidden == 1
    assert complaint.resolved_at == complaint.closed_at
    detail = await db.get(HistoricalDetail, closed["grievance_id"])
    assert detail is not None
    if closed["resolution_text"]:
        assert detail.resolution_text == mask_text(closed["resolution_text"])
    assert detail.ai_auto_closed == int(closed["ai_auto_closed"] == "True")

    before_count = await db.scalar(select(func.count()).select_from(Complaint))
    before_blob = complaint.text_original_enc
    again = await ingest(db, cipher, IngestKind.HISTORY, data)
    assert again.rows_ok == len(chosen)
    assert again.rows_rejected == 0
    assert await db.scalar(select(func.count()).select_from(Complaint)) == before_count
    assert complaint.text_original_enc == before_blob


async def test_history_row_errors_keep_valid_rows_and_collide_with_live(
    db: AsyncSession, cipher: FieldCipher
) -> None:
    await add_reference_data(db)
    db.add(
        Complaint(
            complaint_id="T5-LIVE",
            public_id="T5-LIVE-PUB",
            language="en",
            input_mode="text",
            text_original_enc=b"x",
            text_key_id="k1",
            text_masked="x",
            status="submitted",
            data_origin="live",
        )
    )
    db.add(
        Complaint(
            complaint_id="T5-OTHER",
            public_id="T5-G-HAS-PUB",
            language="en",
            input_mode="text",
            text_original_enc=b"x",
            text_key_id="k1",
            text_masked="x",
            status="submitted",
            data_origin="live",
        )
    )
    await db.flush()
    first = csv_bytes(
        HISTORY_HEADER,
        [
            history_row(
                "T5-G-SENS-OPEN",
                complaint_text="My phone is 9876543210 and email me@example.com",
                sensitive="True",
                identity_hiding="True",
                status="In Progress",
                resolution_actor="NOT_RESOLVED",
            )
        ],
    )
    job = await ingest(db, cipher, IngestKind.HISTORY, first)
    assert job.rows_ok == 1
    assert job.rows_rejected == 0

    data = csv_bytes(
        HISTORY_HEADER,
        [
            history_row("T5-G-VALID", complaint_text="Valid complaint"),
            history_row("T5-LIVE"),
            history_row("T5-G-HAS-PUB"),
            history_row("T5-G-BAD-STATUS", status="Unknown"),
            history_row("T5-G-NO-RES-DATE", status="Resolved"),
            history_row("T5-G-RES-ON-OPEN", status="In Progress", resolution_date="2025-07-02"),
            history_row(
                "T5-G-RES-BEFORE",
                status="Closed",
                resolution_date="2025-06-30",
            ),
            history_row("T5-G-NO-CAT", category_id="T5-MISSING"),
            history_row("T5-G-NO-DEPT", department_id="T5-MISSING"),
            history_row("T5-G-BAD-ORIGIN", data_origin="LIVE"),
            history_row("T5-G-NO-TEXT", complaint_text=""),
            history_row("T5-G-VALID"),
            # Closing an existing sensitive open complaint is refused by import.
            history_row(
                "T5-G-SENS-OPEN",
                status="Closed",
                resolution_date="2025-07-03",
                resolution_text="Done",
                sensitive="True",
                identity_hiding="True",
            ),
            history_row("T5-G-SHORT")[:3],
        ],
    )

    job = await ingest(db, cipher, IngestKind.HISTORY, data)

    assert job.rows_ok == 1
    expected_rejections = 13
    assert job.rows_rejected == expected_rejections
    errors = job.errors_json or []
    assert [error["row"] for error in errors] == list(range(3, 3 + expected_rejections))
    assert all("T5-" not in error["error"] for error in errors)
    loaded = await db.get(Complaint, "T5-G-VALID")
    assert loaded is not None
    assert loaded.status == "submitted"
    sens = await db.get(Complaint, "T5-G-SENS-OPEN")
    assert sens is not None
    assert sens.status == "in_progress"
    assert sens.sensitive == 1
    assert sens.identity_hidden == 1
    assert sens.text_masked == mask_text("My phone is 9876543210 and email me@example.com")
    assert "me@example.com" not in sens.text_masked
    assert "9876543210" not in sens.text_masked


async def test_history_update_in_place_masks_detail_text(
    db: AsyncSession, cipher: FieldCipher
) -> None:
    await add_reference_data(db)
    first = csv_bytes(HISTORY_HEADER, [history_row("T5-G-UPD")])
    job = await ingest(db, cipher, IngestKind.HISTORY, first)
    assert job.rows_ok == 1
    complaint = await db.get(Complaint, "T5-G-UPD")
    assert complaint is not None
    original_blob = complaint.text_original_enc

    updated = csv_bytes(
        HISTORY_HEADER,
        [
            history_row(
                "T5-G-UPD",
                complaint_text="Updated text with phone 9876543210",
                status="Resolved",
                resolution_date="2025-07-03",
                resolution_text="Called 9876543210 about house no. 12",
                citizen_feedback="Reach me at user@example.com",
                resolution_actor="HUMAN_OFFICER",
                ai_auto_closed="False",
                priority="HIGH",
            )
        ],
    )
    job = await ingest(db, cipher, IngestKind.HISTORY, updated)
    assert job.rows_ok == 1
    assert job.rows_rejected == 0

    complaint = await db.get(Complaint, "T5-G-UPD")
    assert complaint is not None
    assert complaint.status == "resolved_pending_confirmation"
    assert complaint.resolved_at is not None
    assert complaint.urgency == "high"
    assert complaint.text_masked == mask_text("Updated text with phone 9876543210")
    assert complaint.text_original_enc != original_blob
    assert (
        cipher.decrypt(
            complaint.text_key_id,
            complaint.text_original_enc,
            "complaints.text_original:T5-G-UPD",
        )
        == "Updated text with phone 9876543210"
    )
    detail = await db.get(HistoricalDetail, "T5-G-UPD")
    assert detail is not None
    assert detail.resolution_text == mask_text("Called 9876543210 about house no. 12")
    assert detail.citizen_feedback == mask_text("Reach me at user@example.com")
    assert detail.resolution_actor == "HUMAN_OFFICER"
    assert detail.ai_auto_closed == 0


async def test_file_level_errors_create_no_job(db: AsyncSession, cipher: FieldCipher) -> None:
    before = await db.scalar(select(func.count()).select_from(IngestJob))
    cases = [
        (IngestKind.DEPARTMENTS, b""),
        (IngestKind.DEPARTMENTS, b"   \r\n\r\n"),
        (IngestKind.DEPARTMENTS, b"department_id,department_name\r\nD1,\xff\xfe"),
        (IngestKind.DEPARTMENTS, b"department_id,department_name\r\nD1,a\x00b"),
        (IngestKind.DEPARTMENTS, b"department_name\r\nOnly name\r\n"),
        (IngestKind.DEPARTMENTS, b"department_id,department_id\r\nX,X\r\n"),
        (IngestKind.DEPARTMENTS, b'b,c\r\n"unclosed'),
        (IngestKind.CATEGORIES, b"category_id,category\r\nC1,Name\r\n"),
        (
            IngestKind.DEPARTMENTS,
            b"department_id,department_name\r\n" + b"x" * MAX_UPLOAD_BYTES,
        ),
    ]
    for kind, data in cases:
        with pytest.raises(AppError) as caught:
            await ingest(db, cipher, kind, data)
        assert caught.value.code is ErrorCode.VALIDATION_ERROR
        assert caught.value.detail
    assert await db.scalar(select(func.count()).select_from(IngestJob)) == before


async def test_header_only_file_is_an_empty_job(db: AsyncSession, cipher: FieldCipher) -> None:
    data = csv_bytes(["department_id", "department_name", "extra_column"], [])
    job = await ingest(db, cipher, IngestKind.DEPARTMENTS, data)
    assert job.rows_ok == 0
    assert job.rows_rejected == 0
    assert job.errors_json is None
    assert job.filename == "upload.csv"


async def test_clean_filename_drops_paths_and_control_characters() -> None:
    assert clean_filename("../../secret.csv") == "secret.csv"
    assert clean_filename(r"C:\Users\me\file.csv") == "file.csv"
    assert clean_filename("bad\x00name\x07.csv") == "badname.csv"
    assert clean_filename("") == ""
