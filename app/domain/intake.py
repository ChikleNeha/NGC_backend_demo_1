"""Intake drafts: start, access, binding and field updates (spec 9.2, 14). No LLM.

Nothing here commits. The caller commits, so idempotency and the work stay together.
`citizen_id` is the signed-in citizen, or None for an anonymous caller.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import FieldCipher, constant_time_equals, new_token, new_ulid, token_hash
from app.config import Settings
from app.db.models.complaint import IntakeSession
from app.db.models.reference import Category
from app.domain.guard import guard_text
from app.domain.masking import mask_text
from app.domain.sensitivity import SEEN_KEY, Flags

# Spec 8.1: a draft lasts until submit or expiry (24 hours). M6 purges abandoned
# rows after 7 days (spec 20.3).
DRAFT_TTL = timedelta(hours=24)
IST = timedelta(hours=5, minutes=30)
MAX_DESCRIPTION = 4000

Language = Literal["en", "mr", "hi"]
Place = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Description = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_DESCRIPTION)
]


class DraftFields(BaseModel):
    """What a client may set. Omitted or null fields are left as they are."""

    model_config = ConfigDict(extra="forbid")
    description: Description | None = None
    category_id: str | None = None
    taluka: Place | None = None
    locality: Place | None = None
    started_on: date | None = None
    affected_count: Annotated[int, Field(ge=1, le=1_000_000)] | None = None


class DraftView(BaseModel):
    draft: dict[str, Any]
    missing_required: list[str]
    next_question_key: str | None


def _context(session_id: str) -> str:
    return f"intake_sessions.description:{session_id}"


async def start_session(
    db: AsyncSession, *, language: str, filed_for_other: bool, citizen_id: str | None
) -> tuple[IntakeSession, str | None]:
    """Return the session and, for anonymous callers only, its secret token."""
    token = None if citizen_id else new_token()
    session = IntakeSession(
        session_id=new_ulid(),
        citizen_id=citizen_id,
        anon_token_hash=token_hash(token) if token else None,
        language=language,
        filed_for_other=int(filed_for_other),
        draft_json={},
        status="open",
        expires_at=datetime.now(UTC) + DRAFT_TTL,
    )
    db.add(session)
    await db.flush()
    return session, token


async def open_session(
    db: AsyncSession, session_id: str, *, citizen_id: str | None, token: str | None
) -> IntakeSession:
    """Lock the session, check the caller owns it, and bind it on first sign-in.

    Once bound, only that citizen gets in and the token is dead. The row lock makes
    binding atomic. Every refusal is NOT_FOUND, so ids can't be probed.
    """
    session = await db.scalar(
        select(IntakeSession)
        .where(IntakeSession.session_id == session_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if session is None:
        raise AppError(ErrorCode.NOT_FOUND)

    if session.citizen_id is not None:
        if citizen_id != session.citizen_id:
            raise AppError(ErrorCode.NOT_FOUND)
    else:
        if not (
            token
            and session.anon_token_hash
            and constant_time_equals(token_hash(token), session.anon_token_hash)
        ):
            raise AppError(ErrorCode.NOT_FOUND)
        if citizen_id:
            session.citizen_id = citizen_id
            session.anon_token_hash = None

    if session.status == "submitted":
        raise AppError(ErrorCode.CONFLICT, "This complaint has already been submitted.")
    if session.status != "open" or session.expires_at <= datetime.now(UTC):
        raise AppError(ErrorCode.NOT_FOUND)
    return session


async def update_draft(
    db: AsyncSession,
    session: IntakeSession,
    fields: DraftFields,
    cipher: FieldCipher,
    *,
    settings: Settings | None = None,
) -> None:
    """Apply changes to a session returned by open_session."""
    changes = fields.model_dump(mode="json", exclude_none=True)
    draft = dict(session.draft_json)

    description = changes.pop("description", None)
    if description is not None:
        sealed = cipher.encrypt(description, _context(session.session_id))
        session.description_enc = sealed.blob
        session.description_key_id = sealed.key_id
        await guard_text(
            db,
            description,
            source_type="intake",
            source_id=session.session_id,
            settings=settings,
        )

    if fields.started_on and fields.started_on > (datetime.now(UTC) + IST).date():
        raise AppError(ErrorCode.VALIDATION_ERROR, "The start date can't be in the future.")

    if category_id := changes.get("category_id"):
        category = await db.get(Category, category_id)
        if category is None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "Unknown category.")
        # Flags only ratchet up. The client never writes SEEN_KEY.
        seen = Flags.from_json(draft.get(SEEN_KEY)) | Flags(
            bool(category.sensitive), bool(category.identity_hiding)
        )
        draft[SEEN_KEY] = seen.to_json()

    for name in ("taluka", "locality"):
        if name in changes:
            await guard_text(
                db,
                changes[name],
                source_type="intake",
                source_id=session.session_id,
                settings=settings,
            )
            changes[name] = mask_text(changes[name])

    session.draft_json = draft | changes
    await db.flush()


def read_description(session: IntakeSession, cipher: FieldCipher) -> str | None:
    if session.description_enc is None or session.description_key_id is None:
        return None
    return cipher.decrypt(
        session.description_key_id, session.description_enc, _context(session.session_id)
    )


def draft_view(session: IntakeSession, cipher: FieldCipher) -> DraftView:
    """For the owner only. Server keys such as the seen flags are never included."""
    draft = {k: v for k, v in session.draft_json.items() if not k.startswith("_")}
    if description := read_description(session, cipher):
        draft["description"] = description

    missing = [name for name in ("description", "taluka", "locality") if not draft.get(name)]
    if "description" in missing:
        next_key: str | None = "ask_description"
    else:
        next_key = "ask_locality" if missing else None  # one question covers taluka too
    return DraftView(draft=draft, missing_required=missing, next_question_key=next_key)
