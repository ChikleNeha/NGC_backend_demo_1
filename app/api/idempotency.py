"""Idempotency-Key handling (spec 12.1).

One transaction per request: claim the key, do the work, finish(). Nothing may commit
between claim and finish. A failed request rolls back, which frees the key. A concurrent
duplicate waits on the row and then replays the stored response.
"""

import base64
import json
import uuid
from dataclasses import dataclass
from datetime import timedelta

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import ColumnElement, func, null, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import client_ip
from app.api.errors import AppError, ErrorCode
from app.auth.crypto import FieldCipher, keyed_hash
from app.auth.sessions import Principal
from app.config import Settings
from app.db.models.outbox import IdempotencyKey

KEY_HEADER = "Idempotency-Key"
MAX_KEY_LENGTH = 128
TTL = timedelta(hours=24)


def _invalid(detail: str) -> AppError:
    return AppError(ErrorCode.VALIDATION_ERROR, detail)


def _is_uuid4(value: str) -> bool:
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == value.lower()


def _read_key(request: Request, anonymous: bool) -> str:
    key = request.headers.get(KEY_HEADER, "")
    if anonymous:
        if not _is_uuid4(key):
            raise _invalid(f"{KEY_HEADER} must be a random UUIDv4.")
        return key.lower()
    if not 0 < len(key) <= MAX_KEY_LENGTH:
        raise _invalid(f"{KEY_HEADER} is required, up to {MAX_KEY_LENGTH} characters.")
    return key


@dataclass
class Idempotency:
    db: AsyncSession
    cipher: FieldCipher
    subject_key: str
    endpoint: str
    key: str
    replay: JSONResponse | None = None  # set when this request was already answered

    def _where(self) -> tuple[ColumnElement[bool], ...]:
        return (
            IdempotencyKey.subject_key == self.subject_key,
            IdempotencyKey.endpoint == self.endpoint,
            IdempotencyKey.idem_key == self.key,
        )

    def _context(self) -> str:
        return f"idempotency_keys:{self.subject_key}:{self.endpoint}:{self.key}"

    async def finish(self, status_code: int, body: BaseModel) -> JSONResponse:
        """Store the response encrypted and commit it together with the work."""
        content = body.model_dump(mode="json")
        sealed = self.cipher.encrypt(json.dumps(content), self._context())
        await self.db.execute(
            update(IdempotencyKey)
            .where(*self._where())
            .values(
                status_code=status_code,
                response_body={
                    "key_id": sealed.key_id,
                    "blob": base64.b64encode(sealed.blob).decode(),
                },
            )
        )
        await self.db.commit()
        return JSONResponse(content, status_code=status_code)


async def claim(
    db: AsyncSession,
    request: Request,
    settings: Settings,
    principal: Principal | None,
    endpoint: str,
    body: BaseModel | None,
) -> Idempotency:
    """Take the key for this request, or load the stored answer into `.replay`."""
    key = _read_key(request, anonymous=principal is None)
    if principal is None:
        ip_hash = keyed_hash(settings.phone_pepper, "idem_ip", client_ip(request))
        subject_key = f"anon:{ip_hash}"
    else:
        subject_key = f"{principal.role}:{principal.subject_id}"

    # Keyed, because the body can hold complaint text. The path covers ids in the URL.
    canonical = json.dumps(
        [request.url.path, body.model_dump(mode="json") if body else None], sort_keys=True
    )
    request_hash = keyed_hash(settings.phone_pepper, "idem_request", canonical)
    entry = Idempotency(db, FieldCipher.from_settings(settings), subject_key, endpoint, key)

    # One statement: insert a new key, or take over an expired one. A live row is left
    # unchanged but stays locked until this transaction ends.
    statement = (
        insert(IdempotencyKey)
        .values(
            subject_key=subject_key,
            endpoint=endpoint,
            idem_key=key,
            request_hash=request_hash,
        )
        .on_conflict_do_update(
            index_elements=["subject_key", "endpoint", "idem_key"],
            set_={
                "request_hash": request_hash,
                "status_code": None,
                "response_body": null(),
                "created_at": func.now(),
            },
            where=IdempotencyKey.created_at <= func.now() - TTL,
        )
        .returning(IdempotencyKey.idem_key)
    )
    if await db.scalar(statement) is not None:
        return entry

    stored_hash, status_code, stored = (
        await db.execute(
            select(
                IdempotencyKey.request_hash,
                IdempotencyKey.status_code,
                IdempotencyKey.response_body,
            ).where(*entry._where())
        )
    ).one()
    if stored_hash != request_hash:
        raise AppError(ErrorCode.CONFLICT, f"This {KEY_HEADER} was used for a different request.")
    if status_code is None or stored is None:
        raise AppError(ErrorCode.CONFLICT, "This request has no stored response.")
    plaintext = entry.cipher.decrypt(
        stored["key_id"], base64.b64decode(stored["blob"]), entry._context()
    )
    entry.replay = JSONResponse(json.loads(plaintext), status_code=status_code)
    return entry
