"""The three read-only assistant tools (spec 9.2).

They are thin wrappers over existing domain code:
  * lookup_complaint   -> app.domain.complaint_views.complaint_detail_for_actor
  * list_my_complaints -> app.domain.complaint_views.list_own_complaints
  * get_policy_info    -> active policy snapshot (app.domain.policy)
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, ErrorCode
from app.db.models import Category, Department, PolicyCategory, PolicyDepartment
from app.domain.assistant.tools.registry import (
    RateLimitPolicy,
    RetryPolicy,
    ToolContext,
    ToolError,
    ToolErrorCode,
    ToolSpec,
    register,
)
from app.domain.complaint_views import complaint_detail_for_actor, list_own_complaints
from app.domain.policy import active_policy_version

ALL_ROLES: tuple[str, ...] = ("citizen", "officer", "admin")
STAFF_ROLES: tuple[str, ...] = ("officer", "admin")
PUBLIC_ID_PATTERN = r"^GRV-\d{5,8}$"


def _map_app_error(error: AppError) -> ToolError:
    mapping = {
        ErrorCode.VALIDATION_ERROR: ToolErrorCode.VALIDATION_ERROR,
        ErrorCode.NOT_FOUND: ToolErrorCode.NOT_FOUND,
        ErrorCode.FORBIDDEN: ToolErrorCode.FORBIDDEN,
        ErrorCode.CONFLICT: ToolErrorCode.CONFLICT,
    }
    return ToolError(mapping.get(error.code, ToolErrorCode.INTERNAL), retryable=False)


# --------------------------------------------------------------------------- lookup_complaint


class LookupComplaintInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    public_id: str = Field(
        pattern=PUBLIC_ID_PATTERN, description="Complaint number, e.g. GRV-123456"
    )


class PromiseOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: str
    text: str
    due_at: datetime
    status: str


class TimelineOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    at: datetime
    label: str


class LookupComplaintOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    public_id: str
    status: str
    status_label: str
    category_label: str | None
    department_name: str | None
    filed_at: datetime
    last_update_at: datetime
    sla_due_at: datetime | None
    assigned: bool
    promises: list[PromiseOut]
    timeline: list[TimelineOut]
    sealed: bool


async def _authorize_lookup(session: AsyncSession, ctx: ToolContext, raw: Any) -> None:
    if ctx.principal.role not in ALL_ROLES:
        raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)


async def _lookup_complaint(
    session: AsyncSession, ctx: ToolContext, args: BaseModel
) -> LookupComplaintOutput:
    if not isinstance(args, LookupComplaintInput):
        raise ToolError(ToolErrorCode.INTERNAL, retryable=False)
    view = await complaint_detail_for_actor(
        session,
        public_id=args.public_id,
        principal=ctx.principal,
        language=ctx.language,
        allow_staff=True,
    )
    if view is None:
        raise ToolError(ToolErrorCode.NOT_FOUND, retryable=False)
    return LookupComplaintOutput(
        public_id=view.public_id,
        status=view.status,
        status_label=view.status_label,
        category_label=view.category_label,
        department_name=view.department_name,
        filed_at=view.filed_at,
        last_update_at=view.last_update_at,
        sla_due_at=view.sla_due_at,
        assigned=view.assigned,
        promises=[
            PromiseOut(kind=item.kind, text=item.text, due_at=item.due_at, status=item.status)
            for item in view.promises
        ],
        timeline=[TimelineOut(at=item.at, label=item.label) for item in view.timeline],
        sealed=view.sealed,
    )


LOOKUP_COMPLAINT = ToolSpec(
    name="lookup_complaint",
    version="v1",
    description=(
        "Get the current status, timeline and promises of one complaint by its number. "
        "Only the complaint owner, an officer in its department, or an admin may see it."
    ),
    input_model=LookupComplaintInput,
    output_model=LookupComplaintOutput,
    permissions=ALL_ROLES,
    side_effects=False,
    confirmation_mode="none",
    timeout_ms=2000,
    retry=RetryPolicy(max_retries=2, base_delay_ms=200),
    rate_limit=RateLimitPolicy(max_calls=30, window_seconds=60),
    cache="none",
    handler=_lookup_complaint,
    authorize=_authorize_lookup,
)


# --------------------------------------------------------------------------- list_my_complaints


class ListMyComplaintsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status_filter: Literal["open", "closed", "all"] = "all"
    limit: int = Field(default=10, ge=1, le=20)
    cursor: str | None = None


class MyComplaintOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    public_id: str
    status_label: str
    category_label: str | None
    filed_at: datetime
    last_update_at: datetime


class ListMyComplaintsOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[MyComplaintOut]
    next_cursor: str | None


async def _authorize_list_mine(session: AsyncSession, ctx: ToolContext, raw: Any) -> None:
    if ctx.principal.role != "citizen":
        raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)


async def _list_my_complaints(
    session: AsyncSession, ctx: ToolContext, args: BaseModel
) -> ListMyComplaintsOutput:
    if not isinstance(args, ListMyComplaintsInput):
        raise ToolError(ToolErrorCode.INTERNAL, retryable=False)
    try:
        views, next_cursor = await list_own_complaints(
            session,
            citizen_id=ctx.principal.subject_id,
            language=ctx.language,
            status_filter=args.status_filter,
            limit=args.limit,
            cursor=args.cursor,
        )
    except AppError as error:
        raise _map_app_error(error) from None
    return ListMyComplaintsOutput(
        items=[
            MyComplaintOut(
                public_id=view.public_id,
                status_label=view.status_label,
                category_label=view.category_label,
                filed_at=view.filed_at,
                last_update_at=view.last_update_at,
            )
            for view in views
        ],
        next_cursor=next_cursor,
    )


LIST_MY_COMPLAINTS = ToolSpec(
    name="list_my_complaints",
    version="v1",
    description="List the caller's own complaints, newest first.",
    input_model=ListMyComplaintsInput,
    output_model=ListMyComplaintsOutput,
    permissions=("citizen",),
    side_effects=False,
    confirmation_mode="none",
    timeout_ms=2000,
    retry=RetryPolicy(max_retries=2, base_delay_ms=200),
    rate_limit=RateLimitPolicy(max_calls=20, window_seconds=60),
    cache="none",
    handler=_list_my_complaints,
    authorize=_authorize_list_mine,
)


# --------------------------------------------------------------------------- get_policy_info


class GetPolicyInfoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category_id: str | None = None
    category_name: str | None = None
    language: Literal["en", "mr", "hi"] | None = None

    @model_validator(mode="after")
    def _one_identifier(self) -> GetPolicyInfoInput:
        if bool(self.category_id) == bool(self.category_name):
            raise ValueError("provide exactly one of category_id or category_name")
        return self


class GetPolicyInfoOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category_id: str
    label: str
    department_name: str | None
    sla_days: int
    sensitive: bool | None
    identity_hiding: bool
    auto_resolution_allowed: bool
    priority: str | None


async def _authorize_policy(session: AsyncSession, ctx: ToolContext, raw: Any) -> None:
    if ctx.principal.role not in ALL_ROLES:
        raise ToolError(ToolErrorCode.FORBIDDEN, retryable=False)


async def _policy_from_snapshot(
    session: AsyncSession, args: GetPolicyInfoInput
) -> GetPolicyInfoOutput | None:
    version = await active_policy_version(session)
    if version is None:
        return None
    query = select(PolicyCategory).where(
        PolicyCategory.policy_version_id == version.policy_version_id
    )
    if args.category_id:
        query = query.where(PolicyCategory.category_id == args.category_id)
    else:
        name = func.lower(args.category_name or "")
        query = query.where(
            (func.lower(PolicyCategory.category) == name)
            | (func.lower(func.coalesce(PolicyCategory.subcategory, "")) == name)
        )
    category = await session.scalar(query.limit(1))
    if category is None:
        return None
    department = await session.get(
        PolicyDepartment, (version.policy_version_id, category.responsible_department_id)
    )
    department_name = (
        department.department_name if department is not None else category.responsible_department
    )
    label = (
        f"{category.category} - {category.subcategory}"
        if category.subcategory
        else category.category
    )
    return GetPolicyInfoOutput(
        category_id=category.category_id,
        label=label,
        department_name=department_name,
        sla_days=int(category.sla_days),
        sensitive=bool(category.sensitive),
        identity_hiding=bool(category.identity_hiding),
        auto_resolution_allowed=bool(category.auto_resolution_allowed),
        priority=category.default_priority,
    )


async def _policy_from_legacy(
    session: AsyncSession, args: GetPolicyInfoInput
) -> GetPolicyInfoOutput | None:
    query = select(Category)
    if args.category_id:
        query = query.where(Category.category_id == args.category_id)
    else:
        name = func.lower(args.category_name or "")
        query = query.where(
            (func.lower(Category.category) == name)
            | (func.lower(func.coalesce(Category.subcategory, "")) == name)
        )
    category = await session.scalar(query.limit(1))
    if category is None:
        return None
    department = await session.get(Department, category.responsible_department_id)
    label = (
        f"{category.category} - {category.subcategory}"
        if category.subcategory
        else category.category
    )
    return GetPolicyInfoOutput(
        category_id=category.category_id,
        label=label,
        department_name=department.name if department is not None else None,
        sla_days=int(category.sla_days),
        sensitive=bool(category.sensitive),
        identity_hiding=bool(category.identity_hiding),
        auto_resolution_allowed=bool(category.auto_resolution_allowed),
        priority=category.priority,
    )


async def _get_policy_info(
    session: AsyncSession, ctx: ToolContext, args: BaseModel
) -> GetPolicyInfoOutput:
    if not isinstance(args, GetPolicyInfoInput):
        raise ToolError(ToolErrorCode.INTERNAL, retryable=False)
    result = await _policy_from_snapshot(session, args)
    if result is None:
        result = await _policy_from_legacy(session, args)
    if result is None:
        raise ToolError(ToolErrorCode.NOT_FOUND, retryable=False)
    return result


def _redact_policy(payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """The sensitivity flag is shown to staff only (spec 9.2)."""
    if ctx.principal.role not in STAFF_ROLES:
        payload["sensitive"] = None
    return payload


GET_POLICY_INFO = ToolSpec(
    name="get_policy_info",
    version="v1",
    description=(
        "Return the official rules for a category: department, deadline in days, "
        "whether it is sensitive, whether auto resolution is allowed."
    ),
    input_model=GetPolicyInfoInput,
    output_model=GetPolicyInfoOutput,
    permissions=ALL_ROLES,
    side_effects=False,
    confirmation_mode="none",
    timeout_ms=1000,
    retry=RetryPolicy(max_retries=1, base_delay_ms=200),
    rate_limit=RateLimitPolicy(max_calls=60, window_seconds=60),
    cache="reference",
    handler=_get_policy_info,
    authorize=_authorize_policy,
    redact=_redact_policy,
)


def register_read_tools() -> None:
    from app.domain.assistant.tools.registry import registry

    existing = registry()
    for spec in (LOOKUP_COMPLAINT, LIST_MY_COMPLAINTS, GET_POLICY_INFO):
        if not existing.has(spec.name):
            register(spec)


register_read_tools()
