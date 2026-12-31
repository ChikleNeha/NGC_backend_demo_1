"""Admin CSV ingest (spec 11.1, 12.2). Admin only, with a recent step up.

`POST /v1/admin/ingest/{kind}` takes multipart form data with one `file` part and
returns 202 with the job id. Valid rows are loaded in the same request; rejected rows
are listed in the ingest job's errors.
"""

import hashlib
from email import policy
from email.parser import BytesParser
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import no_store
from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.idempotency import claim
from app.api.staff_complaints import get_db
from app.auth.crypto import FieldCipher
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.domain.audit import append_event
from app.domain.guard import guard_text
from app.domain.ingest import MAX_UPLOAD_BYTES, IngestKind, clean_filename, ingest_csv

router = APIRouter(prefix="/v1/admin/ingest", tags=["admin"], dependencies=[Depends(no_store)])

# WRITE_REFERENCE is admin only and needs a step up within the last 10 minutes.
Admin = Annotated[Principal, Depends(require(Permission.WRITE_REFERENCE))]
Db = Annotated[AsyncSession, Depends(get_db)]

MULTIPART_OVERHEAD = 64 * 1024
MAX_BODY_BYTES = MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD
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


class IngestOut(BaseModel):
    job_id: str
    status: Literal["uploaded"] = "uploaded"


class UploadFingerprint(BaseModel):
    """What makes a replayed upload the same request, without storing the CSV."""

    kind: str
    filename: str
    sha256: str


def _invalid(detail: str) -> AppError:
    return AppError(ErrorCode.VALIDATION_ERROR, detail)


def _media_type(value: str | None) -> str:
    return (value or "").split(";", 1)[0].strip().lower()


async def _read_upload(request: Request) -> tuple[str, bytes]:
    """Read the single `file` part ourselves, so the app needs no multipart package."""
    content_type = request.headers.get("content-type", "")
    if (
        _media_type(content_type) != "multipart/form-data"
        or "boundary=" not in content_type.lower()
        or "\r" in content_type
        or "\n" in content_type
    ):
        raise _invalid("Send the CSV as multipart form data in a file field.")

    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise _invalid("The file is larger than 10 MB.")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            raise _invalid("The file is larger than 10 MB.")

    head = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", "replace")
    message = BytesParser(policy=policy.default).parsebytes(head + bytes(body))
    if not message.is_multipart():
        raise _invalid("Send the CSV as multipart form data in a file field.")
    uploads = [
        part
        for part in message.walk()
        if not part.is_multipart()
        and part.get_param("name", header="content-disposition") == "file"
    ]
    if not uploads:
        raise _invalid("Attach the CSV as the file field.")
    if len(uploads) > 1:
        raise _invalid("Send one CSV at a time.")

    part = uploads[0]
    filename = clean_filename(part.get_filename() or "")
    if not filename.lower().endswith(".csv"):
        raise _invalid("Only .csv files are accepted.")
    if part.get_content_type().lower() not in CSV_TYPES:
        raise _invalid("Only .csv files are accepted.")
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        payload = b""
    if len(payload) > MAX_UPLOAD_BYTES:
        raise _invalid("The file is larger than 10 MB.")
    if not payload:
        raise _invalid("The file is empty.")
    return filename, payload


@router.post("/{kind}", status_code=202, response_model=IngestOut)
async def upload_csv(
    kind: IngestKind,
    request: Request,
    principal: Admin,
    auth: Auth,
    db: Db,
) -> Response:
    """Validate and load a CSV for categories, departments or historical complaints."""
    filename, data = await _read_upload(request)
    fingerprint = UploadFingerprint(
        kind=kind.value,
        filename=filename,
        sha256=hashlib.sha256(data).hexdigest(),
    )
    entry = await claim(db, request, auth.settings, principal, "admin.ingest", fingerprint)
    if entry.replay is not None:
        entry.replay.headers["Cache-Control"] = "no-store"
        return entry.replay

    job = await ingest_csv(
        db,
        kind=kind,
        filename=filename,
        data=data,
        cipher=FieldCipher.from_settings(auth.settings),
        created_by=principal.subject_id,
    )
    await guard_text(
        db,
        filename,
        source_type="filename",
        source_id=job.job_id,
        settings=auth.settings,
    )
    await append_event(
        db,
        complaint_id=None,
        actor_type="admin",
        actor_id=principal.subject_id,
        action="csv_ingested",
        detail={
            "job_id": job.job_id,
            "kind": kind.value,
            "rows_ok": job.rows_ok,
            "rows_rejected": job.rows_rejected,
        },
        trace_id=getattr(request.state, "trace_id", None),
    )
    response = await entry.finish(202, IngestOut(job_id=job.job_id))
    response.headers["Cache-Control"] = "no-store"
    return response
