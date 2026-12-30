"""Admin knowledge document upload, listing, deletion and reindex (spec 11, 12.2)."""

from __future__ import annotations

import hashlib
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser
from io import BytesIO
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import no_store
from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.idempotency import claim
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.config import get_settings
from app.db.models import IndexJob, KnowledgeChunk, KnowledgeDocument
from app.domain.audit import append_event
from app.domain.ingest import clean_filename
from app.domain.search.storage import delete_document, store_document
from app.workers.tasks import enqueue_document

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/v1/admin/knowledge", tags=["admin"], dependencies=[Depends(no_store)])

AdminWriter = Annotated[Principal, Depends(require(Permission.WRITE_REFERENCE))]
AdminReader = Annotated[Principal, Depends(require(Permission.READ_AUDIT))]
Db = Annotated[AsyncSession, Depends(get_db)]

MAX_KNOWLEDGE_FILE_BYTES = 10 * 1024 * 1024
MULTIPART_OVERHEAD = 1024 * 1024
MAX_BODY_BYTES = MAX_KNOWLEDGE_FILE_BYTES + MULTIPART_OVERHEAD
DOC_TYPES = frozenset({"policy", "sop", "faq"})
LANGUAGES = frozenset({"en", "mr", "hi"})
ACLS = frozenset({"public", "staff"})
EXTENSIONS = frozenset({"pdf", "docx", "md", "txt", "html"})


@dataclass(frozen=True)
class UploadParts:
    filename: str
    data: bytes
    title: str
    doc_type: str
    language: str
    acl: str


class UploadFingerprint(BaseModel):
    sha256: str
    title: str
    doc_type: str
    language: str
    acl: str


class UploadOut(BaseModel):
    job_id: str
    status: str
    document_id: str
    deduplicated: bool = False


class DocumentOut(BaseModel):
    id: str
    document_key: str
    title: str
    doc_type: str
    language: str
    acl: str
    version: int
    state: str
    sha256: str
    source: str
    size_bytes: int
    parser_version: str | None
    chunker_version: str | None
    embedding_model: str | None
    embedding_dim: int | None
    uploaded_by: str | None
    error_code: str | None
    superseded_by: str | None
    created_at: datetime
    updated_at: datetime
    indexed_at: datetime | None


class JobOut(BaseModel):
    job_id: str
    document_id: str
    kind: str
    state: str
    attempts: int
    error_code: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class DocumentStatusOut(DocumentOut):
    latest_job: JobOut | None


class DeleteOut(BaseModel):
    document_key: str
    documents_deleted: int
    chunks_deactivated: int


class ReindexIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: str | None = None
    all: bool = False


class ReindexOut(BaseModel):
    queued: int
    job_ids: list[str]


def _invalid(detail: str) -> AppError:
    return AppError(ErrorCode.VALIDATION_ERROR, detail)


def _media_type(value: str | None) -> str:
    return (value or "").split(";", 1)[0].strip().lower()


def _extension(filename: str) -> str:
    return filename.lower().rsplit(".", 1)[-1] if "." in filename else ""


def _validate_magic(filename: str, data: bytes) -> None:
    extension = _extension(filename)
    if extension not in EXTENSIONS:
        raise _invalid("Only pdf, docx, md, txt and html files are accepted.")
    if extension == "pdf" and not data.startswith(b"%PDF-"):
        raise _invalid("The file does not look like a PDF.")
    if extension == "docx":
        if not zipfile.is_zipfile(BytesIO(data)):
            raise _invalid("The file does not look like a DOCX.")
        with zipfile.ZipFile(BytesIO(data)) as archive:
            if "word/document.xml" not in archive.namelist():
                raise _invalid("The DOCX has no document body.")
    if extension in ("md", "txt", "html"):
        if b"\x00" in data[:2048]:
            raise _invalid("The text file contains binary data.")
        try:
            data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise _invalid("Text files must be UTF-8.") from None


async def _read_upload(request: Request) -> UploadParts:
    content_type = request.headers.get("content-type", "")
    if (
        _media_type(content_type) != "multipart/form-data"
        or "boundary=" not in content_type.lower()
        or "\r" in content_type
        or "\n" in content_type
    ):
        raise _invalid("Send the document as multipart form data.")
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
        raise _invalid("Send the document as multipart form data.")

    fields: dict[str, str] = {}
    filename = ""
    data: bytes | None = None
    for part in message.walk():
        if part.is_multipart():
            continue
        name = part.get_param("name", header="content-disposition")
        part_filename = part.get_filename()
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            payload = b""
        if part_filename is not None:
            if name != "file":
                continue
            if data is not None:
                raise _invalid("Send one document at a time.")
            filename = clean_filename(part_filename)
            data = payload
            continue
        if isinstance(name, str):
            fields[name] = payload.decode("utf-8", "replace").strip()

    if data is None or not filename:
        raise _invalid("Attach the document as the file field.")
    if not data:
        raise _invalid("The file is empty.")
    if len(data) > MAX_KNOWLEDGE_FILE_BYTES:
        raise _invalid("The file is larger than 10 MB.")
    _validate_magic(filename, data)
    title = fields.get("title", "").strip()
    if not title or len(title) > 200:
        raise _invalid("A title of 1 to 200 characters is required.")
    doc_type = fields.get("doc_type", "").strip().lower()
    if doc_type not in DOC_TYPES:
        raise _invalid("doc_type must be policy, sop or faq.")
    language = fields.get("language", "").strip().lower()
    if language not in LANGUAGES:
        raise _invalid("language must be en, mr or hi.")
    acl = fields.get("acl", "").strip().lower()
    if acl not in ACLS:
        raise _invalid("acl must be public or staff.")
    return UploadParts(
        filename=filename,
        data=data,
        title=title,
        doc_type=doc_type,
        language=language,
        acl=acl,
    )


def _document_out(row: KnowledgeDocument) -> DocumentOut:
    return DocumentOut(
        id=row.id,
        document_key=row.document_key,
        title=row.title,
        doc_type=row.doc_type,
        language=row.language,
        acl=row.acl,
        version=row.version,
        state=row.state,
        sha256=row.sha256,
        source=row.source,
        size_bytes=row.size_bytes,
        parser_version=row.parser_version,
        chunker_version=row.chunker_version,
        embedding_model=row.embedding_model,
        embedding_dim=row.embedding_dim,
        uploaded_by=row.uploaded_by,
        error_code=row.error_code,
        superseded_by=row.superseded_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
        indexed_at=row.indexed_at,
    )


def _job_out(row: IndexJob) -> JobOut:
    return JobOut(
        job_id=row.job_id,
        document_id=row.document_id,
        kind=row.kind,
        state=row.state,
        attempts=row.attempts,
        error_code=row.error_code,
        created_at=row.created_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


def _document_key(doc_type: str, source: str) -> str:
    return hashlib.sha256(f"{doc_type}:{source}".encode()).hexdigest()


def _enqueue_safely(document_id: str) -> None:
    try:
        enqueue_document(document_id)
    except Exception as error:
        logger.warning(
            "knowledge.enqueue_failed",
            document_id=document_id,
            error=type(error).__name__,
        )


async def _latest_job(db: AsyncSession, document_id: str) -> IndexJob | None:
    return await db.scalar(
        select(IndexJob)
        .where(IndexJob.document_id == document_id)
        .order_by(IndexJob.created_at.desc())
        .limit(1)
    )


@router.post("/documents", status_code=202, response_model=UploadOut)
async def upload_document(
    request: Request,
    principal: AdminWriter,
    auth: Auth,
    db: Db,
) -> Response:
    parts = await _read_upload(request)
    sha256 = hashlib.sha256(parts.data).hexdigest()
    fingerprint = UploadFingerprint(
        sha256=sha256,
        title=parts.title,
        doc_type=parts.doc_type,
        language=parts.language,
        acl=parts.acl,
    )
    entry = await claim(
        db, request, auth.settings, principal, "admin.knowledge.upload", fingerprint
    )
    if entry.replay is not None:
        entry.replay.headers["Cache-Control"] = "no-store"
        return entry.replay

    existing = await db.scalar(
        select(KnowledgeDocument)
        .where(KnowledgeDocument.sha256 == sha256, KnowledgeDocument.state == "indexed")
        .order_by(KnowledgeDocument.created_at.desc())
        .limit(1)
    )
    if existing is not None:
        body = UploadOut(
            job_id=existing.id,
            status=existing.state,
            document_id=existing.id,
            deduplicated=True,
        )
        response = await entry.finish(202, body)
        response.headers["Cache-Control"] = "no-store"
        return response

    settings = get_settings()
    storage_key = store_document(settings, sha256, parts.data)
    document_key = _document_key(parts.doc_type, parts.filename)
    current_version = await db.scalar(
        select(func.max(KnowledgeDocument.version)).where(
            KnowledgeDocument.document_key == document_key
        )
    )
    document_id = new_ulid()
    now = datetime.now(UTC)
    document = KnowledgeDocument(
        id=document_id,
        document_key=document_key,
        title=parts.title,
        doc_type=parts.doc_type,
        language=parts.language,
        acl=parts.acl,
        version=int(current_version or 0) + 1,
        state="uploaded",
        sha256=sha256,
        source=parts.filename,
        storage_key=storage_key,
        size_bytes=len(parts.data),
        uploaded_by=principal.subject_id,
        created_at=now,
        updated_at=now,
    )
    db.add(document)
    await db.flush()
    job = IndexJob(
        job_id=new_ulid(),
        document_id=document_id,
        kind="index",
        state="queued",
        created_at=now,
    )
    db.add(job)
    await append_event(
        db,
        complaint_id=None,
        actor_type="admin",
        actor_id=principal.subject_id,
        action="knowledge_uploaded",
        detail={
            "document_id": document_id,
            "version": document.version,
            "doc_type": parts.doc_type,
            "language": parts.language,
            "acl": parts.acl,
            "sha256": sha256,
        },
        trace_id=getattr(request.state, "trace_id", None),
    )
    await db.commit()
    _enqueue_safely(document_id)
    response = await entry.finish(
        202,
        UploadOut(job_id=job.job_id, status="uploaded", document_id=document_id),
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/documents", response_model=list[DocumentOut])
async def list_documents(
    principal: AdminReader,
    db: Db,
    state: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[DocumentOut]:
    query = select(KnowledgeDocument).order_by(
        KnowledgeDocument.created_at.desc(), KnowledgeDocument.id.desc()
    )
    if state:
        query = query.where(KnowledgeDocument.state == state)
    rows = (await db.scalars(query.limit(limit))).all()
    return [_document_out(row) for row in rows]


@router.get("/documents/{document_id}", response_model=DocumentStatusOut)
async def get_document(
    document_id: str,
    principal: AdminReader,
    db: Db,
) -> DocumentStatusOut:
    document = await db.get(KnowledgeDocument, document_id)
    if document is None:
        raise AppError(ErrorCode.NOT_FOUND)
    job = await _latest_job(db, document.id)
    base = _document_out(document)
    return DocumentStatusOut(
        **base.model_dump(),
        latest_job=_job_out(job) if job is not None else None,
    )


@router.delete("/documents/{document_id}", response_model=DeleteOut)
async def delete_document_endpoint(
    document_id: str,
    request: Request,
    principal: AdminWriter,
    db: Db,
) -> DeleteOut:
    document = await db.get(KnowledgeDocument, document_id)
    if document is None:
        raise AppError(ErrorCode.NOT_FOUND)
    versions = (
        await db.scalars(
            select(KnowledgeDocument).where(KnowledgeDocument.document_key == document.document_key)
        )
    ).all()
    ids = [row.id for row in versions]
    deactivated = (
        (
            await db.execute(
                update(KnowledgeChunk)
                .where(KnowledgeChunk.document_id.in_(ids), KnowledgeChunk.active.is_(True))
                .values(active=False)
                .returning(KnowledgeChunk.chunk_id)
            )
        )
        .scalars()
        .all()
    )
    await db.execute(
        update(KnowledgeDocument)
        .where(KnowledgeDocument.id.in_(ids))
        .values(state="deleted", updated_at=datetime.now(UTC))
    )
    await append_event(
        db,
        complaint_id=None,
        actor_type="admin",
        actor_id=principal.subject_id,
        action="knowledge_deleted",
        detail={"document_key": document.document_key, "versions": len(ids)},
        trace_id=getattr(request.state, "trace_id", None),
    )
    await db.commit()
    settings = get_settings()
    for row in versions:
        if row.storage_key:
            delete_document(settings, row.storage_key)
    from app.domain.search.cache import purge_search_caches

    await purge_search_caches(settings)
    return DeleteOut(
        document_key=document.document_key,
        documents_deleted=len(ids),
        chunks_deactivated=len(deactivated),
    )


@router.get("/jobs", response_model=list[JobOut])
async def list_jobs(
    principal: AdminReader,
    db: Db,
    state: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[JobOut]:
    query = select(IndexJob).order_by(IndexJob.created_at.desc(), IndexJob.job_id.desc())
    if state:
        query = query.where(IndexJob.state == state)
    rows = (await db.scalars(query.limit(limit))).all()
    return [_job_out(row) for row in rows]


@router.post("/reindex", response_model=ReindexOut)
async def reindex_documents(
    body: ReindexIn,
    request: Request,
    principal: AdminWriter,
    auth: Auth,
    db: Db,
) -> Response:
    entry = await claim(db, request, auth.settings, principal, "admin.knowledge.reindex", body)
    if entry.replay is not None:
        entry.replay.headers["Cache-Control"] = "no-store"
        return entry.replay

    query = select(KnowledgeDocument).where(KnowledgeDocument.state == "indexed")
    if body.document_id:
        source = await db.get(KnowledgeDocument, body.document_id)
        if source is None:
            raise AppError(ErrorCode.NOT_FOUND)
        query = select(KnowledgeDocument).where(
            KnowledgeDocument.document_key == source.document_key,
            KnowledgeDocument.state == "indexed",
        )
    sources = (await db.scalars(query)).all()
    if not body.document_id and not body.all:
        sources = []
    job_ids: list[str] = []
    queued_documents: list[str] = []
    now = datetime.now(UTC)
    for source in sources:
        current_version = await db.scalar(
            select(func.max(KnowledgeDocument.version)).where(
                KnowledgeDocument.document_key == source.document_key
            )
        )
        clone_id = new_ulid()
        clone = KnowledgeDocument(
            id=clone_id,
            document_key=source.document_key,
            title=source.title,
            doc_type=source.doc_type,
            language=source.language,
            acl=source.acl,
            version=int(current_version or source.version) + 1,
            state="uploaded",
            sha256=source.sha256,
            source=source.source,
            storage_key=source.storage_key,
            size_bytes=source.size_bytes,
            uploaded_by=principal.subject_id,
            created_at=now,
            updated_at=now,
        )
        db.add(clone)
        await db.flush()
        job = IndexJob(
            job_id=new_ulid(),
            document_id=clone_id,
            kind="reindex",
            state="queued",
            created_at=now,
        )
        db.add(job)
        job_ids.append(job.job_id)
        queued_documents.append(clone_id)
    await append_event(
        db,
        complaint_id=None,
        actor_type="admin",
        actor_id=principal.subject_id,
        action="knowledge_reindex_requested",
        detail={"queued": len(job_ids)},
        trace_id=getattr(request.state, "trace_id", None),
    )
    await db.commit()
    for document_id in queued_documents:
        _enqueue_safely(document_id)
    response = await entry.finish(202, ReindexOut(queued=len(job_ids), job_ids=job_ids))
    response.headers["Cache-Control"] = "no-store"
    return response
