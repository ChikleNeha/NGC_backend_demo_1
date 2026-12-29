"""CSV ingest for reference data and organiser history (spec 11.1, 13, 18.5).

The caller commits. Rows are validated one at a time and each row is written in its own
savepoint, so a bad row is recorded in the ingest job and never takes the file down.
Rows are upserted by their id: uploading the same file again changes nothing, and a
changed row updates its existing record in place.

Column mapping follows the organiser dataset guide (PROGRESS.md):
- departments: mock_webhook_id -> webhook_id; is_real_contact and notes are ignored.
- categories: default_priority -> priority; responsible_department and policy_note are
  ignored; sensitive categories may not allow auto resolution.
- history: grievance_id is kept unchanged as both complaint_id and public_id; free text
  is encrypted (description) or masked (resolution text, feedback); rows are always
  stored with data_origin synthetic_demo.
"""

import csv
import io
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import insert, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import DecryptionError, FieldCipher, new_ulid
from app.db.models import Category, Complaint, Department, HistoricalDetail, IngestJob
from app.domain.masking import mask_text
from app.domain.state_machine import Status

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_ID_LENGTH = 64
MAX_FILENAME_LENGTH = 255
MAX_SLA_DAYS = 365
PRELOAD_BATCH = 1000
SYNTHETIC_ORIGIN = "synthetic_demo"

TRUE_WORDS = frozenset({"true", "1", "yes", "y"})
FALSE_WORDS = frozenset({"false", "0", "no", "n"})


class IngestKind(StrEnum):
    CATEGORIES = "categories"
    DEPARTMENTS = "departments"
    HISTORY = "history"


# Columns that must be present in the header. Extra columns (the guide's informational
# ones) are ignored.
REQUIRED_COLUMNS: dict[IngestKind, tuple[str, ...]] = {
    IngestKind.DEPARTMENTS: ("department_id", "department_name"),
    IngestKind.CATEGORIES: (
        "category_id",
        "category",
        "responsible_department_id",
        "sla_days",
        "sensitive",
        "identity_hiding",
        "default_priority",
        "auto_resolution_allowed",
    ),
    IngestKind.HISTORY: (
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
    ),
}

# The organiser history CSV has four status labels; map them to the guard table's statuses.
HISTORY_STATUS: dict[str, Status] = {
    "submitted": Status.SUBMITTED,
    "in progress": Status.IN_PROGRESS,
    "resolved": Status.RESOLVED_PENDING_CONFIRMATION,
    "closed": Status.CLOSED,
}


class _RowError(Exception):
    """This row is invalid. The message goes into the job errors and never includes row text."""


def _invalid(detail: str) -> AppError:
    return AppError(ErrorCode.VALIDATION_ERROR, detail)


@dataclass(frozen=True)
class DepartmentRow:
    department_id: str
    name: str
    service_scope: str | None
    jurisdiction_type: str | None
    jurisdiction_mapping: str | None
    contact_email_demo: str | None
    contact_channel: str | None
    webhook_id: str | None


@dataclass(frozen=True)
class CategoryRow:
    category_id: str
    category: str
    subcategory: str | None
    responsible_department_id: str
    default_assignee: str | None
    sla_days: int
    sensitive: bool
    identity_hiding: bool
    priority: str | None
    auto_resolution_allowed: bool


@dataclass(frozen=True)
class HistoryRow:
    grievance_id: str
    complaint_text: str
    category_id: str | None
    department_id: str | None
    taluka: str | None
    locality: str | None
    filed_at: datetime
    resolved_at: datetime | None
    status: Status
    sla_days: int
    sensitive: bool
    identity_hiding: bool
    priority: str | None
    ai_auto_closed: bool
    resolution_text: str | None
    citizen_feedback: str | None
    resolution_actor: str | None


def _text(row: dict[str, str], name: str) -> str | None:
    value = row.get(name, "").strip()
    return value or None


def _required_text(row: dict[str, str], name: str) -> str:
    value = _text(row, name)
    if value is None:
        raise _RowError(f"{name} is required.")
    return value


def _required_id(row: dict[str, str], name: str) -> str:
    value = _required_text(row, name)
    if len(value) > MAX_ID_LENGTH:
        raise _RowError(f"{name} is too long.")
    return value


def _optional_id(row: dict[str, str], name: str) -> str | None:
    value = _text(row, name)
    if value is not None and len(value) > MAX_ID_LENGTH:
        raise _RowError(f"{name} is too long.")
    return value


def _flag(row: dict[str, str], name: str) -> bool:
    raw = _text(row, name)
    if raw is None:
        raise _RowError(f"{name} is required.")
    lowered = raw.lower()
    if lowered in TRUE_WORDS:
        return True
    if lowered in FALSE_WORDS:
        return False
    raise _RowError(f"{name} must be true or false.")


def _whole_number(row: dict[str, str], name: str, *, low: int, high: int) -> int:
    raw = _text(row, name)
    if raw is None:
        raise _RowError(f"{name} is required.")
    try:
        value = int(raw)
    except ValueError:
        raise _RowError(f"{name} must be a whole number.") from None
    if not low <= value <= high:
        raise _RowError(f"{name} must be between {low} and {high}.")
    return value


def _timestamp(row: dict[str, str], name: str, *, required: bool) -> datetime | None:
    raw = _text(row, name)
    if raw is None:
        if required:
            raise _RowError(f"{name} is required.")
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise _RowError(f"{name} must be an ISO date.") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_department(row: dict[str, str]) -> DepartmentRow:
    return DepartmentRow(
        department_id=_required_id(row, "department_id"),
        name=_required_text(row, "department_name"),
        service_scope=_text(row, "service_scope"),
        jurisdiction_type=_text(row, "jurisdiction_type"),
        jurisdiction_mapping=_text(row, "jurisdiction_mapping"),
        contact_email_demo=_text(row, "contact_email_demo"),
        contact_channel=_text(row, "contact_channel"),
        webhook_id=_text(row, "mock_webhook_id"),
    )


def _parse_category(row: dict[str, str]) -> CategoryRow:
    sensitive = _flag(row, "sensitive")
    auto_resolution_allowed = _flag(row, "auto_resolution_allowed")
    if sensitive and auto_resolution_allowed:
        raise _RowError("A sensitive category cannot allow auto resolution.")
    priority = _text(row, "default_priority")
    return CategoryRow(
        category_id=_required_id(row, "category_id"),
        category=_required_text(row, "category"),
        subcategory=_text(row, "subcategory"),
        responsible_department_id=_required_id(row, "responsible_department_id"),
        default_assignee=_text(row, "default_assignee"),
        sla_days=_whole_number(row, "sla_days", low=1, high=MAX_SLA_DAYS),
        sensitive=sensitive,
        identity_hiding=_flag(row, "identity_hiding"),
        priority=priority.lower() if priority else None,
        auto_resolution_allowed=auto_resolution_allowed,
    )


def _parse_history(row: dict[str, str]) -> HistoryRow:
    filed_at = _timestamp(row, "submission_date", required=True)
    if filed_at is None:  # required=True raises, so this only satisfies the type checker
        raise _RowError("submission_date is required.")
    status_raw = _text(row, "status")
    if status_raw is None:
        raise _RowError("status is required.")
    status_key = " ".join(status_raw.lower().replace("-", " ").replace("_", " ").split())
    status = HISTORY_STATUS.get(status_key)
    if status is None:
        raise _RowError("Unknown status.")

    resolved_at = _timestamp(row, "resolution_date", required=False)
    closed_like = status in (Status.RESOLVED_PENDING_CONFIRMATION, Status.CLOSED)
    if closed_like and resolved_at is None:
        raise _RowError("resolution_date is required for a resolved or closed status.")
    if not closed_like and resolved_at is not None:
        raise _RowError("An open status cannot have a resolution_date.")
    if resolved_at is not None and resolved_at < filed_at:
        raise _RowError("resolution_date cannot be before submission_date.")

    origin = _text(row, "data_origin")
    if origin is not None:
        normalized = "_".join(origin.lower().replace("-", " ").replace("_", " ").split())
        if normalized != SYNTHETIC_ORIGIN:
            raise _RowError("data_origin must be synthetic_demo.")

    priority = _text(row, "priority")
    return HistoryRow(
        grievance_id=_required_id(row, "grievance_id"),
        complaint_text=_required_text(row, "complaint_text"),
        category_id=_optional_id(row, "category_id"),
        department_id=_optional_id(row, "department_id"),
        taluka=_text(row, "broad_location_taluka"),
        locality=_text(row, "broad_location_locality"),
        filed_at=filed_at,
        resolved_at=resolved_at,
        status=status,
        sla_days=_whole_number(row, "sla_days", low=1, high=MAX_SLA_DAYS),
        sensitive=_flag(row, "sensitive"),
        identity_hiding=_flag(row, "identity_hiding"),
        priority=priority.lower() if priority else None,
        ai_auto_closed=_flag(row, "ai_auto_closed"),
        resolution_text=_text(row, "resolution_text"),
        citizen_feedback=_text(row, "citizen_feedback"),
        resolution_actor=_text(row, "resolution_actor"),
    )


def _read_rows(data: bytes, kind: IngestKind) -> tuple[list[str], list[tuple[int, list[str]]]]:
    """Decode the file and check its header. Raises AppError for file level problems."""
    if len(data) > MAX_UPLOAD_BYTES:
        raise _invalid("The file is larger than 10 MB.")
    if not data:
        raise _invalid("The file is empty.")
    if b"\x00" in data:
        raise _invalid("The file is not a CSV text file.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _invalid("The file must be UTF-8 CSV.") from None

    header: list[str] | None = None
    records: list[tuple[int, list[str]]] = []
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        for cells in reader:
            if not any(cell.strip() for cell in cells):
                continue  # blank line
            if header is None:
                header = [cell.strip().lower() for cell in cells]
            else:
                records.append((reader.line_num, cells))
    except csv.Error:
        raise _invalid("The CSV is malformed.") from None

    if header is None:
        raise _invalid("The CSV has no header row.")
    if len(set(header)) != len(header):
        raise _invalid("The CSV header has duplicate columns.")
    missing = [name for name in REQUIRED_COLUMNS[kind] if name not in header]
    if missing:
        raise _invalid("Missing CSV columns: " + ", ".join(missing) + ".")
    return header, records


def _assign(target: object, values: dict[str, Any]) -> bool:
    """Set only what changed; return whether anything did."""
    changed = False
    for name, value in values.items():
        if getattr(target, name) != value:
            setattr(target, name, value)
            changed = True
    return changed


async def _department_writer(db: AsyncSession) -> Callable[[DepartmentRow], Awaitable[bool]]:
    existing = {row.department_id: row for row in await db.scalars(select(Department))}
    seen: set[str] = set()

    async def apply(values: DepartmentRow) -> bool:
        if values.department_id in seen:
            raise _RowError("Duplicate department_id in the file.")
        seen.add(values.department_id)
        row = existing.get(values.department_id)
        if row is None:
            # `active` is not in the CSV, so re-ingest never reactivates a department.
            row = Department(
                department_id=values.department_id,
                name=values.name,
                service_scope=values.service_scope,
                jurisdiction_type=values.jurisdiction_type,
                jurisdiction_mapping=values.jurisdiction_mapping,
                contact_email_demo=values.contact_email_demo,
                contact_channel=values.contact_channel,
                webhook_id=values.webhook_id,
            )
            db.add(row)
            existing[values.department_id] = row
            return True
        return _assign(
            row,
            {
                "name": values.name,
                "service_scope": values.service_scope,
                "jurisdiction_type": values.jurisdiction_type,
                "jurisdiction_mapping": values.jurisdiction_mapping,
                "contact_email_demo": values.contact_email_demo,
                "contact_channel": values.contact_channel,
                "webhook_id": values.webhook_id,
            },
        )

    return apply


async def _category_writer(db: AsyncSession) -> Callable[[CategoryRow], Awaitable[bool]]:
    existing = {row.category_id: row for row in await db.scalars(select(Category))}
    departments = set(await db.scalars(select(Department.department_id)))
    seen: set[str] = set()

    async def apply(values: CategoryRow) -> bool:
        if values.category_id in seen:
            raise _RowError("Duplicate category_id in the file.")
        seen.add(values.category_id)
        if values.responsible_department_id not in departments:
            raise _RowError("Unknown responsible_department_id.")
        fields: dict[str, Any] = {
            "category": values.category,
            "subcategory": values.subcategory,
            "responsible_department_id": values.responsible_department_id,
            "default_assignee": values.default_assignee,
            "sla_days": values.sla_days,
            "sensitive": int(values.sensitive),
            "identity_hiding": int(values.identity_hiding),
            "priority": values.priority,
            "auto_resolution_allowed": int(values.auto_resolution_allowed),
        }
        row = existing.get(values.category_id)
        if row is None:
            row = Category(category_id=values.category_id, **fields)
            db.add(row)
            existing[values.category_id] = row
            return True
        return _assign(row, fields)

    return apply


def _text_context(complaint_id: str) -> str:
    return f"complaints.text_original:{complaint_id}"


def _complaint_fields(values: HistoryRow) -> dict[str, Any]:
    resolved = values.status in (Status.RESOLVED_PENDING_CONFIRMATION, Status.CLOSED)
    resolved_at = values.resolved_at if resolved else None
    return {
        "category_id": values.category_id,
        "department_id": values.department_id,
        "taluka": values.taluka,
        "locality": values.locality,
        "sensitive": int(values.sensitive),
        "identity_hidden": int(values.identity_hiding),
        "urgency": values.priority,
        "status": values.status.value,
        "status_changed_at": resolved_at or values.filed_at,
        "sla_due_at": values.filed_at + timedelta(days=values.sla_days),
        "filed_at": values.filed_at,
        "resolved_at": resolved_at,
        "closed_at": resolved_at if values.status is Status.CLOSED else None,
        "data_origin": SYNTHETIC_ORIGIN,
    }


def _detail_fields(values: HistoryRow) -> dict[str, Any]:
    # History detail has no encrypted column, so free text is masked before storage.
    return {
        "resolution_text": mask_text(values.resolution_text) if values.resolution_text else None,
        "citizen_feedback": (
            mask_text(values.citizen_feedback) if values.citizen_feedback else None
        ),
        "resolution_actor": values.resolution_actor,
        "ai_auto_closed": int(values.ai_auto_closed),
    }


def _new_history_values(values: HistoryRow, cipher: FieldCipher) -> dict[str, Any]:
    encrypted = cipher.encrypt(values.complaint_text, _text_context(values.grievance_id))
    return {
        "complaint_id": values.grievance_id,
        "public_id": values.grievance_id,
        "language": "en",
        "input_mode": "text",
        "text_original_enc": encrypted.blob,
        "text_key_id": encrypted.key_id,
        "text_masked": mask_text(values.complaint_text),
        **_complaint_fields(values),
    }


def _same_plaintext(complaint: Complaint, text: str, cipher: FieldCipher) -> bool:
    try:
        existing = cipher.decrypt(
            complaint.text_key_id,
            complaint.text_original_enc,
            _text_context(complaint.complaint_id),
        )
    except DecryptionError:
        return False
    return existing == text


def _update_history_complaint(
    complaint: Complaint, values: HistoryRow, cipher: FieldCipher
) -> bool:
    changed = _assign(complaint, _complaint_fields(values))
    if _same_plaintext(complaint, values.complaint_text, cipher):
        return changed
    encrypted = cipher.encrypt(values.complaint_text, _text_context(complaint.complaint_id))
    complaint.text_original_enc = encrypted.blob
    complaint.text_key_id = encrypted.key_id
    complaint.text_masked = mask_text(values.complaint_text)
    return True


def _ids_in(header: list[str], records: list[tuple[int, list[str]]], column: str) -> list[str]:
    index = header.index(column)
    found: set[str] = set()
    for _, cells in records:
        if len(cells) > index:
            value = cells[index].strip()
            if 0 < len(value) <= MAX_ID_LENGTH:
                found.add(value)
    return sorted(found)


async def _preload_history(
    db: AsyncSession, ids: list[str]
) -> tuple[dict[str, Complaint], set[str], dict[str, HistoricalDetail]]:
    complaints: dict[str, Complaint] = {}
    public_ids: set[str] = set()
    details: dict[str, HistoricalDetail] = {}
    for start in range(0, len(ids), PRELOAD_BATCH):
        batch = ids[start : start + PRELOAD_BATCH]
        for complaint in await db.scalars(
            select(Complaint).where(Complaint.complaint_id.in_(batch))
        ):
            complaints[complaint.complaint_id] = complaint
        for complaint_id in await db.scalars(
            select(Complaint.complaint_id).where(Complaint.public_id.in_(batch))
        ):
            public_ids.add(complaint_id)
        for detail in await db.scalars(
            select(HistoricalDetail).where(HistoricalDetail.complaint_id.in_(batch))
        ):
            details[detail.complaint_id] = detail
    return complaints, public_ids, details


async def _history_writer(
    db: AsyncSession, cipher: FieldCipher, ids: list[str]
) -> Callable[[HistoryRow], Awaitable[bool]]:
    loaded = await _preload_history(db, ids)
    existing, public_ids, details = loaded
    categories = set(await db.scalars(select(Category.category_id)))
    departments = set(await db.scalars(select(Department.department_id)))
    seen: set[str] = set()

    async def apply(values: HistoryRow) -> bool:
        gid = values.grievance_id
        if gid in seen:
            raise _RowError("Duplicate grievance_id in the file.")
        seen.add(gid)
        if values.category_id is not None and values.category_id not in categories:
            raise _RowError("Unknown category_id.")
        if values.department_id is not None and values.department_id not in departments:
            raise _RowError("Unknown department_id.")

        complaint = existing.get(gid)
        if complaint is None:
            if gid in public_ids:
                raise _RowError("This grievance_id is already used by another complaint.")
            # New rows go in as one INSERT each: no ORM flush cost, and the savepoint
            # around this row still contains any database error.
            await db.execute(insert(Complaint).values(**_new_history_values(values, cipher)))
            await db.execute(
                insert(HistoricalDetail).values(complaint_id=gid, **_detail_fields(values))
            )
            return False

        if complaint.data_origin != SYNTHETIC_ORIGIN:
            raise _RowError("A live complaint already uses this grievance_id.")
        # The database refuses this update too; reject the row before it can abort the commit.
        if (
            values.status is Status.CLOSED
            and complaint.status != Status.CLOSED.value
            and (complaint.sensitive or values.sensitive)
        ):
            raise _RowError("A sensitive complaint cannot be closed by import.")

        changed = _update_history_complaint(complaint, values, cipher)
        detail_fields = _detail_fields(values)
        existing_detail = details.get(gid)
        if existing_detail is None:
            details[gid] = HistoricalDetail(complaint_id=gid, **detail_fields)
            db.add(details[gid])
            return True
        return _assign(existing_detail, detail_fields) or changed

    return apply


async def _write_rows[RowT](
    db: AsyncSession,
    header: list[str],
    records: list[tuple[int, list[str]]],
    parse: Callable[[dict[str, str]], RowT],
    apply: Callable[[RowT], Awaitable[bool]],
) -> tuple[int, list[dict[str, Any]]]:
    rows_ok = 0
    errors: list[dict[str, Any]] = []
    for line, cells in records:
        try:
            if len(cells) != len(header):
                raise _RowError(f"Expected {len(header)} fields, got {len(cells)}.")
            values = parse(dict(zip(header, (cell.strip() for cell in cells), strict=True)))
        except _RowError as exc:
            errors.append({"row": line, "error": str(exc)})
            continue
        try:
            async with db.begin_nested():
                if await apply(values):
                    await db.flush()
        except _RowError as exc:
            errors.append({"row": line, "error": str(exc)})
        except SQLAlchemyError:
            errors.append({"row": line, "error": "The database rejected this row."})
        else:
            rows_ok += 1
    return rows_ok, errors


def clean_filename(filename: str) -> str:
    """Keep only a printable base name, never a client supplied path. Empty if nothing is left."""
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in name if char.isprintable()).strip()
    return name[:MAX_FILENAME_LENGTH]


async def ingest_csv(
    db: AsyncSession,
    *,
    kind: IngestKind,
    filename: str,
    data: bytes,
    cipher: FieldCipher,
    created_by: str | None,
) -> IngestJob:
    """Validate and load one CSV, then record the job. The caller commits."""
    header, records = _read_rows(data, kind)
    if kind is IngestKind.DEPARTMENTS:
        rows_ok, errors = await _write_rows(
            db, header, records, _parse_department, await _department_writer(db)
        )
    elif kind is IngestKind.CATEGORIES:
        rows_ok, errors = await _write_rows(
            db, header, records, _parse_category, await _category_writer(db)
        )
    else:
        ids = _ids_in(header, records, "grievance_id")
        rows_ok, errors = await _write_rows(
            db, header, records, _parse_history, await _history_writer(db, cipher, ids)
        )

    job = IngestJob(
        job_id=new_ulid(),
        file_kind=kind.value,
        filename=clean_filename(filename) or "upload.csv",
        rows_ok=rows_ok,
        rows_rejected=len(errors),
        errors_json=errors or None,
        created_by=created_by,
    )
    db.add(job)
    await db.flush()
    return job
