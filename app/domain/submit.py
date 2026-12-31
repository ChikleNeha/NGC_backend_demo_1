"""File a complaint from an intake draft (spec 9.2, 14). No LLM. The caller commits."""

import secrets
from datetime import UTC, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import FieldCipher, new_ulid
from app.config import Settings
from app.db.models.complaint import Complaint, Promise
from app.db.models.identity import Citizen
from app.db.models.outbox import Outbox
from app.db.models.reference import Category
from app.db.models.silent import ClientSubmission
from app.domain.fix_watcher import link_fix_watch
from app.domain.guard import guard_text
from app.domain.intake import build_draft_view, open_session, resolve_active_policy
from app.domain.masking import mask_text
from app.domain.policy import store_field_answers
from app.domain.routing import change_status, route
from app.domain.sensitivity import SEEN_KEY, Flags, screen
from app.domain.state_machine import Actor, Status

PUBLIC_ID_ATTEMPTS = 5

Email = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
]


ClientSubmissionId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:-]{8,64}$")]


class SubmitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    discreet_messages: bool = True
    filed_for_other: bool = False
    consent_confirmed: bool = False
    email: Email | None = None
    client_submission_id: ClientSubmissionId | None = None


class PromiseOut(BaseModel):
    kind: str
    text: str
    due_at: datetime
    status: str


class SubmitOut(BaseModel):
    public_id: str
    status: str
    promises: list[PromiseOut]
    notification_queued: bool
    replayed: bool = False


async def _new_public_id(db: AsyncSession) -> str:
    # The unique constraint covers the rare race; the request then rolls back and can retry.
    for _ in range(PUBLIC_ID_ATTEMPTS):
        public_id = f"GRV-{secrets.randbelow(900_000) + 100_000}"
        query = select(Complaint.complaint_id).where(Complaint.public_id == public_id)
        if await db.scalar(query) is None:
            return public_id
    raise AppError(ErrorCode.INTERNAL_ERROR)


async def _submit_out(db: AsyncSession, complaint: Complaint, *, replayed: bool) -> SubmitOut:
    promises = await db.scalars(
        select(Promise).where(Promise.complaint_id == complaint.complaint_id).order_by(Promise.seq)
    )
    return SubmitOut(
        public_id=complaint.public_id,
        status=complaint.status,
        promises=[
            PromiseOut(kind=p.kind, text=p.text, due_at=p.due_at, status=p.status) for p in promises
        ],
        notification_queued=True,
        replayed=replayed,
    )


async def replayed_submission(
    db: AsyncSession, *, citizen_id: str, client_submission_id: str | None
) -> SubmitOut | None:
    """Return the earlier result for a client submission id, if one exists."""
    if not client_submission_id:
        return None
    submission = await db.get(ClientSubmission, (citizen_id, client_submission_id))
    if submission is None:
        return None
    complaint = await db.get(Complaint, submission.complaint_id)
    if complaint is None:
        return None
    return await _submit_out(db, complaint, replayed=True)


async def _lock_client_submission(
    db: AsyncSession, citizen_id: str, client_submission_id: str
) -> None:
    """Serialize concurrent submits for one (citizen, client_submission_id)."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:a), hashtext(:b))"),
        {"a": f"client_submission:{citizen_id}", "b": client_submission_id},
    )


async def submit_complaint(
    db: AsyncSession,
    session_id: str,
    body: SubmitIn,
    *,
    citizen_id: str,
    token: str | None,
    cipher: FieldCipher,
    settings: Settings | None = None,
) -> SubmitOut:
    if body.client_submission_id:
        await _lock_client_submission(db, citizen_id, body.client_submission_id)
        replay = await replayed_submission(
            db, citizen_id=citizen_id, client_submission_id=body.client_submission_id
        )
        if replay is not None:
            return replay
    session = await open_session(db, session_id, citizen_id=citizen_id, token=token)
    view = await build_draft_view(db, session, cipher)
    if view.missing_required or view.invalid_fields:
        if view.missing_required:
            detail = "Missing: " + ", ".join(view.missing_required) + "."
        else:
            detail = "Some answers are invalid."
        raise AppError(
            ErrorCode.VALIDATION_ERROR,
            detail,
            extra={
                "missing_fields": view.missing_required,
                "invalid_fields": view.invalid_fields,
            },
        )
    for_other = bool(session.filed_for_other) or body.filed_for_other
    if for_other and not body.consent_confirmed:
        raise AppError(
            ErrorCode.VALIDATION_ERROR, "Consent is required to file for another person."
        )

    category_id = view.draft.get("category_id")
    if not isinstance(category_id, str):
        category_id = None
    category = await db.get(Category, category_id) if category_id else None
    taluka = view.draft.get("taluka")
    version, policy = await resolve_active_policy(
        db, category_id, taluka if isinstance(taluka, str) else None
    )
    seen = Flags.from_json(session.draft_json.get(SEEN_KEY))
    if policy is not None:
        category_flags: Flags | None = Flags(policy.sensitive, policy.identity_hiding)
    elif category is not None:
        category_flags = Flags(bool(category.sensitive), bool(category.identity_hiding))
    else:
        category_flags = None
    screening = screen(seen, category_flags)

    now = datetime.now(UTC)
    complaint_id = new_ulid()
    description = view.draft["description"]
    original = cipher.encrypt(description, f"complaints.text_original:{complaint_id}")
    complaint = Complaint(
        complaint_id=complaint_id,
        public_id=await _new_public_id(db),
        citizen_id=citizen_id,
        filed_by_helper=int(for_other),
        helper_consent_at=now if for_other else None,
        language=session.language,
        input_mode="assisted" if for_other else "text",
        text_original_enc=original.blob,
        text_key_id=original.key_id,
        text_masked=mask_text(description),
        category_id=category_id,
        taluka=view.draft["taluka"],
        locality=view.draft["locality"],
        sensitive=int(screening.flags.sensitive),
        identity_hidden=int(screening.flags.identity_hiding),
        # Sealed complaints are always discreet.
        discreet_messages=int(body.discreet_messages or screening.flags.sealed),
        status=Status.DRAFT.value,
        status_changed_at=now,
        filed_at=now,
        policy_version_id=version.policy_version_id if version is not None else None,
    )
    db.add(complaint)

    if body.email:
        citizen = await db.get_one(Citizen, citizen_id)
        sealed = cipher.encrypt(body.email, f"citizens.email:{citizen_id}")
        citizen.email_enc, citizen.email_key_id = sealed.blob, sealed.key_id

    await db.flush()
    if body.client_submission_id:
        db.add(
            ClientSubmission(
                citizen_id=citizen_id,
                client_submission_id=body.client_submission_id,
                complaint_id=complaint_id,
                created_at=now,
            )
        )
    if view.answers:
        await store_field_answers(
            db,
            owner_type="complaint",
            owner_id=complaint_id,
            answers=view.answers,
            cipher=cipher,
        )
    for free_text in (description, view.draft["taluka"], view.draft["locality"]):
        await guard_text(
            db,
            str(free_text),
            source_type="complaint",
            source_id=complaint_id,
            complaint_id=complaint_id,
            settings=settings,
        )
    await change_status(db, complaint, Status.SUBMITTED, Actor.CITIZEN, actor_id=citizen_id)
    await route(db, complaint, screening, seen, policy=policy)
    # Fix Watcher links a repeat complaint to an earlier closed case without
    # changing this complaint's own ID, status, timeline events or promises.
    await link_fix_watch(db, complaint, settings=settings, now=now)

    session.status = "submitted"
    db.add(
        Outbox(
            id=new_ulid(),
            topic="notification.complaint_submitted",
            payload={"complaint_id": complaint_id},
        )
    )
    await db.flush()

    return await _submit_out(db, complaint, replayed=False)
