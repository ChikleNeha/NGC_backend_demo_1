"""Tool framework: ToolSpec and the execution wrapper (spec 9.1).

Every tool is a registered ToolSpec in code. Execution order is fixed:
  1. Authorize (role, scope, ownership or department)
  2. Validate input with a strict model (extra fields forbidden)
  3. Confirmation requirement / idempotency key (writes)
  4. Per-tool rate limit
  5. Circuit breaker for the tool
  6. Run with a timeout that never exceeds the remaining turn budget
  7. Retry according to policy
  8. Validate the output model, cut to 16 KB, redact fields the role may not see
  9. Write a tool_calls row and a trace span (arguments and results masked)
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

import structlog
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.auth.crypto import new_ulid
from app.auth.sessions import Principal
from app.domain.assistant.confirmations import (
    args_hash_of,
    consume_confirmation,
    validate_for_execution,
)
from app.domain.masking import mask_text
from app.llm.breaker import CircuitBreaker

MAX_OUTPUT_BYTES = 16 * 1024
TURN_BUDGET_SECONDS = 25.0

_logger = structlog.get_logger(__name__)


class ToolErrorCode(StrEnum):
    VALIDATION_ERROR = "VALIDATION_ERROR"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    POLICY_BLOCKED = "POLICY_BLOCKED"
    CONFIRMATION_REQUIRED = "CONFIRMATION_REQUIRED"
    RATE_LIMITED = "RATE_LIMITED"
    TOOL_TIMEOUT = "TOOL_TIMEOUT"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
    CIRCUIT_OPEN = "CIRCUIT_OPEN"
    INTERNAL = "INTERNAL"


RETRYABLE_CODES: frozenset[ToolErrorCode] = frozenset(
    {
        ToolErrorCode.RATE_LIMITED,
        ToolErrorCode.TOOL_TIMEOUT,
        ToolErrorCode.UPSTREAM_UNAVAILABLE,
        ToolErrorCode.CIRCUIT_OPEN,
    }
)

SAFE_MESSAGES: dict[ToolErrorCode, str] = {
    ToolErrorCode.VALIDATION_ERROR: "The request was not valid.",
    ToolErrorCode.UNAUTHENTICATED: "Please sign in to continue.",
    ToolErrorCode.FORBIDDEN: "You are not allowed to do this.",
    ToolErrorCode.NOT_FOUND: "We could not find that.",
    ToolErrorCode.CONFLICT: "That cannot be done in the current state.",
    ToolErrorCode.POLICY_BLOCKED: "This action is not available here.",
    ToolErrorCode.CONFIRMATION_REQUIRED: "This action needs your confirmation first.",
    ToolErrorCode.RATE_LIMITED: "Too many requests. Please try again shortly.",
    ToolErrorCode.TOOL_TIMEOUT: "The lookup took too long.",
    ToolErrorCode.UPSTREAM_UNAVAILABLE: "The service is unavailable right now.",
    ToolErrorCode.CIRCUIT_OPEN: "This service is temporarily unavailable.",
    ToolErrorCode.INTERNAL: "Something went wrong.",
}


class ToolError(Exception):
    """A normalized tool failure carried by the envelope."""

    def __init__(
        self,
        code: ToolErrorCode,
        message: str | None = None,
        *,
        retryable: bool | None = None,
        retry_after_ms: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code.value)
        self.code = code
        self.message = message or SAFE_MESSAGES[code]
        self.retryable = code in RETRYABLE_CODES if retryable is None else retryable
        self.retry_after_ms = retry_after_ms
        self.details = details


class ToolMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    duration_ms: int
    cache: Literal["hit", "miss"] = "miss"
    truncated: bool = False
    source_ids: list[str] = field(default_factory=list)


class ToolSuccess(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: Literal[True] = True
    data: dict[str, Any]
    meta: ToolMeta
    trace_id: str | None = None


class ToolErrorInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: ToolErrorCode
    message: str
    retryable: bool
    retry_after_ms: int | None = None
    details: dict[str, Any] | None = None


class ToolFailure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: Literal[False] = False
    error: ToolErrorInfo
    trace_id: str | None = None


ToolEnvelope = ToolSuccess | ToolFailure


class ToolCallRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    call_id: str
    conversation_id: str
    turn_id: str
    tool_name: str
    args_masked: dict[str, Any]
    result_masked: dict[str, Any] | None
    status: Literal["ok", "error"]
    duration_ms: int
    error_code: str | None
    created_at: datetime


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 2
    base_delay_ms: int = 200


@dataclass(frozen=True)
class RateLimitPolicy:
    max_calls: int
    window_seconds: int = 60


@dataclass(frozen=True)
class ToolContext:
    principal: Principal
    conversation_id: str
    turn_id: str
    language: str
    turn_deadline: float  # time.monotonic() deadline for the whole turn
    trace_id: str | None = None
    confirmation_id: str | None = None
    settings: Any | None = None


ToolHandler = Callable[[AsyncSession, ToolContext, BaseModel], Awaitable[Any]]
AuthorizeHook = Callable[[AsyncSession, ToolContext, Mapping[str, Any]], Awaitable[None]]
RedactHook = Callable[[dict[str, Any], ToolContext], dict[str, Any]]
SourceIdHook = Callable[[dict[str, Any]], list[str]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    version: str
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    permissions: tuple[str, ...]
    side_effects: bool
    confirmation_mode: Literal["none", "required"]
    timeout_ms: int
    retry: RetryPolicy
    rate_limit: RateLimitPolicy
    cache: Literal["none", "reference", "retrieval"]
    handler: ToolHandler
    authorize: AuthorizeHook | None = None
    redact: RedactHook | None = None
    source_ids: SourceIdHook | None = None


SessionFactory = Callable[[], Any]


def mask_payload(value: Any) -> Any:
    """Recursively mask strings so arguments and results are safe to store and log."""
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, Mapping):
        return {str(key): mask_payload(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [mask_payload(item) for item in value]
    if isinstance(value, int | float | bool) or value is None:
        return value
    return mask_text(str(value))


def _masked_dict(value: Any) -> dict[str, Any]:
    masked = mask_payload(value if isinstance(value, Mapping) else {})
    return masked if isinstance(masked, dict) else {"value": masked}


def _fit_payload(
    payload: dict[str, Any], max_bytes: int = MAX_OUTPUT_BYTES
) -> tuple[dict[str, Any], bool]:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return payload, False
    # Deterministic trim: shorten long strings, then cut long lists, until it fits.
    trimmed = _trim(payload)
    encoded = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return trimmed, True
    preview = encoded[: max(0, max_bytes - 64)]
    return {"truncated": True, "preview": preview}, True


def _trim(value: Any) -> Any:
    if isinstance(value, str):
        return value if len(value) <= 512 else value[:512]
    if isinstance(value, Mapping):
        return {key: _trim(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_trim(item) for item in value[:40]]
    return value


# ---- in-process rate limiting (sliding window) ----
_RATE_BUCKETS: dict[str, list[float]] = {}


def reset_rate_limits() -> None:
    _RATE_BUCKETS.clear()


def _check_rate_limit(spec: ToolSpec, ctx: ToolContext) -> None:
    key = f"{spec.name}:{ctx.principal.subject_id}"
    now = time.monotonic()
    window = spec.rate_limit.window_seconds
    recent = [stamp for stamp in _RATE_BUCKETS.get(key, []) if now - stamp < window]
    if len(recent) >= spec.rate_limit.max_calls:
        wait = max(1, int(window - (now - recent[0])))
        _RATE_BUCKETS[key] = recent
        raise ToolError(ToolErrorCode.RATE_LIMITED, retry_after_ms=wait * 1000, retryable=True)
    recent.append(now)
    _RATE_BUCKETS[key] = recent


_RATE_LOCK = asyncio.Lock()


async def _serialized_rate_limit(spec: ToolSpec, ctx: ToolContext) -> None:
    async with _RATE_LOCK:
        _check_rate_limit(spec, ctx)


async def _run_with_timeout(
    spec: ToolSpec, args: BaseModel, ctx: ToolContext, session: AsyncSession
) -> Any:
    remaining_ms = int((ctx.turn_deadline - time.monotonic()) * 1000)
    if remaining_ms <= 0:
        raise ToolError(ToolErrorCode.TOOL_TIMEOUT, retryable=True)
    timeout_ms = min(spec.timeout_ms, remaining_ms)
    try:
        return await asyncio.wait_for(
            spec.handler(session, ctx, args), timeout=max(0.001, timeout_ms / 1000)
        )
    except TimeoutError:
        raise ToolError(ToolErrorCode.TOOL_TIMEOUT, retryable=True) from None


@asynccontextmanager
async def _session_scope(
    session: AsyncSession | None, session_factory: SessionFactory
) -> AsyncIterator[AsyncSession]:
    if session is not None:
        yield session
    else:
        async with session_factory() as created:
            yield created


async def execute_tool(
    spec: ToolSpec,
    raw_args: Mapping[str, Any],
    ctx: ToolContext,
    *,
    session_factory: SessionFactory,
    breaker: CircuitBreaker | None = None,
    session: AsyncSession | None = None,
) -> tuple[ToolEnvelope, ToolCallRecord]:
    """Run one tool through the fixed §9.1 wrapper and return the envelope + record."""
    started = time.perf_counter()
    call_id = new_ulid()
    args_masked: dict[str, Any] = {}
    breaker_client = breaker or CircuitBreaker()
    owns_session = session is None

    def elapsed_ms() -> int:
        return int((time.perf_counter() - started) * 1000)

    def failure(
        code: ToolErrorCode,
        *,
        retryable: bool | None = None,
        retry_after_ms: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> tuple[ToolEnvelope, ToolCallRecord]:
        error = ToolError(code, retryable=retryable, retry_after_ms=retry_after_ms, details=details)
        envelope = ToolFailure(
            error=ToolErrorInfo(
                code=error.code,
                message=error.message,
                retryable=error.retryable,
                retry_after_ms=error.retry_after_ms,
                details=error.details,
            ),
            trace_id=ctx.trace_id,
        )
        return envelope, ToolCallRecord(
            call_id=call_id,
            conversation_id=ctx.conversation_id,
            turn_id=ctx.turn_id,
            tool_name=spec.name,
            args_masked=args_masked,
            result_masked={"code": error.code.value},
            status="error",
            duration_ms=elapsed_ms(),
            error_code=code.value,
            created_at=datetime.now(UTC),
        )

    try:
        async with _session_scope(session, session_factory) as session:
            # 1. Authorize (before validation; ownership/scope checked here).
            try:
                if spec.authorize is not None:
                    await spec.authorize(session, ctx, raw_args)
            except ToolError as error:
                # Existence must not leak: an unauthorized lookup is NOT_FOUND.
                code = (
                    ToolErrorCode.NOT_FOUND
                    if error.code == ToolErrorCode.FORBIDDEN and not spec.side_effects
                    else error.code
                )
                return failure(code, retryable=False, details=error.details)

            # 2. Validate input with a strict model.
            try:
                validated = spec.input_model.model_validate(dict(raw_args))
            except ValidationError:
                return failure(ToolErrorCode.VALIDATION_ERROR, retryable=False)
            args_masked = _masked_dict(validated.model_dump(mode="json"))

            # 3. Confirmation requirement and idempotency key (writes only).
            if spec.confirmation_mode == "required" and not ctx.confirmation_id:
                return failure(ToolErrorCode.CONFIRMATION_REQUIRED, retryable=False)
            if ctx.confirmation_id and spec.side_effects:
                try:
                    await validate_for_execution(
                        session,
                        confirmation_id=ctx.confirmation_id,
                        user_id=ctx.principal.subject_id,
                        tool_name=spec.name,
                        args_hash=args_hash_of(validated),
                    )
                except AppError:
                    return failure(ToolErrorCode.CONFIRMATION_REQUIRED, retryable=False)

            # 4. Per-tool rate limit.
            try:
                await _serialized_rate_limit(spec, ctx)
            except ToolError as error:
                return failure(
                    error.code, retryable=error.retryable, retry_after_ms=error.retry_after_ms
                )

            # 5. Circuit breaker for the tool.
            if await breaker_client.is_open("tool", spec.name):
                return failure(ToolErrorCode.CIRCUIT_OPEN, retryable=True)

            # 6 + 7. Timeout bounded by the turn budget, with policy retries.
            # Writes never retry without an idempotency key (confirmation id).
            max_retries = spec.retry.max_retries
            if spec.side_effects and not ctx.confirmation_id:
                max_retries = 0
            last_error: ToolError | None = None
            result: BaseModel | None = None
            for attempt in range(max_retries + 1):
                try:
                    produced = await _run_with_timeout(spec, validated, ctx, session)
                    if isinstance(produced, BaseModel):
                        result = produced
                    else:
                        result = spec.output_model.model_validate(produced)
                    await breaker_client.record_success("tool", spec.name)
                    last_error = None
                    break
                except ToolError as error:
                    last_error = error
                    if not error.retryable or attempt >= max_retries:
                        break
                    delay_ms = spec.retry.base_delay_ms * (2**attempt)
                    delay_ms = (
                        delay_ms // 2 + secrets.randbelow(delay_ms // 2 + 1) if delay_ms else 0
                    )
                    if error.retry_after_ms:
                        delay_ms = max(delay_ms, error.retry_after_ms)
                    remaining = ctx.turn_deadline - time.monotonic()
                    if delay_ms / 1000 >= remaining:
                        break
                    await asyncio.sleep(delay_ms / 1000)
                except ValidationError:
                    # Output model mismatch is never retried.
                    return failure(ToolErrorCode.INTERNAL, retryable=False)
                except Exception:
                    _logger.exception("assistant.tool_handler_failed", tool=spec.name)
                    await breaker_client.record_failure("tool", spec.name)
                    return failure(ToolErrorCode.INTERNAL, retryable=False)
            if last_error is not None or result is None:
                if last_error is not None and last_error.retryable:
                    await breaker_client.record_failure("tool", spec.name)
                code = last_error.code if last_error is not None else ToolErrorCode.INTERNAL
                return failure(
                    code,
                    retryable=False,
                    retry_after_ms=last_error.retry_after_ms if last_error else None,
                )

            if ctx.confirmation_id and spec.side_effects:
                try:
                    await consume_confirmation(session, ctx.confirmation_id)
                except AppError:
                    return failure(ToolErrorCode.CONFIRMATION_REQUIRED, retryable=False)

            # 8. Validate output, cut to 16 KB, redact forbidden fields.
            payload = result.model_dump(mode="json")
            if spec.redact is not None:
                payload = spec.redact(payload, ctx)
            payload, truncated = _fit_payload(payload)
            source_ids = spec.source_ids(payload) if spec.source_ids is not None else []
            envelope = ToolSuccess(
                data=payload,
                meta=ToolMeta(
                    duration_ms=elapsed_ms(),
                    cache="miss",
                    truncated=truncated,
                    source_ids=source_ids,
                ),
                trace_id=ctx.trace_id,
            )
            if owns_session and spec.side_effects:
                await session.commit()
    except Exception:
        _logger.exception("assistant.tool_wrapper_failed", tool=spec.name)
        return failure(ToolErrorCode.INTERNAL, retryable=False)

    # 9. Trace span (masked) and the tool_calls record returned to the caller.
    _logger.info(
        "assistant.tool_call",
        tool=spec.name,
        call_id=call_id,
        ok=envelope.ok,
        duration_ms=envelope.meta.duration_ms if envelope.ok else None,
        error_code=None if envelope.ok else envelope.error.code.value,
        conversation_id=ctx.conversation_id,
    )
    result_masked = (
        _masked_dict(envelope.data) if envelope.ok else {"code": envelope.error.code.value}
    )
    record = ToolCallRecord(
        call_id=call_id,
        conversation_id=ctx.conversation_id,
        turn_id=ctx.turn_id,
        tool_name=spec.name,
        args_masked=args_masked,
        result_masked=result_masked,
        status="ok" if envelope.ok else "error",
        duration_ms=elapsed_ms(),
        error_code=None if envelope.ok else envelope.error.code.value,
        created_at=datetime.now(UTC),
    )
    return envelope, record


class ToolRegistry:
    def __init__(self) -> None:
        self._specs: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._specs:
            raise ValueError(f"tool {spec.name} is already registered")
        self._specs[spec.name] = spec

    def get(self, name: str) -> ToolSpec:
        if name not in self._specs:
            raise KeyError(name)
        return self._specs[name]

    def has(self, name: str) -> bool:
        return name in self._specs

    def for_role(self, role: str) -> list[ToolSpec]:
        return [spec for spec in self._specs.values() if role in spec.permissions]

    def names(self) -> list[str]:
        return list(self._specs)


_REGISTRY = ToolRegistry()


def registry() -> ToolRegistry:
    return _REGISTRY


def register(spec: ToolSpec) -> None:
    _REGISTRY.register(spec)


def get_tool(name: str) -> ToolSpec:
    return _REGISTRY.get(name)


def with_context_reset() -> None:
    """Test helper: clear the in-process rate limiter."""
    reset_rate_limits()


__all__ = [
    "MAX_OUTPUT_BYTES",
    "RETRYABLE_CODES",
    "RateLimitPolicy",
    "RetryPolicy",
    "ToolCallRecord",
    "ToolContext",
    "ToolEnvelope",
    "ToolError",
    "ToolErrorCode",
    "ToolFailure",
    "ToolMeta",
    "ToolRegistry",
    "ToolSpec",
    "ToolSuccess",
    "execute_tool",
    "get_tool",
    "mask_payload",
    "register",
    "registry",
    "reset_rate_limits",
]
