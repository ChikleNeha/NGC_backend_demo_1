"""Versioned policy snapshots, validation and the effective policy resolver (Ext1 / A3).

A snapshot is four UTF-8 (BOM) CSV files: departments, categories, local rules and
field definitions. Validation is pure and returns structured errors with no row text or
citizen data. Activation is one transaction guarded by a policy-head lock and a unique
active-version index.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import new_ulid
from app.db.models import (
    PolicyCategory,
    PolicyDepartment,
    PolicyField,
    PolicyLocalRule,
    PolicyVersion,
)
from app.domain.audit import append_event
from app.domain.clock import business_now, real_now

MAX_POLICY_FILE_BYTES = 10 * 1024 * 1024
CACHE_PREFIX = "cc:ref:categories:"
CACHE_TTL_SECONDS = 300
DEFAULT_ESCALATION_HOURS = (24, 12)

BOM = b"\xef\xbb\xbf"

# Supplied Nanded district talukas. Local rule references outside this set are rejected.
KNOWN_TALUKAS = frozenset(
    {
        "Ardhapur",
        "Bhokar",
        "Biloli",
        "Degloor",
        "Dharmabad",
        "Hadgaon",
        "Himayatnagar",
        "Kandhar",
        "Kinwat",
        "Loha",
        "Mahur",
        "Mudkhed",
        "Mukhed",
        "Naigaon",
        "Nanded",
        "Umri",
    }
)

FILE_STEMS: dict[str, str] = {
    "department_directory": "department_directory.csv",
    "grievance_category_master": "grievance_category_master.csv",
    "local_rules": "local_rules.csv",
    "fields": "fields.csv",
}
STEM_ALIASES: dict[str, str] = {
    "departments": "department_directory",
    "categories": "grievance_category_master",
    "grievance_categories": "grievance_category_master",
    "rules": "local_rules",
}

DEPARTMENT_REQUIRED = ("department_id", "department_name")
DEPARTMENT_COLUMNS = frozenset(
    {
        "department_id",
        "department_name",
        "service_scope",
        "jurisdiction_type",
        "jurisdiction_mapping",
        "contact_email_demo",
        "contact_channel",
        "mock_webhook_id",
        "is_real_contact",
        "notes",
    }
)
CATEGORY_REQUIRED = (
    "category_id",
    "category",
    "responsible_department_id",
    "sla_days",
    "sensitive",
    "identity_hiding",
    "default_priority",
    "auto_resolution_allowed",
)
CATEGORY_COLUMNS = frozenset(
    {
        "category_id",
        "category",
        "subcategory",
        "responsible_department_id",
        "responsible_department",
        "default_assignee",
        "sla_days",
        "sensitive",
        "identity_hiding",
        "default_priority",
        "auto_resolution_allowed",
        "policy_note",
        "required_fields",
        "evidence_mode",
        "escalation_hours",
    }
)
LOCAL_RULE_REQUIRED = (
    "category_id",
    "taluka",
    "department_id",
    "sla_days",
    "require_review",
)
LOCAL_RULE_COLUMNS = frozenset(LOCAL_RULE_REQUIRED)
FIELD_REQUIRED = ("field_id", "prompt", "type")
FIELD_COLUMNS = frozenset({"field_id", "prompt", "type", "constraint"})

EVIDENCE_MODES = frozenset({"before_after", "officer_note"})
FIELD_TYPES = frozenset({"text", "integer", "boolean", "enum"})
INTEGER_RANGE = re.compile(r"^(-?\d+)\.\.(-?\d+)$")
ESCALATION = re.compile(r"^([1-9]\d*)\|([1-9]\d*)$")


@dataclass(frozen=True)
class PolicyError:
    file: str
    row: int | None
    column: str | None
    code: str
    message: str

    def to_json(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "row": self.row,
            "column": self.column,
            "code": self.code,
            "message": self.message,
        }


@dataclass(frozen=True)
class PolicyDepartmentRecord:
    department_id: str
    department_name: str
    service_scope: str | None
    jurisdiction_type: str | None
    jurisdiction_mapping: str | None
    contact_email_demo: str | None
    contact_channel: str | None
    mock_webhook_id: str | None
    is_real_contact: bool
    notes: str | None
    row: int = field(default=0, compare=False, repr=False)


@dataclass(frozen=True)
class PolicyCategoryRecord:
    category_id: str
    category: str
    subcategory: str | None
    responsible_department_id: str
    responsible_department: str | None
    default_assignee: str | None
    sla_days: int
    sensitive: bool
    identity_hiding: bool
    default_priority: str | None
    auto_resolution_allowed: bool
    policy_note: str | None
    required_fields: tuple[str, ...]
    evidence_mode: str | None
    escalation_hours: str | None
    row: int = field(default=0, compare=False, repr=False)


@dataclass(frozen=True)
class PolicyLocalRuleRecord:
    category_id: str
    taluka: str
    department_id: str
    sla_days: int
    require_review: bool
    row: int = field(default=0, compare=False, repr=False)


@dataclass(frozen=True)
class PolicyFieldRecord:
    field_id: str
    prompt: str
    type: str
    constraint: str | None
    row: int = field(default=0, compare=False, repr=False)


@dataclass(frozen=True)
class Snapshot:
    version: int
    departments: tuple[PolicyDepartmentRecord, ...] = ()
    categories: tuple[PolicyCategoryRecord, ...] = ()
    local_rules: tuple[PolicyLocalRuleRecord, ...] = ()
    fields: tuple[PolicyFieldRecord, ...] = ()
    parse_errors: tuple[PolicyError, ...] = ()

    def with_errors(self, errors: Sequence[PolicyError]) -> Snapshot:
        return replace(self, parse_errors=self.parse_errors + tuple(errors))


@dataclass(frozen=True)
class ApplyResult:
    policy_version_id: str
    version: int
    status: str
    content_hash: str
    activated_at: datetime | None
    re_evaluated: int = 0
    errors: tuple[PolicyError, ...] = ()

    @property
    def rejected(self) -> bool:
        return self.status == "rejected"


@dataclass(frozen=True)
class FieldDefinition:
    field_id: str
    prompt: str
    type: str
    constraint: str | None

    def to_json(self) -> dict[str, str | None]:
        return {
            "field_id": self.field_id,
            "prompt": self.prompt,
            "type": self.type,
            "constraint": self.constraint,
        }


@dataclass(frozen=True)
class EffectivePolicy:
    policy_version_id: str
    department_id: str
    department_name: str | None
    assignee: str | None
    sla_days: int
    due_rule: str
    sensitive: bool
    identity_hiding: bool
    auto_resolution_allowed: bool
    require_review: bool
    required_fields: tuple[str, ...]
    evidence_mode: str | None
    escalation_hours: tuple[int, int]
    field_definitions: tuple[FieldDefinition, ...]

    def due_date(self, filed_at: datetime) -> datetime:
        """Due date is the original filing time plus the effective SLA in calendar days."""
        return filed_at + timedelta(days=self.sla_days)


def _error(
    errors: list[PolicyError],
    file: str,
    row: int | None,
    column: str | None,
    code: str,
    message: str,
) -> None:
    errors.append(PolicyError(file=file, row=row, column=column, code=code, message=message))


def _optional(raw: str | None) -> str | None:
    if raw is None:
        return None
    value = raw.strip()
    return value or None


def _required(raw: str | None) -> str | None:
    return _optional(raw)


def _bool(
    raw: str | None,
    file: str,
    row: int,
    column: str,
    errors: list[PolicyError],
) -> bool | None:
    if raw == "True":
        return True
    if raw == "False":
        return False
    _error(errors, file, row, column, "bad_boolean", "Use True or False.")
    return None


def _integer(
    raw: str | None,
    file: str,
    row: int,
    column: str,
    errors: list[PolicyError],
    *,
    positive: bool,
) -> int | None:
    value_text = _optional(raw)
    if value_text is None:
        _error(errors, file, row, column, "bad_type", "A whole number is required.")
        return None
    try:
        value = int(value_text)
    except ValueError:
        _error(errors, file, row, column, "bad_type", "A whole number is required.")
        return None
    if positive and value <= 0:
        _error(errors, file, row, column, "nonpositive_sla", "The value must be positive.")
        return None
    return value


def _decode_table(
    data: bytes,
    file: str,
    required: tuple[str, ...],
    allowed: frozenset[str],
    errors: list[PolicyError],
) -> tuple[list[str], list[tuple[int, dict[str, str]]]] | None:
    if len(data) > MAX_POLICY_FILE_BYTES:
        _error(errors, file, None, None, "content_too_large", "The file is too large.")
        return None
    payload = data[len(BOM) :] if data.startswith(BOM) else data
    try:
        text_value = payload.decode("utf-8")
    except UnicodeDecodeError:
        _error(errors, file, None, None, "bad_encoding", "The CSV must be UTF-8 encoded.")
        return None
    if "\x00" in text_value:
        _error(errors, file, None, None, "bad_encoding", "The CSV must be a text file.")
        return None

    header: list[str] | None = None
    rows: list[tuple[int, dict[str, str]]] = []
    reader = csv.reader(io.StringIO(text_value, newline=""), strict=True)
    try:
        for cells in reader:
            if not any(cell.strip() for cell in cells):
                continue
            if header is None:
                header = [cell.strip() for cell in cells]
                if len(set(header)) != len(header):
                    _error(errors, file, 1, None, "bad_header", "The header has duplicate columns.")
                    return None
                missing = [name for name in required if name not in header]
                extra = [name for name in header if name not in allowed]
                if missing or extra:
                    _error(
                        errors,
                        file,
                        1,
                        None,
                        "bad_header",
                        "The CSV header does not match the policy format.",
                    )
                    return None
                continue
            line = reader.line_num
            if len(cells) != len(header):
                _error(
                    errors,
                    file,
                    line,
                    None,
                    "bad_header",
                    "The row has the wrong number of columns.",
                )
                continue
            rows.append((line, dict(zip(header, cells, strict=True))))
    except csv.Error:
        _error(errors, file, None, None, "bad_header", "The CSV is malformed.")
        return None
    if header is None:
        _error(errors, file, None, None, "bad_header", "The CSV has no header row.")
        return None
    return header, rows


def _parse_departments(
    data: bytes, file: str, errors: list[PolicyError]
) -> tuple[PolicyDepartmentRecord, ...]:
    decoded = _decode_table(data, file, DEPARTMENT_REQUIRED, DEPARTMENT_COLUMNS, errors)
    if decoded is None:
        return ()
    _, rows = decoded
    records: list[PolicyDepartmentRecord] = []
    seen: set[str] = set()
    for line, row in rows:
        before = len(errors)
        department_id = _required(row.get("department_id"))
        if department_id is None:
            _error(errors, file, line, "department_id", "bad_type", "A department id is required.")
        department_name = _required(row.get("department_name"))
        if department_name is None:
            _error(
                errors,
                file,
                line,
                "department_name",
                "bad_type",
                "A department name is required.",
            )
        is_real_contact = False
        if "is_real_contact" in row:
            parsed_bool = _bool(row.get("is_real_contact"), file, line, "is_real_contact", errors)
            if parsed_bool is not None:
                is_real_contact = parsed_bool
        if department_id is not None:
            if department_id in seen:
                _error(
                    errors,
                    file,
                    line,
                    "department_id",
                    "duplicate_key",
                    "Duplicate department id.",
                )
            else:
                seen.add(department_id)
        if len(errors) != before or department_id is None or department_name is None:
            continue
        records.append(
            PolicyDepartmentRecord(
                department_id=department_id,
                department_name=department_name,
                service_scope=_optional(row.get("service_scope")),
                jurisdiction_type=_optional(row.get("jurisdiction_type")),
                jurisdiction_mapping=_optional(row.get("jurisdiction_mapping")),
                contact_email_demo=_optional(row.get("contact_email_demo")),
                contact_channel=_optional(row.get("contact_channel")),
                mock_webhook_id=_optional(row.get("mock_webhook_id")),
                is_real_contact=is_real_contact,
                notes=_optional(row.get("notes")),
                row=line,
            )
        )
    return tuple(records)


def _parse_categories(
    data: bytes, file: str, errors: list[PolicyError]
) -> tuple[PolicyCategoryRecord, ...]:
    decoded = _decode_table(data, file, CATEGORY_REQUIRED, CATEGORY_COLUMNS, errors)
    if decoded is None:
        return ()
    _, rows = decoded
    records: list[PolicyCategoryRecord] = []
    seen: set[str] = set()
    for line, row in rows:
        before = len(errors)
        category_id = _required(row.get("category_id"))
        if category_id is None:
            _error(errors, file, line, "category_id", "bad_type", "A category id is required.")
        category = _required(row.get("category"))
        if category is None:
            _error(errors, file, line, "category", "bad_type", "A category name is required.")
        department_id = _required(row.get("responsible_department_id"))
        if department_id is None:
            _error(
                errors,
                file,
                line,
                "responsible_department_id",
                "bad_type",
                "A department id is required.",
            )
        sla_days = _integer(row.get("sla_days"), file, line, "sla_days", errors, positive=True)
        sensitive = _bool(row.get("sensitive"), file, line, "sensitive", errors)
        identity_hiding = _bool(row.get("identity_hiding"), file, line, "identity_hiding", errors)
        auto = _bool(
            row.get("auto_resolution_allowed"),
            file,
            line,
            "auto_resolution_allowed",
            errors,
        )

        required_fields: tuple[str, ...] = ()
        raw_required = row.get("required_fields")
        if raw_required is not None and raw_required != "":
            parts = raw_required.split("|")
            if any(part == "" for part in parts) or len(set(parts)) != len(parts):
                _error(
                    errors,
                    file,
                    line,
                    "required_fields",
                    "bad_required_fields",
                    "required_fields must be a list of field ids separated by |.",
                )
            else:
                required_fields = tuple(parts)

        evidence_mode = _optional(row.get("evidence_mode"))
        if evidence_mode is not None and evidence_mode not in EVIDENCE_MODES:
            _error(
                errors,
                file,
                line,
                "evidence_mode",
                "bad_constraint",
                "Unknown evidence mode.",
            )
            evidence_mode = None

        escalation_hours = _optional(row.get("escalation_hours"))
        if escalation_hours is not None and not ESCALATION.fullmatch(escalation_hours):
            _error(
                errors,
                file,
                line,
                "escalation_hours",
                "bad_constraint",
                "escalation_hours must look like a|b with positive whole numbers.",
            )
            escalation_hours = None

        if category_id is not None:
            if category_id in seen:
                _error(errors, file, line, "category_id", "duplicate_key", "Duplicate category id.")
            else:
                seen.add(category_id)
        if (
            len(errors) != before
            or category_id is None
            or category is None
            or department_id is None
            or sla_days is None
            or sensitive is None
            or identity_hiding is None
            or auto is None
        ):
            continue
        records.append(
            PolicyCategoryRecord(
                category_id=category_id,
                category=category,
                subcategory=_optional(row.get("subcategory")),
                responsible_department_id=department_id,
                responsible_department=_optional(row.get("responsible_department")),
                default_assignee=_optional(row.get("default_assignee")),
                sla_days=sla_days,
                sensitive=sensitive,
                identity_hiding=identity_hiding,
                default_priority=_optional(row.get("default_priority")),
                auto_resolution_allowed=auto,
                policy_note=_optional(row.get("policy_note")),
                required_fields=required_fields,
                evidence_mode=evidence_mode,
                escalation_hours=escalation_hours,
                row=line,
            )
        )
    return tuple(records)


def _parse_local_rules(
    data: bytes, file: str, errors: list[PolicyError]
) -> tuple[PolicyLocalRuleRecord, ...]:
    decoded = _decode_table(data, file, LOCAL_RULE_REQUIRED, LOCAL_RULE_COLUMNS, errors)
    if decoded is None:
        return ()
    _, rows = decoded
    records: list[PolicyLocalRuleRecord] = []
    seen: set[tuple[str, str]] = set()
    for line, row in rows:
        before = len(errors)
        category_id = _required(row.get("category_id"))
        if category_id is None:
            _error(errors, file, line, "category_id", "bad_type", "A category id is required.")
        taluka = _required(row.get("taluka"))
        if taluka is None:
            _error(errors, file, line, "taluka", "bad_type", "A taluka is required.")
        department_id = _required(row.get("department_id"))
        if department_id is None:
            _error(errors, file, line, "department_id", "bad_type", "A department id is required.")
        sla_days = _integer(row.get("sla_days"), file, line, "sla_days", errors, positive=True)
        require_review = _bool(row.get("require_review"), file, line, "require_review", errors)
        if category_id is not None and taluka is not None:
            key = (category_id, taluka)
            if key in seen:
                _error(
                    errors,
                    file,
                    line,
                    "category_id",
                    "duplicate_local_rule",
                    "Duplicate category and taluka local rule.",
                )
            else:
                seen.add(key)
        if (
            len(errors) != before
            or category_id is None
            or taluka is None
            or department_id is None
            or sla_days is None
            or require_review is None
        ):
            continue
        records.append(
            PolicyLocalRuleRecord(
                category_id=category_id,
                taluka=taluka,
                department_id=department_id,
                sla_days=sla_days,
                require_review=require_review,
                row=line,
            )
        )
    return tuple(records)


def _parse_field_constraint(
    field_type: str,
    constraint: str | None,
    file: str,
    line: int,
    errors: list[PolicyError],
) -> None:
    if field_type == "text":
        if constraint is not None:
            _error(errors, file, line, "constraint", "bad_constraint", "text takes no constraint.")
    elif field_type == "integer":
        if constraint is None:
            _error(
                errors,
                file,
                line,
                "constraint",
                "bad_constraint",
                "integer needs an a..b constraint.",
            )
            return
        match = INTEGER_RANGE.fullmatch(constraint)
        if not match or int(match.group(1)) > int(match.group(2)):
            _error(
                errors,
                file,
                line,
                "constraint",
                "bad_constraint",
                "integer constraint must be a..b with a <= b.",
            )
    elif field_type == "boolean":
        if constraint is not None:
            _error(
                errors, file, line, "constraint", "bad_constraint", "boolean takes no constraint."
            )
    elif field_type == "enum":
        if constraint is None:
            _error(
                errors,
                file,
                line,
                "constraint",
                "bad_constraint",
                "enum needs a list separated by |.",
            )
            return
        options = constraint.split("|")
        if any(option == "" for option in options) or len(set(options)) != len(options):
            _error(
                errors,
                file,
                line,
                "constraint",
                "bad_constraint",
                "enum options must be unique and non-empty.",
            )


def _parse_fields(
    data: bytes, file: str, errors: list[PolicyError]
) -> tuple[PolicyFieldRecord, ...]:
    decoded = _decode_table(data, file, FIELD_REQUIRED, FIELD_COLUMNS, errors)
    if decoded is None:
        return ()
    _, rows = decoded
    records: list[PolicyFieldRecord] = []
    seen: set[str] = set()
    for line, row in rows:
        before = len(errors)
        field_id = _required(row.get("field_id"))
        if field_id is None:
            _error(errors, file, line, "field_id", "bad_type", "A field id is required.")
        prompt_raw = row.get("prompt")
        prompt = prompt_raw if prompt_raw is not None and prompt_raw.strip() else None
        if prompt is None:
            _error(errors, file, line, "prompt", "bad_type", "A prompt is required.")
        field_type = _required(row.get("type"))
        if field_type is None:
            _error(errors, file, line, "type", "bad_type", "A field type is required.")
        elif field_type not in FIELD_TYPES:
            _error(errors, file, line, "type", "bad_type", "Unknown field type.")
            field_type = None
        constraint = _optional(row.get("constraint"))
        if field_type is not None:
            _parse_field_constraint(field_type, constraint, file, line, errors)
        if field_id is not None:
            if field_id in seen:
                _error(errors, file, line, "field_id", "duplicate_key", "Duplicate field id.")
            else:
                seen.add(field_id)
        if len(errors) != before or field_id is None or prompt is None or field_type is None:
            continue
        records.append(
            PolicyFieldRecord(
                field_id=field_id,
                prompt=prompt,
                type=field_type,
                constraint=constraint,
                row=line,
            )
        )
    return tuple(records)


def _logical_file(key: str) -> str | None:
    base = key.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    if not base:
        return None
    stem = base[:-4] if base.endswith(".csv") else base
    stem = STEM_ALIASES.get(stem, stem)
    for canonical_stem, canonical in FILE_STEMS.items():
        if stem == canonical_stem or stem.startswith(canonical_stem + "-"):
            return canonical
        if stem.startswith(canonical_stem + "_"):
            return canonical
    return None


def _dir_version(directory: Path) -> int:
    name = directory.name.strip()
    match = re.fullmatch(r"[Vv]?(\d+)", name)
    return int(match.group(1)) if match else 0


def parse_snapshot(
    files: Mapping[str, bytes | str | Path] | Path | str,
    *,
    version: int | None = None,
    extra_errors: Sequence[PolicyError] = (),
) -> Snapshot:
    """Parse the four snapshot CSVs. Problems are returned on the snapshot, never raised."""
    errors: list[PolicyError] = []
    source: dict[str, bytes | str | Path]
    if isinstance(files, (str, Path)):
        directory = Path(files)
        source = {}
        for file_name in FILE_STEMS.values():
            candidate = directory / file_name
            if candidate.exists():
                source[file_name] = candidate
        if version is None:
            version = _dir_version(directory)
    else:
        source = dict(files)
        if "version" in source:
            raw_version = source.pop("version")
            if version is None:
                try:
                    version = int(str(raw_version).strip())
                except ValueError:
                    version = 0
                    _error(
                        errors,
                        "version",
                        None,
                        "version",
                        "bad_version",
                        "Version must be an integer.",
                    )
    snapshot_version = int(version) if version is not None else 0

    by_file: dict[str, bytes] = {}
    for key, value in source.items():
        base = key.replace("\\", "/").rsplit("/", 1)[-1]
        if base.lower() == "policy_cases.csv":
            _error(
                errors,
                "policy_cases.csv",
                None,
                None,
                "unknown_file",
                "policy_cases.csv is not part of a policy snapshot.",
            )
            continue
        canonical = _logical_file(key)
        if canonical is None:
            _error(
                errors,
                base or str(key),
                None,
                None,
                "unknown_file",
                "This file is not part of a policy snapshot.",
            )
            continue
        if canonical in by_file:
            _error(
                errors,
                canonical,
                None,
                None,
                "duplicate_key",
                "The same snapshot file was supplied more than once.",
            )
            continue
        if isinstance(value, Path):
            payload = value.read_bytes()
        elif isinstance(value, str):
            payload = value.encode("utf-8")
        else:
            payload = bytes(value)
        by_file[canonical] = payload

    for canonical in FILE_STEMS.values():
        if canonical not in by_file:
            _error(
                errors,
                canonical,
                None,
                None,
                "missing_file",
                "A required policy snapshot file is missing.",
            )

    departments = (
        _parse_departments(by_file["department_directory.csv"], "department_directory.csv", errors)
        if "department_directory.csv" in by_file
        else ()
    )
    categories = (
        _parse_categories(
            by_file["grievance_category_master.csv"], "grievance_category_master.csv", errors
        )
        if "grievance_category_master.csv" in by_file
        else ()
    )
    local_rules = (
        _parse_local_rules(by_file["local_rules.csv"], "local_rules.csv", errors)
        if "local_rules.csv" in by_file
        else ()
    )
    fields = (
        _parse_fields(by_file["fields.csv"], "fields.csv", errors)
        if "fields.csv" in by_file
        else ()
    )
    return Snapshot(
        version=snapshot_version,
        departments=departments,
        categories=categories,
        local_rules=local_rules,
        fields=fields,
        parse_errors=tuple(errors) + tuple(extra_errors),
    )


def validate_snapshot(snapshot: Snapshot, active_version: int | None) -> list[PolicyError]:
    """Validate cross-file references and version order. Pure function."""
    errors: list[PolicyError] = list(snapshot.parse_errors)
    if snapshot.version < 1:
        _error(errors, "version", None, "version", "bad_version", "Version must be positive.")
    else:
        expected = 1 if active_version is None else active_version + 1
        if snapshot.version != expected:
            _error(
                errors,
                "version",
                None,
                "version",
                "version_order",
                f"The next policy version must be {expected}.",
            )

    department_ids = {record.department_id for record in snapshot.departments}
    category_ids = {record.category_id for record in snapshot.categories}
    field_ids = {record.field_id for record in snapshot.fields}

    for category in snapshot.categories:
        file = "grievance_category_master.csv"
        if category.responsible_department_id not in department_ids:
            _error(
                errors,
                file,
                category.row,
                "responsible_department_id",
                "unknown_department",
                "Unknown responsible department.",
            )
        for field_id in category.required_fields:
            if field_id not in field_ids:
                _error(
                    errors,
                    file,
                    category.row,
                    "required_fields",
                    "unknown_field",
                    "A required field is not defined in fields.csv.",
                )
        if (category.sensitive or category.identity_hiding) and category.auto_resolution_allowed:
            _error(
                errors,
                file,
                category.row,
                "auto_resolution_allowed",
                "unsafe_closure",
                "A protected category cannot allow auto-resolution.",
            )

    for rule in snapshot.local_rules:
        file = "local_rules.csv"
        if rule.category_id not in category_ids:
            _error(
                errors,
                file,
                rule.row,
                "category_id",
                "broken_reference",
                "Unknown category in local rule.",
            )
        if rule.department_id not in department_ids:
            _error(
                errors,
                file,
                rule.row,
                "department_id",
                "unknown_department",
                "Unknown department in local rule.",
            )
        if rule.taluka not in KNOWN_TALUKAS:
            _error(
                errors,
                file,
                rule.row,
                "taluka",
                "broken_reference",
                "Unknown taluka in local rule.",
            )
    return errors


def _category_content(record: PolicyCategoryRecord) -> dict[str, Any]:
    return {
        "category_id": record.category_id,
        "category": record.category,
        "subcategory": record.subcategory,
        "responsible_department_id": record.responsible_department_id,
        "responsible_department": record.responsible_department,
        "default_assignee": record.default_assignee,
        "sla_days": record.sla_days,
        "sensitive": record.sensitive,
        "identity_hiding": record.identity_hiding,
        "default_priority": record.default_priority,
        "auto_resolution_allowed": record.auto_resolution_allowed,
        "policy_note": record.policy_note,
        "required_fields": list(record.required_fields),
        "evidence_mode": record.evidence_mode,
        "escalation_hours": record.escalation_hours,
    }


def content_hash(snapshot: Snapshot) -> str:
    """Stable SHA-256 over canonicalized snapshot content and the version number."""
    payload = {
        "version": snapshot.version,
        "departments": sorted(
            (
                {
                    "department_id": record.department_id,
                    "department_name": record.department_name,
                    "service_scope": record.service_scope,
                    "jurisdiction_type": record.jurisdiction_type,
                    "jurisdiction_mapping": record.jurisdiction_mapping,
                    "contact_email_demo": record.contact_email_demo,
                    "contact_channel": record.contact_channel,
                    "mock_webhook_id": record.mock_webhook_id,
                    "is_real_contact": record.is_real_contact,
                    "notes": record.notes,
                }
                for record in snapshot.departments
            ),
            key=lambda row: str(row["department_id"]),
        ),
        "categories": sorted(
            (_category_content(record) for record in snapshot.categories),
            key=lambda row: str(row["category_id"]),
        ),
        "local_rules": sorted(
            (
                {
                    "category_id": record.category_id,
                    "taluka": record.taluka,
                    "department_id": record.department_id,
                    "sla_days": record.sla_days,
                    "require_review": record.require_review,
                }
                for record in snapshot.local_rules
            ),
            key=lambda row: (str(row["category_id"]), str(row["taluka"])),
        ),
        "fields": sorted(
            (
                {
                    "field_id": record.field_id,
                    "prompt": record.prompt,
                    "type": record.type,
                    "constraint": record.constraint,
                }
                for record in snapshot.fields
            ),
            key=lambda row: str(row["field_id"]),
        ),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256(canonical.encode("utf-8")).hexdigest()


def _result_from_version(row: PolicyVersion) -> ApplyResult:
    errors = tuple(
        PolicyError(
            file=str(item.get("file", "")),
            row=item.get("row"),
            column=item.get("column"),
            code=str(item.get("code", "")),
            message=str(item.get("message", "")),
        )
        for item in (row.errors_json or [])
    )
    return ApplyResult(
        policy_version_id=row.policy_version_id,
        version=row.version,
        status=row.status,
        content_hash=row.content_hash,
        activated_at=row.activated_at,
        re_evaluated=0,
        errors=errors,
    )


async def _lock_policy_head(db: AsyncSession) -> None:
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('cc.policy_versions'))"))


async def apply_snapshot(
    db: AsyncSession,
    snapshot: Snapshot,
    *,
    activated_by: str,
    cache: Redis | None = None,
    trace_id: str | None = None,
) -> ApplyResult:
    """Validate and activate one snapshot atomically. The caller commits."""
    await _lock_policy_head(db)
    active = await db.scalar(select(PolicyVersion).where(PolicyVersion.status == "active").limit(1))
    active_version = active.version if active is not None else None
    digest = content_hash(snapshot)

    if snapshot.version >= 1:
        replay = await db.scalar(
            select(PolicyVersion).where(
                PolicyVersion.version == snapshot.version,
                PolicyVersion.content_hash == digest,
                PolicyVersion.status != "rejected",
            )
        )
        if replay is not None:
            return _result_from_version(replay)

    errors = validate_snapshot(snapshot, active_version)
    created_at = real_now()
    if errors:
        rejected = PolicyVersion(
            policy_version_id=new_ulid(),
            version=snapshot.version,
            content_hash=digest,
            status="rejected",
            errors_json=[error.to_json() for error in errors],
            activated_by=None,
            activated_at=None,
            created_at=created_at,
        )
        db.add(rejected)
        await db.flush()
        return ApplyResult(
            policy_version_id=rejected.policy_version_id,
            version=rejected.version,
            status="rejected",
            content_hash=digest,
            activated_at=None,
            re_evaluated=0,
            errors=tuple(errors),
        )

    old_active_id = active.policy_version_id if active is not None else None
    if active is not None:
        active.status = "superseded"
        await db.flush()

    activated_at = await business_now(db)
    version_row = PolicyVersion(
        policy_version_id=new_ulid(),
        version=snapshot.version,
        content_hash=digest,
        status="active",
        errors_json=None,
        activated_by=activated_by,
        activated_at=activated_at,
        created_at=created_at,
    )
    db.add(version_row)
    await db.flush()

    version_id = version_row.policy_version_id
    db.add_all(
        [
            PolicyDepartment(
                policy_version_id=version_id,
                department_id=record.department_id,
                department_name=record.department_name,
                service_scope=record.service_scope,
                jurisdiction_type=record.jurisdiction_type,
                jurisdiction_mapping=record.jurisdiction_mapping,
                contact_email_demo=record.contact_email_demo,
                contact_channel=record.contact_channel,
                mock_webhook_id=record.mock_webhook_id,
                is_real_contact=record.is_real_contact,
                notes=record.notes,
            )
            for record in snapshot.departments
        ]
    )
    db.add_all(
        [
            PolicyCategory(
                policy_version_id=version_id,
                category_id=record.category_id,
                category=record.category,
                subcategory=record.subcategory,
                responsible_department_id=record.responsible_department_id,
                responsible_department=record.responsible_department,
                default_assignee=record.default_assignee,
                sla_days=record.sla_days,
                sensitive=record.sensitive,
                identity_hiding=record.identity_hiding,
                default_priority=record.default_priority,
                auto_resolution_allowed=record.auto_resolution_allowed,
                policy_note=record.policy_note,
                required_fields=list(record.required_fields),
                evidence_mode=record.evidence_mode,
                escalation_hours=record.escalation_hours,
            )
            for record in snapshot.categories
        ]
    )
    db.add_all(
        [
            PolicyLocalRule(
                policy_version_id=version_id,
                category_id=record.category_id,
                taluka=record.taluka,
                department_id=record.department_id,
                sla_days=record.sla_days,
                require_review=record.require_review,
            )
            for record in snapshot.local_rules
        ]
    )
    db.add_all(
        [
            PolicyField(
                policy_version_id=version_id,
                field_id=record.field_id,
                prompt=record.prompt,
                type=record.type,
                constraint=record.constraint,
            )
            for record in snapshot.fields
        ]
    )
    await db.flush()
    await append_event(
        db,
        complaint_id=None,
        actor_type="system" if activated_by.startswith("system:") else "admin",
        actor_id=activated_by,
        action="policy_activated",
        detail={
            "policy_version_id": version_id,
            "version": snapshot.version,
            "content_hash": digest,
            "previous_policy_version_id": old_active_id,
        },
        trace_id=trace_id,
    )
    await invalidate_reference_cache(cache, old_version_id=old_active_id)
    return ApplyResult(
        policy_version_id=version_id,
        version=version_row.version,
        status="active",
        content_hash=digest,
        activated_at=activated_at,
        re_evaluated=0,
    )


def reference_categories_cache_key(version_id: str | None) -> str:
    return f"{CACHE_PREFIX}{version_id or 'legacy'}"


async def invalidate_reference_cache(
    cache: Redis | None, *, old_version_id: str | None = None
) -> None:
    if cache is None:
        return
    keys = [reference_categories_cache_key(old_version_id), reference_categories_cache_key(None)]
    with contextlib.suppress(RedisError, OSError):
        await cache.delete(*keys)


async def active_policy_version(db: AsyncSession) -> PolicyVersion | None:
    return await db.scalar(select(PolicyVersion).where(PolicyVersion.status == "active").limit(1))


async def policy_categories_payload(
    db: AsyncSession, version: PolicyVersion
) -> list[dict[str, Any]]:
    categories = list(
        await db.scalars(
            select(PolicyCategory)
            .where(PolicyCategory.policy_version_id == version.policy_version_id)
            .order_by(PolicyCategory.category_id)
        )
    )
    fields = {
        record.field_id: record
        for record in await db.scalars(
            select(PolicyField).where(PolicyField.policy_version_id == version.policy_version_id)
        )
    }
    payload: list[dict[str, Any]] = []
    for category in categories:
        definitions: list[dict[str, str | None]] = []
        for field_id in category.required_fields:
            record = fields.get(field_id)
            if record is None:
                continue
            definitions.append(
                {
                    "field_id": record.field_id,
                    "prompt": record.prompt,
                    "type": record.type,
                    "constraint": record.constraint,
                }
            )
        payload.append(
            {
                "category_id": category.category_id,
                "category": category.category,
                "subcategory": category.subcategory,
                "required_fields": definitions,
                "evidence_mode": category.evidence_mode,
                "policy_version": version.version,
            }
        )
    return payload


async def cached_active_categories(
    db: AsyncSession, cache: Redis | None = None
) -> tuple[str | None, list[dict[str, Any]] | None]:
    version = await active_policy_version(db)
    if version is None:
        return None, None
    key = reference_categories_cache_key(version.policy_version_id)
    if cache is not None:
        try:
            raw = await cache.get(key)
        except (RedisError, OSError):
            raw = None
        if raw:
            try:
                decoded = json.loads(raw)
            except (TypeError, ValueError):
                decoded = None
            if isinstance(decoded, list):
                return version.policy_version_id, decoded
    payload = await policy_categories_payload(db, version)
    if cache is not None:
        with contextlib.suppress(RedisError, OSError):
            await cache.set(key, json.dumps(payload), ex=CACHE_TTL_SECONDS)
    return version.policy_version_id, payload


def _escalation_hours(raw: str | None) -> tuple[int, int]:
    if raw is None:
        return DEFAULT_ESCALATION_HOURS
    match = ESCALATION.fullmatch(raw)
    if not match:
        return DEFAULT_ESCALATION_HOURS
    return int(match.group(1)), int(match.group(2))


async def effective_policy(
    db: AsyncSession,
    version_id: str,
    category_id: str | None,
    taluka: str | None,
) -> EffectivePolicy:
    """Resolve the effective policy for one category and taluka from a snapshot."""
    if category_id is None:
        raise LookupError("Unknown policy category")
    category = await db.get(PolicyCategory, (version_id, category_id))
    if category is None:
        raise LookupError("Unknown policy category")
    rule = None
    if taluka is not None:
        rule = await db.get(PolicyLocalRule, (version_id, category_id, taluka))

    department_id = rule.department_id if rule is not None else category.responsible_department_id
    department = await db.get(PolicyDepartment, (version_id, department_id))
    department_name = (
        department.department_name if department is not None else category.responsible_department
    )
    sla_days = rule.sla_days if rule is not None else category.sla_days
    default_assignee = (
        f"{department_name} - Duty Officer (Demo)" if department_name else category.default_assignee
    )
    assignee = (
        default_assignee if rule is not None else (category.default_assignee or default_assignee)
    )
    require_review = bool(
        category.sensitive
        or category.identity_hiding
        or not category.auto_resolution_allowed
        or (rule.require_review if rule is not None else False)
    )

    fields = {
        record.field_id: record
        for record in await db.scalars(
            select(PolicyField).where(PolicyField.policy_version_id == version_id)
        )
    }
    required_fields = tuple(category.required_fields or ())
    field_definitions: list[FieldDefinition] = []
    for field_id in required_fields:
        record = fields.get(field_id)
        if record is None:
            raise LookupError(f"Missing field definition for {field_id}")
        field_definitions.append(
            FieldDefinition(
                field_id=record.field_id,
                prompt=record.prompt,
                type=record.type,
                constraint=record.constraint,
            )
        )
    return EffectivePolicy(
        policy_version_id=version_id,
        department_id=department_id,
        department_name=department_name,
        assignee=assignee,
        sla_days=sla_days,
        due_rule=f"filed_at + {sla_days} calendar days",
        sensitive=bool(category.sensitive),
        identity_hiding=bool(category.identity_hiding),
        auto_resolution_allowed=bool(category.auto_resolution_allowed),
        require_review=require_review,
        required_fields=required_fields,
        evidence_mode=category.evidence_mode,
        escalation_hours=_escalation_hours(category.escalation_hours),
        field_definitions=tuple(field_definitions),
    )
