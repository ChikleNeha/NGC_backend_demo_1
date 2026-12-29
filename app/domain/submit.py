"""File a complaint from an intake draft (spec 9.2, 14). No LLM. The caller commits."""

import secrets
from datetime import UTC, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import FieldCipher, new_ulid
from app.config import Settings
from app.db.models.complaint import Complaint, Promise
from app.db.models.identity import Citizen
from app.db.models.outbox import Outbox
from app.db.models.reference import Category
from app.domain.guard import guard_text
from app.domain.intake import draft_view, open_session
from app.domain.masking import mask_text
from app.domain.routing import change_status, route
from app.domain.sensitivity import SEEN_KEY, Flags, screen
from app.domain.state_machine import Actor, Status

PUBLIC_ID_ATTEMPTS = 5

Email = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
]


class SubmitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    discreet_messages: bool = True
    filed_for_other: bool = False
    consent_confirmed: bool = False
    email: Email | None = None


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


async def _new_public_id(db: AsyncSession) -> str:
    # The unique constraint covers the rare race; the request then rolls back and can retry.
    for _ in range(PUBLIC_ID_ATTEMPTS):
        public_id = f"GRV-{secrets.randbelow(900_000) + 100_000}"
        query = select(Complaint.complaint_id).where(Complaint.public_id == public_id)
        if await db.scalar(query) is None:
            return public_id
    raise AppError(ErrorCode.INTERNAL_ERROR)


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
    session = await open_session(db, session_id, citizen_id=citizen_id, token=token)
    view = draft_view(session, cipher)
    if view.missing_required:
        raise AppError(
            ErrorCode.VALIDATION_ERROR, "Missing: " + ", ".join(view.missing_required) + "."
        )
    for_other = bool(session.filed_for_other) or body.filed_for_other
    if for_other and not body.consent_confirmed:
        raise AppError(
            ErrorCode.VALIDATION_ERROR, "Consent is required to file for another person."
        )

    category_id = view.draft.get("category_id")
    category = await db.get(Category, category_id) if category_id else None
    seen = Flags.from_json(session.draft_json.get(SEEN_KEY))
    screening = screen(
        seen,
        Flags(bool(category.sensitive), bool(category.identity_hiding)) if category else None,
    )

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
        category_id=category.category_id if category else None,
        taluka=view.draft["taluka"],
        locality=view.draft["locality"],
        sensitive=int(screening.flags.sensitive),
        identity_hidden=int(screening.flags.identity_hiding),
        # Sealed complaints are always discreet.
        discreet_messages=int(body.discreet_messages or screening.flags.sealed),
        status=Status.DRAFT.value,
        status_changed_at=now,
        filed_at=now,
    )
    db.add(complaint)

    if body.email:
        citizen = await db.get_one(Citizen, citizen_id)
        sealed = cipher.encrypt(body.email, f"citizens.email:{citizen_id}")
        citizen.email_enc, citizen.email_key_id = sealed.blob, sealed.key_id

    await db.flush()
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
    await route(db, complaint, screening, seen)

    session.status = "submitted"
    db.add(
        Outbox(
            id=new_ulid(),
            topic="notification.complaint_submitted",
            payload={"complaint_id": complaint_id},
        )
    )
    await db.flush()

    promises = await db.scalars(
        select(Promise).where(Promise.complaint_id == complaint_id).order_by(Promise.seq)
    )
    return SubmitOut(
        public_id=complaint.public_id,
        status=complaint.status,
        promises=[
            PromiseOut(kind=p.kind, text=p.text, due_at=p.due_at, status=p.status) for p in promises
        ],
        notification_queued=True,
    )
