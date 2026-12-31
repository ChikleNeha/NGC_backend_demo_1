"""Local batch checker for policy_cases.csv (Ext1 Slice 1C). Pure code, no DB or model."""

from __future__ import annotations

import csv
import json
import random
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

from app.domain.policy import (
    EffectivePolicy,
    FieldDefinition,
    Snapshot,
    effective_policy_from_snapshot,
    evaluate_field_answers,
    parse_snapshot,
    validate_field_value,
)

SNAPSHOT_FILES = (
    "department_directory.csv",
    "grievance_category_master.csv",
    "local_rules.csv",
    "fields.csv",
)
CASE_COLUMNS = (
    "test_id",
    "state",
    "submitted_on",
    "category_id",
    "taluka",
    "locality",
    "complaint_text",
    "answers_json",
)


@dataclass(frozen=True)
class Mismatch:
    test_id: str
    state: str
    category_id: str
    taluka: str
    department_id: str | None
    due_date: str | None
    require_review: bool | None
    identity_protection: bool | None
    evidence_mode: str | None
    escalation: str | None
    missing_fields: tuple[str, ...]
    invalid_fields: tuple[str, ...]
    reasons: tuple[str, ...]

    def line(self) -> str:
        def flag(value: bool | None) -> str:
            if value is None:
                return "-"
            return "true" if value else "false"

        return " ".join(
            [
                f"MISMATCH {self.test_id or '-'}",
                f"state={self.state or '-'}",
                f"category={self.category_id or '-'}",
                f"taluka={self.taluka or '-'}",
                f"department={self.department_id or '-'}",
                f"due={self.due_date or '-'}",
                f"require_review={flag(self.require_review)}",
                f"identity_protection={flag(self.identity_protection)}",
                f"evidence_mode={self.evidence_mode or 'original'}",
                f"escalation={self.escalation or '-'}",
                f"missing={','.join(self.missing_fields) or '-'}",
                f"invalid={','.join(self.invalid_fields) or '-'}",
                f"reasons={','.join(self.reasons) or '-'}",
            ]
        )


@dataclass(frozen=True)
class CheckReport:
    checked: int
    new_checked: int
    open_checked: int
    mismatches: tuple[Mismatch, ...]

    @property
    def exit_code(self) -> int:
        return 1 if self.mismatches else 0

    def render(self) -> str:
        lines = [item.line() for item in self.mismatches]
        lines.append(
            f"Summary: checked={self.checked} NEW={self.new_checked} "
            f"OPEN={self.open_checked} mismatches={len(self.mismatches)}"
        )
        return "\n".join(lines)


def normalize_mode(mode: str) -> str:
    lowered = mode.strip().lower()
    if lowered in ("new", "open"):
        return lowered.upper()
    if lowered == "both":
        return "both"
    raise ValueError("--mode must be NEW, OPEN or both")


def load_snapshot_dir(version_dir: Path) -> Snapshot:
    files: dict[str, bytes] = {}
    for name in SNAPSHOT_FILES:
        path = version_dir / name
        if not path.is_file():
            raise ValueError(f"Missing snapshot file: {name}")
        files[name] = path.read_bytes()
    match = re.search(r"(\d+)", version_dir.name)
    version = int(match.group(1)) if match else 1
    snapshot = parse_snapshot(files, version=version)
    if snapshot.parse_errors:
        first = snapshot.parse_errors[0]
        location = f"{first.file}:{first.row}" if first.row else first.file
        raise ValueError(f"Invalid snapshot ({location}): {first.code}")
    return snapshot


def options_from_args(
    mode: str, sample: int | None, seed: int | None
) -> tuple[str, int | None, int | None]:
    normalized = normalize_mode(mode)
    if sample is not None and sample < 0:
        raise ValueError("--sample must be zero or positive")
    return normalized, sample, seed


def _read_cases(cases_path: Path) -> list[dict[str, str]]:
    with cases_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError("The cases CSV has no header.")
        missing = [name for name in CASE_COLUMNS if name not in reader.fieldnames]
        if missing:
            raise ValueError("The cases CSV is missing columns: " + ", ".join(missing))
        rows: list[dict[str, str]] = []
        for row in reader:
            rows.append({name: row.get(name) or "" for name in CASE_COLUMNS})
        return rows


def _outcome(
    row: dict[str, str],
    *,
    snapshot: Snapshot,
    fields: dict[str, FieldDefinition],
) -> Mismatch | None:
    test_id = row["test_id"].strip()
    state = row["state"].strip().upper()
    category_id = row["category_id"].strip()
    taluka = row["taluka"].strip()
    reasons: list[str] = []
    submitted: date | None = None
    try:
        submitted = date.fromisoformat(row["submitted_on"].strip())
    except ValueError:
        reasons.append("invalid_submitted_on")

    answers: dict[str, Any] = {}
    try:
        parsed = json.loads(row["answers_json"] or "{}")
        if isinstance(parsed, dict):
            answers = parsed
        else:
            reasons.append("answers_not_object")
    except (TypeError, ValueError):
        reasons.append("invalid_answers_json")

    policy: EffectivePolicy | None = None
    try:
        policy = effective_policy_from_snapshot(snapshot, category_id, taluka)
    except LookupError:
        reasons.append("unknown_category")

    if policy is None:
        return Mismatch(
            test_id=test_id,
            state=state,
            category_id=category_id,
            taluka=taluka,
            department_id=None,
            due_date=None,
            require_review=None,
            identity_protection=None,
            evidence_mode=None,
            escalation=None,
            missing_fields=(),
            invalid_fields=(),
            reasons=tuple(reasons),
        )

    missing, invalid = evaluate_field_answers(policy.field_definitions, answers)
    required_ids = {definition.field_id for definition in policy.field_definitions}
    for field_id, value in answers.items():
        if field_id in required_ids:
            continue
        definition = fields.get(field_id)
        if definition is None or not validate_field_value(definition, value):
            if field_id not in invalid:
                invalid.append(field_id)
            if definition is None:
                reasons.append("unknown_field")

    due: str | None = None
    if submitted is not None:
        filed = datetime.combine(submitted, time.min, tzinfo=UTC)
        due = policy.due_date(filed).date().isoformat()
    if not missing and not invalid and not reasons:
        return None
    return Mismatch(
        test_id=test_id,
        state=state,
        category_id=category_id,
        taluka=taluka,
        department_id=policy.department_id,
        due_date=due,
        require_review=policy.require_review,
        identity_protection=bool(policy.sensitive or policy.identity_hiding),
        evidence_mode=policy.evidence_mode,
        escalation=f"{policy.escalation_hours[0]}|{policy.escalation_hours[1]}",
        missing_fields=tuple(missing),
        invalid_fields=tuple(invalid),
        reasons=tuple(reasons),
    )


def check_policy_cases(
    snapshot: Snapshot,
    cases_path: Path,
    *,
    mode: str = "both",
    sample: int | None = None,
    seed: int | None = None,
) -> CheckReport:
    normalized_mode, sample_count, seed_value = options_from_args(mode, sample, seed)
    rows = _read_cases(cases_path)
    if normalized_mode != "both":
        rows = [row for row in rows if row["state"].strip().upper() == normalized_mode]
    if sample_count is not None and sample_count < len(rows):
        # local reproducible sampling only, not for security decisions
        rng = random.Random(seed_value)  # noqa: S311  # nosec B311
        selected_indices = sorted(rng.sample(range(len(rows)), sample_count))
        rows = [rows[index] for index in selected_indices]

    fields = {
        record.field_id: FieldDefinition(
            field_id=record.field_id,
            prompt=record.prompt,
            type=record.type,
            constraint=record.constraint,
        )
        for record in snapshot.fields
    }
    mismatches: list[Mismatch] = []
    new_checked = 0
    open_checked = 0
    for row in rows:
        state = row["state"].strip().upper()
        if state == "NEW":
            new_checked += 1
        elif state == "OPEN":
            open_checked += 1
        mismatch = _outcome(row, snapshot=snapshot, fields=fields)
        if mismatch is not None:
            mismatches.append(mismatch)
    return CheckReport(
        checked=len(rows),
        new_checked=new_checked,
        open_checked=open_checked,
        mismatches=tuple(mismatches),
    )
