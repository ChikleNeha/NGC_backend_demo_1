"""Admin policy snapshot endpoints (Extensions E1 / addendum A3)."""

from __future__ import annotations

import hashlib
from datetime import datetime
from email import policy
from email.parser import BytesParser
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import no_store
from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.idempotency import claim
from app.api.staff_complaints import get_db
from app.auth.crypto import FieldCipher
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.db.models import (
    PolicyCategory,
    PolicyDepartment,
    PolicyField,
    PolicyLocalRule,
    PolicyVersion,
)
from app.domain.ingest import clean_filename
from app.domain.policy import (
    MAX_POLICY_FILE_BYTES,
    PolicyError,
    apply_snapshot,
    parse_snapshot,
)

router = APIRouter(prefix="/v1/admin/policy", tags=["admin"], dependencies=[Depends(no_store)])

AdminWriter = Annotated[Principal, Depends(require(Permission.WRITE_REFERENCE))]
AdminReader = Annotated[Principal, Depends(require(Permission.READ_AUDIT))]
Db = Annotated[AsyncSession, Depends(get_db)]

FILE_PARTS = ("department_directory", "grievance_category_master", "local_rules", "fields")
MULTIPART_OVERHEAD = 1024 * 1024
MAX_BODY_BYTES = 4 * MAX_POLICY_FILE_BYTES + MULTIPART_OVERHEAD
CSV_TYPES = frozenset(
    {
        "",
        "text/csv",
        "application/csv",
        "text/plain",
        "application/vnd.ms-excel",
        "application/octet-stream",
    }
)


class PolicyErrorOut(BaseModel):
    file: str
    row: int | None
    column: str | None
    code: str
    message: str


class RejectOut(BaseModel):
    code: str
    detail: str
    errors: list[PolicyErrorOut]


class ApplyOut(BaseModel):
    policy_version_id: str
    version: int
    status: str
    content_hash: str
    activated_at: datetime
    re_evaluated: int


class PolicyVersionOut(BaseModel):
    id: str
    version: int
    status: str
    content_hash: str
    activated_by: str | None
    activated_at: datetime | None
    error_count: int


class SnapshotSummary(BaseModel):
    departments: int
    categories: int
    local_rules: int
    fields: int


class PolicyVersionDetailOut(PolicyVersionOut):
    errors_json: list[dict[str, object]] | None
    snapshot_summary: SnapshotSummary
    snapshot: SnapshotSummary


class ApplyFingerprint(BaseModel):
    version: str
    files: dict[str, str]


def _media_type(value: str | None) -> str:
    return (value or "").split(";", 1)[0].strip().lower()


async def _read_multipart(
    request: Request,
) -> tuple[str | None, dict[str, bytes], list[PolicyError]]:
    content_type = request.headers.get("content-type", "")
    if (
        _media_type(content_type) != "multipart/form-data"
        or "boundary=" not in content_type.lower()
        or "\r" in content_type
        or "\n" in content_type
    ):
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            "Send the policy snapshot as multipart form data.",
        )
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise AppError(ErrorCode.VALIDATION_ERROR, "The policy snapshot is too large.")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            raise AppError(ErrorCode.VALIDATION_ERROR, "The policy snapshot is too large.")

    head = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", "replace")
    message = BytesParser(policy=policy.default).parsebytes(head + bytes(body))
    if not message.is_multipart():
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            "Send the policy snapshot as multipart form data.",
        )

    raw_version: str | None = None
    files: dict[str, bytes] = {}
    errors: list[PolicyError] = []
    for part in message.walk():
        if part.is_multipart():
            continue
        name = part.get_param("name", header="content-disposition")
        filename_raw = part.get_filename()
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            payload = b""
        if name == "version" and not filename_raw:
            raw_version = payload.decode("utf-8", "replace").strip()
            continue
        filename = clean_filename(filename_raw or "")
        lower_name = filename.lower()
        if lower_name == "policy_cases.csv":
            errors.append(
                PolicyError(
                    file="policy_cases.csv",
                    row=None,
                    column=None,
                    code="unknown_file",
                    message="policy_cases.csv is not part of a policy snapshot.",
                )
            )
            continue
        if name not in FILE_PARTS:
            errors.append(
                PolicyError(
                    file=filename or str(name or "unknown"),
                    row=None,
                    column=None,
                    code="unknown_file",
                    message="This file is not part of a policy snapshot.",
                )
            )
            continue
        if filename and not lower_name.endswith(".csv"):
            errors.append(
                PolicyError(
                    file=filename,
                    row=None,
                    column=None,
                    code="bad_header",
                    message="Policy snapshot files must be CSV.",
                )
            )
            continue
        if part.get_content_type().lower() not in CSV_TYPES:
            errors.append(
                PolicyError(
                    file=filename or f"{name}.csv",
                    row=None,
                    column=None,
                    code="bad_header",
                    message="Policy snapshot files must be CSV.",
                )
            )
            continue
        if name in files:
            errors.append(
                PolicyError(
                    file=f"{name}.csv",
                    row=None,
                    column=name,
                    code="duplicate_key",
                    message="The same snapshot file was supplied more than once.",
                )
            )
            continue
        if len(payload) > MAX_POLICY_FILE_BYTES:
            errors.append(
                PolicyError(
                    file=f"{name}.csv",
                    row=None,
                    column=None,
                    code="content_too_large",
                    message="The file is too large.",
                )
            )
            continue
        files[name] = payload
    return raw_version, files, errors


def _cache_from_request(request: Request) -> Redis | None:
    clients = getattr(request.app.state, "redis_clients", None)
    if clients and len(clients) > 1:
        cache: Redis = clients[1]
        return cache
    return None


def _version_out(row: PolicyVersion) -> PolicyVersionOut:
    return PolicyVersionOut(
        id=row.policy_version_id,
        version=row.version,
        status=row.status,
        content_hash=row.content_hash,
        activated_by=row.activated_by,
        activated_at=row.activated_at,
        error_count=len(row.errors_json or []),
    )


@router.post("/apply")
async def apply_policy(
    request: Request,
    principal: AdminWriter,
    auth: Auth,
    db: Db,
) -> Response:
    raw_version, files, extra_errors = await _read_multipart(request)
    fingerprint = ApplyFingerprint(
        version=raw_version or "",
        files={
            name: hashlib.sha256(payload).hexdigest() for name, payload in sorted(files.items())
        },
    )
    entry = await claim(db, request, auth.settings, principal, "admin.policy.apply", fingerprint)
    if entry.replay is not None:
        entry.replay.headers["Cache-Control"] = "no-store"
        return entry.replay

    try:
        version = int(raw_version.strip()) if raw_version is not None else 0
    except ValueError:
        version = 0
    snapshot = parse_snapshot(
        files,
        version=version,
        extra_errors=extra_errors,
    )
    result = await apply_snapshot(
        db,
        snapshot,
        activated_by=principal.subject_id,
        cache=_cache_from_request(request),
        trace_id=getattr(request.state, "trace_id", None),
        cipher=FieldCipher.from_settings(auth.settings),
    )
    if result.rejected:
        body = RejectOut(
            code=ErrorCode.VALIDATION_ERROR.value,
            detail="The policy snapshot was rejected.",
            errors=[PolicyErrorOut(**error.to_json()) for error in result.errors],
        )
        response = await entry.finish(422, body)
        response.headers["Cache-Control"] = "no-store"
        return response

    if result.activated_at is None:
        raise AppError(ErrorCode.INTERNAL_ERROR)
    body_out = ApplyOut(
        policy_version_id=result.policy_version_id,
        version=result.version,
        status=result.status,
        content_hash=result.content_hash,
        activated_at=result.activated_at,
        re_evaluated=result.re_evaluated,
    )
    response = await entry.finish(200, body_out)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/versions", response_model=list[PolicyVersionOut])
async def list_policy_versions(principal: AdminReader, db: Db) -> list[PolicyVersionOut]:
    rows = await db.scalars(
        select(PolicyVersion).order_by(
            PolicyVersion.created_at.desc(), PolicyVersion.policy_version_id.desc()
        )
    )
    return [_version_out(row) for row in rows]


@router.get("/versions/{version_id}", response_model=PolicyVersionDetailOut)
async def get_policy_version(
    version_id: str, principal: AdminReader, db: Db
) -> PolicyVersionDetailOut:
    row = await db.get(PolicyVersion, version_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND)
    counts = SnapshotSummary(
        departments=await db.scalar(
            select(func.count())
            .select_from(PolicyDepartment)
            .where(PolicyDepartment.policy_version_id == version_id)
        )
        or 0,
        categories=await db.scalar(
            select(func.count())
            .select_from(PolicyCategory)
            .where(PolicyCategory.policy_version_id == version_id)
        )
        or 0,
        local_rules=await db.scalar(
            select(func.count())
            .select_from(PolicyLocalRule)
            .where(PolicyLocalRule.policy_version_id == version_id)
        )
        or 0,
        fields=await db.scalar(
            select(func.count())
            .select_from(PolicyField)
            .where(PolicyField.policy_version_id == version_id)
        )
        or 0,
    )
    base = _version_out(row)
    return PolicyVersionDetailOut(
        **base.model_dump(),
        errors_json=row.errors_json,
        snapshot_summary=counts,
        snapshot=counts,
    )
