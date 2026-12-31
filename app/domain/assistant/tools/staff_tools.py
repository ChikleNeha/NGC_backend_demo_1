"""Staff assistant tools (spec 9.2): summarize_case, draft_reply, get_decision_trace.

Thin wrappers over existing domain data. They read only, use masked text and never
decide, approve, reject or change a complaint. Sealed complaints are refused.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import new_ulid
from app.config import Settings, get_settings
from app.db.models import AiOutput, Complaint, ComplaintEvent
from app.domain.assistant.tools.registry import (
    RateLimitPolicy,
    RetryPolicy,
    ToolContext,
    ToolError,
    ToolErrorCode,
    ToolSpec,
    register,
)
from app.domain.clusters import (
    ClusterDetail,
    ClusterNotFound,
    UnknownClusterAction,
    get_cluster_detail,
)
from app.domain.clusters import apply_cluster_action as apply_cluster_action_domain
from app.domain.complaint_views import complaint_detail_for_actor, is_sealed
from app.domain.guard import prepare_untrusted_for_model
from app.domain.masking import mask_text
from app.llm import complete as llm_complete
from app.llm.types import ChatMessage, LLMError

STAFF_ROLES: tuple[str, ...] = ("officer", "admin")
PUBLIC_ID_PATTERN = r"^GRV-\d{5,8}$"


def _settings(ctx: ToolContext) -> Settings:
    settings = ctx.settings
    if isinstance(settings, Settings):
        return settings
    return get_settings()


async def _load_scoped(session: AsyncSession, ctx: ToolContext, public_id: str) -> Complaint:
    complaint = await session.scalar(select(Complaint).where(Complaint.public_id == public_id))
    if complaint is None:
        raise ToolError(ToolErrorCode.NOT_FOUND, retryable=False)
    role = ctx.principal.role
    if role == "admin":
        return complaint
    if role == "officer":
        if complaint.department_id not in ctx.principal.department_ids:
            raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)
        return complaint
    raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)


async def _authorize_staff(session: AsyncSession, ctx: ToolContext, raw: Any) -> None:
    public_id = ""
    if isinstance(raw, dict):
        public_id = str(raw.get("public_id") or "")
    if not public_id:
        raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)
    await _load_scoped(session, ctx, public_id)


async def _masked_facts(
    session: AsyncSession, ctx: ToolContext, complaint: Complaint
) -> dict[str, Any]:
    view = await complaint_detail_for_actor(
        session,
        public_id=complaint.public_id,
        principal=ctx.principal,
        language=ctx.language,
        allow_staff=True,
    )
    facts: dict[str, Any] = {
        "public_id": complaint.public_id,
        "status": complaint.status,
        "category_id": complaint.category_id,
        "department_id": complaint.department_id,
        "filed_at": complaint.filed_at.isoformat() if complaint.filed_at else None,
        "text_masked": mask_text(complaint.text_masked or ""),
    }
    if view is not None:
        facts["status_label"] = view.status_label
        facts["category_label"] = view.category_label
        facts["department_name"] = view.department_name
        facts["timeline"] = [
            {"at": item.at.isoformat(), "label": item.label} for item in view.timeline
        ]
        facts["promises"] = [
            {"kind": item.kind, "status": item.status, "text": item.text} for item in view.promises
        ]
    return facts


# --------------------------------------------------------------------------- summarize_case


class SummarizeCaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_id: str = Field(pattern=PUBLIC_ID_PATTERN)
    language: Literal["en", "mr", "hi"] | None = None


class SummarizeCaseOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary_text: str
    ai_generated: bool = True
    facts: dict[str, Any]
    source_ids: list[str]


class _SummaryLLM(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary_text: str = Field(max_length=600)


_SUMMARY_SYSTEM = (
    "You summarize one civic complaint for a staff officer. Use only the facts given in "
    "the untrusted data block. Never invent a date, status, department or promise. Keep "
    "the summary under 600 characters and do not repeat personal details. Reply JSON "
    'only: {"summary_text": "<text>"}.'
)


async def _summarize_case(
    session: AsyncSession, ctx: ToolContext, args: BaseModel
) -> SummarizeCaseOutput:
    if not isinstance(args, SummarizeCaseInput):
        raise ToolError(ToolErrorCode.INTERNAL, retryable=False)
    complaint = await _load_scoped(session, ctx, args.public_id)
    if is_sealed(complaint):
        raise ToolError(ToolErrorCode.POLICY_BLOCKED, retryable=False)
    facts = await _masked_facts(session, ctx, complaint)
    source_ids = [f"complaint:{complaint.public_id}"]
    data_text = prepare_untrusted_for_model(json.dumps(facts, ensure_ascii=False, default=str))
    summary_text = ""
    try:
        response = await llm_complete(
            route="respond_staff",
            system=_SUMMARY_SYSTEM,
            messages=[ChatMessage(role="user", content=data_text or "")],
            response_schema=_SummaryLLM,
            prompt_version="assistant/staff_summarize/v1",
            actor_id=ctx.principal.subject_id,
            actor_role="staff",
            data_classification="real",
            db=session,
            trace_id=ctx.trace_id,
            settings=_settings(ctx),
        )
        parsed = response.parsed
        if isinstance(parsed, _SummaryLLM):
            summary_text = mask_text(parsed.summary_text.strip())[:600]
    except LLMError:
        summary_text = ""
    return SummarizeCaseOutput(
        summary_text=summary_text,
        ai_generated=True,
        facts=facts,
        source_ids=source_ids,
    )


SUMMARIZE_CASE = ToolSpec(
    name="summarize_case",
    version="v1",
    description=(
        "Write a short masked summary of one complaint and its history for a staff member. "
        "Sealed complaints are refused."
    ),
    input_model=SummarizeCaseInput,
    output_model=SummarizeCaseOutput,
    permissions=STAFF_ROLES,
    side_effects=False,
    confirmation_mode="none",
    timeout_ms=15000,
    retry=RetryPolicy(max_retries=1, base_delay_ms=200),
    rate_limit=RateLimitPolicy(max_calls=20, window_seconds=60),
    cache="none",
    handler=_summarize_case,
    authorize=_authorize_staff,
    source_ids=lambda payload: list(payload.get("source_ids") or []),
)


# --------------------------------------------------------------------------- draft_reply


class DraftReplyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_id: str = Field(pattern=PUBLIC_ID_PATTERN)
    tone: Literal["formal", "simple"] = "simple"
    language: Literal["en", "mr", "hi"] | None = None
    key_points: list[str] = Field(default_factory=list, max_length=5)


class DraftReplyOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_text: str
    ai_draft: bool = True
    policy_citations: list[str]
    reading_level_note: str
    output_id: str | None = None


class _DraftLLM(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_text: str = Field(max_length=1200)
    reading_level_note: str = Field(default="", max_length=200)


_DRAFT_SYSTEM = (
    "You draft a reply from a staff officer to a citizen about one complaint. The draft "
    "is for the officer to edit and is never sent automatically. Use only the masked facts "
    "given in the untrusted data block. Stay calm, plain and short; one next step; no "
    "promise beyond the facts. Never repeat personal data. Reply JSON only: "
    '{"draft_text": "<text>", "reading_level_note": "<note>"}.'
)


async def _draft_reply(
    session: AsyncSession, ctx: ToolContext, args: BaseModel
) -> DraftReplyOutput:
    if not isinstance(args, DraftReplyInput):
        raise ToolError(ToolErrorCode.INTERNAL, retryable=False)
    complaint = await _load_scoped(session, ctx, args.public_id)
    if is_sealed(complaint):
        raise ToolError(ToolErrorCode.POLICY_BLOCKED, retryable=False)
    if bool(complaint.sensitive):
        raise ToolError(ToolErrorCode.POLICY_BLOCKED, retryable=False)
    facts = await _masked_facts(session, ctx, complaint)
    facts["key_points"] = [mask_text(point) for point in args.key_points]
    facts["tone"] = args.tone
    language = args.language or ctx.language
    data_text = prepare_untrusted_for_model(json.dumps(facts, ensure_ascii=False, default=str))
    draft_text = ""
    reading_note = ""
    try:
        response = await llm_complete(
            route="draft_reply",
            system=_DRAFT_SYSTEM,
            messages=[ChatMessage(role="user", content=data_text or "")],
            response_schema=_DraftLLM,
            prompt_version="assistant/staff_draft/v1",
            actor_id=ctx.principal.subject_id,
            actor_role="staff",
            data_classification="real",
            db=session,
            trace_id=ctx.trace_id,
            settings=_settings(ctx),
        )
        parsed = response.parsed
        if isinstance(parsed, _DraftLLM):
            draft_text = mask_text(parsed.draft_text.strip())[:1200]
            reading_note = mask_text(parsed.reading_level_note.strip())[:200]
    except LLMError:
        draft_text = ""
    output_id = new_ulid()
    session.add(
        AiOutput(
            output_id=output_id,
            complaint_id=complaint.complaint_id,
            tool_name="draft_reply",
            kind="draft_reply",
            language=language,
            text_masked=draft_text,
            ai_label="ai_draft",
            model="standard",
            source_ids=[f"complaint:{complaint.public_id}"],
            created_by=ctx.principal.subject_id,
        )
    )
    await session.flush()
    return DraftReplyOutput(
        draft_text=draft_text,
        ai_draft=True,
        policy_citations=[f"complaint:{complaint.public_id}"],
        reading_level_note=reading_note,
        output_id=output_id,
    )


DRAFT_REPLY = ToolSpec(
    name="draft_reply",
    version="v1",
    description=(
        "Draft a masked reply to the citizen for a staff officer to edit. It never sends "
        "anything. Sealed and sensitive complaints are refused."
    ),
    input_model=DraftReplyInput,
    output_model=DraftReplyOutput,
    permissions=STAFF_ROLES,
    side_effects=True,  # commits the ai_outputs row; no confirmation required
    confirmation_mode="none",
    timeout_ms=15000,
    retry=RetryPolicy(max_retries=1, base_delay_ms=200),
    rate_limit=RateLimitPolicy(max_calls=20, window_seconds=60),
    cache="none",
    handler=_draft_reply,
    authorize=_authorize_staff,
    source_ids=lambda payload: list(payload.get("policy_citations") or []),
)


# --------------------------------------------------------------------------- get_decision_trace


class DecisionTraceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_id: str = Field(pattern=PUBLIC_ID_PATTERN)


class TraceStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step: str
    rule: str
    result: str
    at: datetime


class DecisionTraceOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    steps: list[TraceStep]
    policy_rule_ids: list[str]
    trace_url: str | None = None


async def _get_decision_trace(
    session: AsyncSession, ctx: ToolContext, args: BaseModel
) -> DecisionTraceOutput:
    if not isinstance(args, DecisionTraceInput):
        raise ToolError(ToolErrorCode.INTERNAL, retryable=False)
    complaint = await _load_scoped(session, ctx, args.public_id)
    if is_sealed(complaint):
        raise ToolError(ToolErrorCode.POLICY_BLOCKED, retryable=False)
    events = list(
        await session.scalars(
            select(ComplaintEvent)
            .where(ComplaintEvent.complaint_id == complaint.complaint_id)
            .order_by(ComplaintEvent.event_id)
        )
    )
    steps: list[TraceStep] = []
    rule_ids: set[str] = set()
    for event in events:
        rule = event.policy_rule or event.agent_name or event.actor_type
        if event.policy_rule:
            rule_ids.add(event.policy_rule)
        result = event.to_status or event.action
        steps.append(
            TraceStep(
                step=event.action,
                rule=str(rule),
                result=str(result),
                at=event.created_at,
            )
        )
    trace_url: str | None = None
    if ctx.principal.role == "admin":
        base = getattr(_settings(ctx), "api_base_url", None) or ""
        trace_url = (
            f"{base}/v1/admin/audit/complaints/{complaint.public_id}"
            if base
            else (f"/v1/admin/audit/complaints/{complaint.public_id}")
        )
    return DecisionTraceOutput(steps=steps, policy_rule_ids=sorted(rule_ids), trace_url=trace_url)


GET_DECISION_TRACE = ToolSpec(
    name="get_decision_trace",
    version="v1",
    description=(
        "Explain why the system routed, flagged or grouped a complaint, using masked events."
    ),
    input_model=DecisionTraceInput,
    output_model=DecisionTraceOutput,
    permissions=STAFF_ROLES,
    side_effects=False,
    confirmation_mode="none",
    timeout_ms=2000,
    retry=RetryPolicy(max_retries=2, base_delay_ms=200),
    rate_limit=RateLimitPolicy(max_calls=30, window_seconds=60),
    cache="none",
    handler=_get_decision_trace,
    authorize=_authorize_staff,
)


# --------------------------------------------------------------------------- cluster tools


def _cluster_scope(ctx: ToolContext) -> tuple[str, ...] | None:
    if ctx.principal.role == "admin":
        return None
    return tuple(ctx.principal.department_ids)


async def _load_cluster_for_ctx(
    session: AsyncSession, ctx: ToolContext, cluster_id: str
) -> ClusterDetail:
    if ctx.principal.role not in STAFF_ROLES:
        raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)
    try:
        return await get_cluster_detail(
            session, cluster_id=cluster_id, department_scope=_cluster_scope(ctx)
        )
    except ClusterNotFound:
        raise ToolError(ToolErrorCode.NOT_FOUND, retryable=False) from None


def _cluster_id_from_raw(raw: Any) -> str:
    if isinstance(raw, dict):
        return str(raw.get("cluster_id") or "")
    return ""


async def _authorize_cluster_summary(session: AsyncSession, ctx: ToolContext, raw: Any) -> None:
    cluster_id = _cluster_id_from_raw(raw)
    if not cluster_id:
        raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)
    await _load_cluster_for_ctx(session, ctx, cluster_id)


async def _authorize_cluster_action(session: AsyncSession, ctx: ToolContext, raw: Any) -> None:
    cluster_id = _cluster_id_from_raw(raw)
    if not cluster_id:
        raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)
    detail = await _load_cluster_for_ctx(session, ctx, cluster_id)
    if detail.cluster.sealed or any(
        member.sensitive or member.identity_hidden for member in detail.members
    ):
        raise ToolError(ToolErrorCode.POLICY_BLOCKED, retryable=False)


class ClusterSummaryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cluster_id: str = Field(min_length=1, max_length=64)


class ClusterSummaryMember(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_id: str
    status: str
    filed_at: datetime
    masked_snippet: str | None = None


class ClusterSummaryOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cluster_id: str
    category_id: str | None
    category_label: str | None
    department_id: str | None
    status: str
    size: int
    sealed: bool
    sealed_member_count: int
    shared_summary: str | None
    risk_level: str | None = None
    risk_score: float | None = None
    root_cause_review_flagged: bool = False
    masked_members: list[ClusterSummaryMember]
    source_ids: list[str]


async def _get_cluster_summary(
    session: AsyncSession, ctx: ToolContext, args: BaseModel
) -> ClusterSummaryOutput:
    if not isinstance(args, ClusterSummaryInput):
        raise ToolError(ToolErrorCode.INTERNAL, retryable=False)
    detail = await _load_cluster_for_ctx(session, ctx, args.cluster_id)
    info = detail.cluster
    sealed_member_count = 0
    masked_members: list[ClusterSummaryMember] = []
    for member in detail.members:
        if member.sensitive or member.identity_hidden:
            sealed_member_count += 1
            continue
        masked_members.append(
            ClusterSummaryMember(
                public_id=member.public_id,
                status=member.status,
                filed_at=member.filed_at,
                masked_snippet=mask_text(member.masked_snippet) if member.masked_snippet else None,
            )
        )
    source_ids = [f"cluster:{info.cluster_id}"]
    source_ids.extend(f"complaint:{member.public_id}" for member in masked_members)
    return ClusterSummaryOutput(
        cluster_id=info.cluster_id,
        category_id=info.category_id,
        category_label=info.category_label,
        department_id=info.department_id,
        status=info.status,
        size=info.size,
        sealed=info.sealed,
        sealed_member_count=sealed_member_count,
        shared_summary=info.shared_summary,
        risk_level=info.risk_level,
        risk_score=info.risk_score,
        root_cause_review_flagged=info.root_cause_review_flagged,
        masked_members=masked_members,
        source_ids=source_ids,
    )


GET_CLUSTER_SUMMARY = ToolSpec(
    name="get_cluster_summary",
    version="v1",
    description=(
        "Read a duplicate cluster summary and masked member snippets for a staff member "
        "inside their department. Sealed and sensitive members are omitted."
    ),
    input_model=ClusterSummaryInput,
    output_model=ClusterSummaryOutput,
    permissions=STAFF_ROLES,
    side_effects=False,
    confirmation_mode="none",
    timeout_ms=3000,
    retry=RetryPolicy(max_retries=1, base_delay_ms=200),
    rate_limit=RateLimitPolicy(max_calls=30, window_seconds=60),
    cache="none",
    handler=_get_cluster_summary,
    authorize=_authorize_cluster_summary,
    source_ids=lambda payload: list(payload.get("source_ids") or []),
)


class ClusterActionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cluster_id: str = Field(min_length=1, max_length=64)
    action: Literal[
        "merge_members",
        "mark_duplicate",
        "assign_officer",
        "escalate",
        "confirm",
        "reject",
        "split",
    ]
    complaint_ids: list[str] = Field(default_factory=list, max_length=200)
    staff_id: str | None = Field(default=None, max_length=64)


class ClusterActionOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cluster_id: str
    action: str
    status: str
    member_count: int
    outcome: str
    rule_id: str
    applied: bool
    review_id: str | None = None


async def _apply_cluster_action(
    session: AsyncSession, ctx: ToolContext, args: BaseModel
) -> ClusterActionOutput:
    if not isinstance(args, ClusterActionInput):
        raise ToolError(ToolErrorCode.INTERNAL, retryable=False)
    detail = await _load_cluster_for_ctx(session, ctx, args.cluster_id)
    if detail.cluster.sealed or any(
        member.sensitive or member.identity_hidden for member in detail.members
    ):
        raise ToolError(ToolErrorCode.POLICY_BLOCKED, retryable=False)
    try:
        result = await apply_cluster_action_domain(
            session,
            cluster_id=args.cluster_id,
            action=args.action,
            actor_type=ctx.principal.role,
            actor_id=ctx.principal.subject_id,
            department_scope=_cluster_scope(ctx),
            complaint_ids=args.complaint_ids,
            staff_id=args.staff_id,
            trace_id=ctx.trace_id,
        )
    except UnknownClusterAction:
        raise ToolError(ToolErrorCode.VALIDATION_ERROR, retryable=False) from None
    except ClusterNotFound:
        raise ToolError(ToolErrorCode.NOT_FOUND, retryable=False) from None
    except ValueError:
        raise ToolError(ToolErrorCode.VALIDATION_ERROR, retryable=False) from None
    return ClusterActionOutput(
        cluster_id=result.cluster_id,
        action=result.action,
        status=result.status,
        member_count=result.member_count,
        outcome=result.outcome,
        rule_id=result.rule_id,
        applied=result.applied,
        review_id=result.review_id,
    )


APPLY_CLUSTER_ACTION = ToolSpec(
    name="apply_cluster_action",
    version="v1",
    description=(
        "Apply a whitelisted reversible action to a duplicate cluster. Always requires "
        "confirmation. Refused for sealed or sensitive members."
    ),
    input_model=ClusterActionInput,
    output_model=ClusterActionOutput,
    permissions=STAFF_ROLES,
    side_effects=True,
    confirmation_mode="required",
    timeout_ms=5000,
    retry=RetryPolicy(max_retries=1, base_delay_ms=200),
    rate_limit=RateLimitPolicy(max_calls=20, window_seconds=60),
    cache="none",
    handler=_apply_cluster_action,
    authorize=_authorize_cluster_action,
)


def register_staff_tools() -> None:
    from app.domain.assistant.tools.registry import registry

    existing = registry()
    for spec in (
        SUMMARIZE_CASE,
        DRAFT_REPLY,
        GET_DECISION_TRACE,
        GET_CLUSTER_SUMMARY,
        APPLY_CLUSTER_ACTION,
    ):
        if not existing.has(spec.name):
            register(spec)


register_staff_tools()
