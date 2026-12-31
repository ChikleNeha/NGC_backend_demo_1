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
from app.db.models.policy import PolicyCategory, PolicyVersion
from app.db.models.reference import Category
from app.domain.clock import business_now
from app.domain.guard import guard_text
from app.domain.masking import mask_text
from app.domain.policy import (
    EffectivePolicy,
    active_policy_version,
    effective_policy,
    evaluate_field_answers,
    load_field_answers,
    store_field_answers,
)
from app.domain.sensitivity import SEEN_KEY, Flags

# Ext5: drafts stay open for 30 days on the business clock; retention purges
# abandoned drafts using the same configured setting.
DEFAULT_DRAFT_TTL_DAYS = 30
DRAFT_TTL = timedelta(days=DEFAULT_DRAFT_TTL_DAYS)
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
    answers: dict[str, Any] | None = None


class DraftView(BaseModel):
    draft: dict[str, Any]
    required_fields: list[dict[str, Any]] = Field(default_factory=list)
    answers: dict[str, Any] = Field(default_factory=dict)
    missing_required: list[str]
    invalid_fields: list[str] = Field(default_factory=list)
    next_question_key: str | None
    evidence_mode: str | None = None


def _context(session_id: str) -> str:
    return f"intake_sessions.description:{session_id}"


def draft_ttl_days(settings: Settings | None) -> int:
    if settings is None:
        return DEFAULT_DRAFT_TTL_DAYS
    return max(1, int(settings.draft_ttl_days))


def draft_ttl(settings: Settings | None) -> timedelta:
    return timedelta(days=draft_ttl_days(settings))


async def start_session(
    db: AsyncSession,
    *,
    language: str,
    filed_for_other: bool,
    citizen_id: str | None,
    settings: Settings | None = None,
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
        expires_at=await business_now(db) + draft_ttl(settings),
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
    if session.status != "open" or session.expires_at <= await business_now(db):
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
    changes = fields.model_dump(mode="json", exclude_none=True, exclude={"answers"})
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
        policy_category = None
        version = await active_policy_version(db)
        if version is not None:
            policy_category = await db.get(PolicyCategory, (version.policy_version_id, category_id))
        category = await db.get(Category, category_id) if policy_category is None else None
        if policy_category is None and category is None:
            raise AppError(ErrorCode.VALIDATION_ERROR, "Unknown category.")
        # Flags only ratchet up. The client never writes SEEN_KEY.
        sensitive = (
            bool(policy_category.sensitive)
            if policy_category is not None
            else bool(category.sensitive)  # type: ignore[union-attr]
        )
        identity_hiding = (
            bool(policy_category.identity_hiding)
            if policy_category is not None
            else bool(category.identity_hiding)  # type: ignore[union-attr]
        )
        seen = Flags.from_json(draft.get(SEEN_KEY)) | Flags(sensitive, identity_hiding)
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
    if fields.answers is not None:
        await store_field_answers(
            db,
            owner_type="intake",
            owner_id=session.session_id,
            answers=fields.answers,
            cipher=cipher,
        )
    await db.flush()


def read_description(session: IntakeSession, cipher: FieldCipher) -> str | None:
    if session.description_enc is None or session.description_key_id is None:
        return None
    return cipher.decrypt(
        session.description_key_id, session.description_enc, _context(session.session_id)
    )


async def resolve_active_policy(
    db: AsyncSession, category_id: str | None, taluka: str | None
) -> tuple[PolicyVersion | None, EffectivePolicy | None]:
    version = await active_policy_version(db)
    if version is None or category_id is None:
        return version, None
    try:
        policy = await effective_policy(db, version.policy_version_id, category_id, taluka)
    except LookupError:
        return version, None
    return version, policy


async def build_draft_view(
    db: AsyncSession, session: IntakeSession, cipher: FieldCipher
) -> DraftView:
    draft = session.draft_json
    category_id = draft.get("category_id")
    taluka = draft.get("taluka")
    _, policy = await resolve_active_policy(
        db,
        category_id if isinstance(category_id, str) else None,
        taluka if isinstance(taluka, str) else None,
    )
    answers = await load_field_answers(
        db, owner_type="intake", owner_id=session.session_id, cipher=cipher
    )
    return draft_view(session, cipher, answers=answers, policy=policy)


def draft_view(
    session: IntakeSession,
    cipher: FieldCipher,
    *,
    answers: dict[str, Any] | None = None,
    policy: EffectivePolicy | None = None,
) -> DraftView:
    """For the owner only. Server keys such as the seen flags are never included."""
    draft = {k: v for k, v in session.draft_json.items() if not k.startswith("_")}
    if description := read_description(session, cipher):
        draft["description"] = description
    current_answers = dict(answers or {})

    missing = [name for name in ("description", "taluka", "locality") if not draft.get(name)]
    policy_missing: list[str] = []
    invalid: list[str] = []
    definitions = policy.field_definitions if policy is not None else ()
    if policy is not None:
        policy_missing, invalid = evaluate_field_answers(definitions, current_answers)
    all_missing = missing + policy_missing

    if "description" in missing:
        next_key: str | None = "ask_description"
    elif missing:
        next_key = "ask_locality"  # one question covers taluka too
    elif policy_missing:
        next_key = policy_missing[0]
    elif invalid:
        next_key = invalid[0]
    else:
        next_key = None
    return DraftView(
        draft=draft,
        required_fields=[definition.to_json() for definition in definitions],
        answers=current_answers,
        missing_required=all_missing,
        invalid_fields=invalid,
        next_question_key=next_key,
        evidence_mode=policy.evidence_mode if policy is not None else None,
    )
