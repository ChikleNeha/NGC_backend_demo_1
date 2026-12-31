"""The five assistant write tools (spec 8.5, 9.2).

They are thin wrappers over existing domain code and always require a pending
confirmation when invoked from the model; a confirmed call executes exactly once
with the confirmation id as its idempotency key.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import FieldCipher, keyed_hash, new_ulid
from app.config import Settings, get_settings
from app.db.models import (
    Citizen,
    Complaint,
    Conversation,
    Feedback,
    Outbox,
    Promise,
)
from app.domain.assistant.messages import catalog_message
from app.domain.assistant.state import ConversationState, transition
from app.domain.assistant.tools.registry import (
    RateLimitPolicy,
    RetryPolicy,
    ToolContext,
    ToolError,
    ToolErrorCode,
    ToolSpec,
    register,
)
from app.domain.audit import append_event
from app.domain.escalation import trigger_escalation
from app.domain.masking import mask_text
from app.domain.promises import settle_promise
from app.domain.routing import change_status
from app.domain.state_machine import Actor, Status
from app.domain.submit import SubmitIn
from app.domain.submit import submit_complaint as submit_complaint_domain

ALL_ROLES: tuple[str, ...] = ("citizen", "officer", "admin")
PUBLIC_ID_PATTERN = r"^GRV-\d{5,8}$"
REOPEN_WINDOW_DAYS = 14
ESCALATION_REASONS = (
    "user_request",
    "low_confidence",
    "tool_failure",
    "policy_conflict",
    "crisis",
    "abuse",
    "other",
)


def _settings(ctx: ToolContext) -> Settings:
    settings = ctx.settings
    if isinstance(settings, Settings):
        return settings
    return get_settings()


def _map_app_error(error: AppError) -> ToolError:
    mapping = {
        ErrorCode.VALIDATION_ERROR: ToolErrorCode.VALIDATION_ERROR,
        ErrorCode.NOT_FOUND: ToolErrorCode.NOT_FOUND,
        ErrorCode.FORBIDDEN: ToolErrorCode.FORBIDDEN,
        ErrorCode.CONFLICT: ToolErrorCode.CONFLICT,
        ErrorCode.RATE_LIMITED: ToolErrorCode.RATE_LIMITED,
    }
    return ToolError(mapping.get(error.code, ToolErrorCode.INTERNAL), retryable=False)


# --------------------------------------------------------------------------- submit_complaint


class SubmitContact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    phone: str | None = Field(default=None, max_length=30)
    email: str | None = Field(
        default=None,
        max_length=254,
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    )


class SubmitComplaintInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=64)
    contact: SubmitContact | None = None
    discreet_messages: bool = True
    filed_for_other: bool = False
    consent_confirmed: bool = False


class SubmitPromiseOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str
    text: str
    due_at: datetime
    status: str


class SubmitComplaintOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_id: str
    status: str
    promises: list[SubmitPromiseOut]
    notification_queued: bool


async def _authorize_submit(session: AsyncSession, ctx: ToolContext, raw: Any) -> None:
    if ctx.principal.role != "citizen":
        raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)


async def _submit_complaint(
    session: AsyncSession, ctx: ToolContext, args: BaseModel
) -> SubmitComplaintOutput:
    if not isinstance(args, SubmitComplaintInput):
        raise ToolError(ToolErrorCode.INTERNAL, retryable=False)
    settings = _settings(ctx)
    cipher = FieldCipher.from_settings(settings)
    body = SubmitIn(
        discreet_messages=args.discreet_messages,
        filed_for_other=args.filed_for_other,
        consent_confirmed=args.consent_confirmed,
        email=args.contact.email if args.contact else None,
    )
    try:
        result = await submit_complaint_domain(
            session,
            args.session_id,
            body,
            citizen_id=ctx.principal.subject_id,
            token=None,
            cipher=cipher,
            settings=settings,
        )
    except AppError as error:
        raise _map_app_error(error) from None
    return SubmitComplaintOutput(
        public_id=result.public_id,
        status=result.status,
        promises=[
            SubmitPromiseOut(kind=item.kind, text=item.text, due_at=item.due_at, status=item.status)
            for item in result.promises
        ],
        notification_queued=result.notification_queued,
    )


SUBMIT_COMPLAINT = ToolSpec(
    name="submit_complaint",
    version="v1",
    description="File the complaint from the confirmed draft.",
    input_model=SubmitComplaintInput,
    output_model=SubmitComplaintOutput,
    permissions=("citizen",),
    side_effects=True,
    confirmation_mode="required",
    timeout_ms=5000,
    retry=RetryPolicy(max_retries=2, base_delay_ms=200),
    rate_limit=RateLimitPolicy(max_calls=5, window_seconds=3600),
    cache="none",
    handler=_submit_complaint,
    authorize=_authorize_submit,
)


# --------------------------------------------------------------------------- add_complaint_info

NoteText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1500)]
CommentText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
EscalationNoteText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]


class AddComplaintInfoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_id: str = Field(pattern=PUBLIC_ID_PATTERN)
    note: NoteText | None = None
    attachment_ids: list[str] | None = Field(default=None, max_length=20)

    @model_validator(mode="after")
    def _has_content(self) -> AddComplaintInfoInput:
        if not (self.note and self.note.strip()) and not self.attachment_ids:
            raise ValueError("provide a note or attachment ids")
        return self


class AddComplaintInfoOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_id: str
    status: str
    event_id: int


async def _authorize_add_info(session: AsyncSession, ctx: ToolContext, raw: Any) -> None:
    if ctx.principal.role != "citizen":
        raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)


async def _add_complaint_info(
    session: AsyncSession, ctx: ToolContext, args: BaseModel
) -> AddComplaintInfoOutput:
    if not isinstance(args, AddComplaintInfoInput):
        raise ToolError(ToolErrorCode.INTERNAL, retryable=False)
    complaint = await session.scalar(
        select(Complaint)
        .where(
            Complaint.public_id == args.public_id,
            Complaint.citizen_id == ctx.principal.subject_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if complaint is None:
        raise ToolError(ToolErrorCode.NOT_FOUND, retryable=False)
    if complaint.status in (Status.CLOSED.value, Status.REJECTED.value):
        raise ToolError(ToolErrorCode.CONFLICT, retryable=False)
    masked_note = mask_text(args.note) if args.note else None
    event = await append_event(
        session,
        complaint_id=complaint.complaint_id,
        actor_type=ctx.principal.role,
        actor_id=ctx.principal.subject_id,
        action="citizen_message",
        reason=masked_note,
        detail={
            "note_length": len(args.note) if args.note else 0,
            "attachment_count": len(args.attachment_ids or []),
        },
        trace_id=ctx.trace_id,
    )
    if complaint.status == Status.AWAITING_INFO.value:
        await change_status(
            session,
            complaint,
            Status.IN_PROGRESS,
            Actor.CITIZEN,
            actor_id=ctx.principal.subject_id,
        )
    await session.flush()
    return AddComplaintInfoOutput(
        public_id=complaint.public_id,
        status=complaint.status,
        event_id=event.event_id,
    )


ADD_COMPLAINT_INFO = ToolSpec(
    name="add_complaint_info",
    version="v1",
    description="Add a text note or attachment to an open complaint the caller owns.",
    input_model=AddComplaintInfoInput,
    output_model=AddComplaintInfoOutput,
    permissions=("citizen",),
    side_effects=True,
    confirmation_mode="required",
    timeout_ms=5000,
    retry=RetryPolicy(max_retries=2, base_delay_ms=200),
    rate_limit=RateLimitPolicy(max_calls=20, window_seconds=60),
    cache="none",
    handler=_add_complaint_info,
    authorize=_authorize_add_info,
)


# --------------------------------------------------------------------------- confirm_resolution


class ConfirmResolutionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_id: str = Field(pattern=PUBLIC_ID_PATTERN)
    fixed: bool
    comment: CommentText | None = None


class ConfirmResolutionOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_id: str
    new_status: str
    escalated: bool


async def _authorize_confirm_resolution(session: AsyncSession, ctx: ToolContext, raw: Any) -> None:
    if ctx.principal.role != "citizen":
        raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)


async def _settle_resolution(session: AsyncSession, complaint: Complaint) -> None:
    promise = await session.scalar(
        select(Promise).where(
            Promise.complaint_id == complaint.complaint_id,
            Promise.kind == "resolution",
            Promise.status == "pending",
        )
    )
    if promise:
        await settle_promise(session, promise.promise_id, kept=datetime.now(UTC) <= promise.due_at)


async def _confirm_resolution(
    session: AsyncSession, ctx: ToolContext, args: BaseModel
) -> ConfirmResolutionOutput:
    if not isinstance(args, ConfirmResolutionInput):
        raise ToolError(ToolErrorCode.INTERNAL, retryable=False)
    complaint = await session.scalar(
        select(Complaint)
        .where(
            Complaint.public_id == args.public_id,
            Complaint.citizen_id == ctx.principal.subject_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if complaint is None:
        raise ToolError(ToolErrorCode.NOT_FOUND, retryable=False)
    now = datetime.now(UTC)
    settings = _settings(ctx)
    detail: dict[str, str | int | bool | None] = {"fixed": args.fixed}
    masked_comment = mask_text(args.comment) if args.comment else None
    if masked_comment:
        detail["comment_hmac"] = keyed_hash(
            settings.phone_pepper, "resolution_comment", masked_comment
        )

    if args.fixed:
        if complaint.sensitive:
            raise ToolError(ToolErrorCode.POLICY_BLOCKED, retryable=False)
        if complaint.status != Status.RESOLVED_PENDING_CONFIRMATION.value:
            raise ToolError(ToolErrorCode.CONFLICT, retryable=False)
        await change_status(
            session,
            complaint,
            Status.CLOSED,
            Actor.CITIZEN,
            actor_id=ctx.principal.subject_id,
            detail=detail,
        )
        complaint.closed_at = now
        await _settle_resolution(session, complaint)
        await append_event(
            session,
            complaint_id=complaint.complaint_id,
            actor_type=ctx.principal.role,
            actor_id=ctx.principal.subject_id,
            action="resolution_confirmed",
            detail=detail,
            trace_id=ctx.trace_id,
        )
        new_status, escalated = Status.CLOSED.value, False
    else:
        if complaint.status == Status.RESOLVED_PENDING_CONFIRMATION.value:
            pass
        elif complaint.status == Status.CLOSED.value:
            closed_at = complaint.closed_at or complaint.status_changed_at
            if now - closed_at > timedelta(days=REOPEN_WINDOW_DAYS):
                raise ToolError(ToolErrorCode.CONFLICT, retryable=False)
        else:
            raise ToolError(ToolErrorCode.CONFLICT, retryable=False)
        await change_status(
            session,
            complaint,
            Status.REOPENED,
            Actor.CITIZEN,
            actor_id=ctx.principal.subject_id,
            detail=detail,
        )
        complaint.reopened_count = (complaint.reopened_count or 0) + 1
        complaint.closed_at = None
        await append_event(
            session,
            complaint_id=complaint.complaint_id,
            actor_type=ctx.principal.role,
            actor_id=ctx.principal.subject_id,
            action="resolution_disputed",
            detail=detail,
            trace_id=ctx.trace_id,
        )
        await change_status(
            session,
            complaint,
            Status.ESCALATED,
            Actor.SYSTEM,
            detail={"reason": "citizen_dispute"},
        )
        await trigger_escalation(
            session,
            complaint,
            "dispute",
            now_key=f"dispute:{complaint.complaint_id}:{complaint.reopened_count}",
        )
        new_status, escalated = Status.REOPENED.value, True

    if masked_comment:
        session.add(
            Feedback(
                feedback_id=new_ulid(),
                complaint_id=complaint.complaint_id,
                confirmed_resolved=int(args.fixed),
                comment=masked_comment,
            )
        )
    await session.flush()
    return ConfirmResolutionOutput(
        public_id=complaint.public_id, new_status=new_status, escalated=escalated
    )


CONFIRM_RESOLUTION = ToolSpec(
    name="confirm_resolution",
    version="v1",
    description="Tell the system whether the problem was fixed.",
    input_model=ConfirmResolutionInput,
    output_model=ConfirmResolutionOutput,
    permissions=("citizen",),
    side_effects=True,
    confirmation_mode="required",
    timeout_ms=5000,
    retry=RetryPolicy(max_retries=2, base_delay_ms=200),
    rate_limit=RateLimitPolicy(max_calls=20, window_seconds=60),
    cache="none",
    handler=_confirm_resolution,
    authorize=_authorize_confirm_resolution,
)


# --------------------------------------------------------------------------- update_preferences


class UpdatePreferencesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: Literal["en", "mr", "hi"] | None = None
    discreet_messages: bool | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> UpdatePreferencesInput:
        if self.language is None and self.discreet_messages is None:
            raise ValueError("provide language or discreet_messages")
        return self


class UpdatePreferencesOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: str
    discreet_messages: bool


async def _authorize_preferences(session: AsyncSession, ctx: ToolContext, raw: Any) -> None:
    if ctx.principal.role != "citizen":
        raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)


async def _update_preferences(
    session: AsyncSession, ctx: ToolContext, args: BaseModel
) -> UpdatePreferencesOutput:
    if not isinstance(args, UpdatePreferencesInput):
        raise ToolError(ToolErrorCode.INTERNAL, retryable=False)
    citizen = await session.get(Citizen, ctx.principal.subject_id)
    if citizen is None:
        raise ToolError(ToolErrorCode.NOT_FOUND, retryable=False)
    if args.language is not None:
        citizen.preferred_language = args.language
    if args.discreet_messages is not None:
        citizen.discreet_messages = int(args.discreet_messages)
        # Sensitive complaints always stay discreet regardless of the preference.
        await session.execute(
            update(Complaint)
            .where(
                Complaint.citizen_id == citizen.citizen_id,
                Complaint.sensitive == 0,
            )
            .values(discreet_messages=int(args.discreet_messages))
        )
        await session.execute(
            update(Complaint)
            .where(Complaint.citizen_id == citizen.citizen_id, Complaint.sensitive != 0)
            .values(discreet_messages=1)
        )
    await session.flush()
    return UpdatePreferencesOutput(
        language=citizen.preferred_language,
        discreet_messages=bool(citizen.discreet_messages),
    )


UPDATE_PREFERENCES = ToolSpec(
    name="update_preferences",
    version="v1",
    description="Change language or whether messages hide complaint details.",
    input_model=UpdatePreferencesInput,
    output_model=UpdatePreferencesOutput,
    permissions=("citizen",),
    side_effects=True,
    confirmation_mode="required",
    timeout_ms=2000,
    retry=RetryPolicy(max_retries=2, base_delay_ms=200),
    rate_limit=RateLimitPolicy(max_calls=20, window_seconds=60),
    cache="none",
    handler=_update_preferences,
    authorize=_authorize_preferences,
)


# --------------------------------------------------------------------------- escalate_to_human


class EscalateToHumanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=64)
    reason: Literal[
        "user_request",
        "low_confidence",
        "tool_failure",
        "policy_conflict",
        "crisis",
        "abuse",
        "other",
    ]
    note: EscalationNoteText | None = None


class EscalateToHumanOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_id: str
    handoff_status: str
    expected_response_text: str


async def _authorize_escalate(session: AsyncSession, ctx: ToolContext, raw: Any) -> None:
    if ctx.principal.role not in ALL_ROLES:
        raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)


async def _escalate_to_human(
    session: AsyncSession, ctx: ToolContext, args: BaseModel
) -> EscalateToHumanOutput:
    if not isinstance(args, EscalateToHumanInput):
        raise ToolError(ToolErrorCode.INTERNAL, retryable=False)
    conversation = await session.get(Conversation, args.conversation_id)
    if conversation is None:
        raise ToolError(ToolErrorCode.NOT_FOUND, retryable=False)
    if ctx.principal.role == "citizen" and conversation.subject_id != ctx.principal.subject_id:
        raise ToolError(ToolErrorCode.NOT_FOUND, retryable=False)

    review_id = new_ulid()
    priority = "critical" if args.reason == "crisis" else "normal"
    if conversation.state != ConversationState.HANDED_OFF.value:
        try:
            transition(conversation, ConversationState.HANDED_OFF.value, datetime.now(UTC))
        except ValueError:
            conversation.state = ConversationState.HANDED_OFF.value
            conversation.updated_at = datetime.now(UTC)
    from app.domain.assistant.edge_cases import duty_contact

    payload: dict[str, object] = {
        "review_id": review_id,
        "conversation_id": conversation.id,
        "reason": args.reason,
        "priority": priority,
    }
    if args.reason == "crisis":
        contact = duty_contact(_settings(ctx))
        if contact:
            payload["duty_contact"] = contact
    session.add(
        Outbox(
            id=new_ulid(),
            topic="admin_alert.assistant_escalation",
            payload=payload,
        )
    )
    # Only the masked note text may ever be stored; raw text never reaches the DB.
    masked_note = mask_text(args.note) if args.note else None
    detail: dict[str, str | int | bool | None] = {
        "review_id": review_id,
        "conversation_id": conversation.id,
        "reason": args.reason,
        "priority": priority,
        "handoff_status": ConversationState.HANDED_OFF.value,
        "note_length": len(args.note) if args.note else 0,
    }
    if masked_note:
        detail["note_masked"] = masked_note
    await append_event(
        session,
        complaint_id=None,
        actor_type=ctx.principal.role,
        actor_id=ctx.principal.subject_id,
        action="assistant_escalation",
        detail=detail,
        trace_id=ctx.trace_id,
    )
    await session.flush()
    return EscalateToHumanOutput(
        review_id=review_id,
        handoff_status=ConversationState.HANDED_OFF.value,
        expected_response_text=catalog_message("escalation_expected_response", ctx.language),
    )


ESCALATE_TO_HUMAN = ToolSpec(
    name="escalate_to_human",
    version="v1",
    description="Hand the conversation to a person and create a review item.",
    input_model=EscalateToHumanInput,
    output_model=EscalateToHumanOutput,
    permissions=ALL_ROLES,
    side_effects=True,
    confirmation_mode="none",
    timeout_ms=3000,
    retry=RetryPolicy(max_retries=2, base_delay_ms=200),
    rate_limit=RateLimitPolicy(max_calls=10, window_seconds=3600),
    cache="none",
    handler=_escalate_to_human,
    authorize=_authorize_escalate,
)


def register_write_tools() -> None:
    from app.domain.assistant.tools.registry import registry

    existing = registry()
    for spec in (
        SUBMIT_COMPLAINT,
        ADD_COMPLAINT_INFO,
        CONFIRM_RESOLUTION,
        UPDATE_PREFERENCES,
        ESCALATE_TO_HUMAN,
    ):
        if not existing.has(spec.name):
            register(spec)


register_write_tools()
