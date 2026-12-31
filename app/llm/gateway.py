"""Single gateway for completions and embeddings (spec 7.1).

Every model call goes through complete(route=...) or embed(route="embed").
Provider and model come from route config and environment, never from call sites.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

import structlog
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import new_ulid
from app.config import Environment, Settings, get_settings
from app.db.models.llm import LLMUsage
from app.db.session import create_db_engine, create_session_factory
from app.domain.masking import mask_text
from app.llm.breaker import CircuitBreaker, default_breaker
from app.llm.budgets import BudgetManager, default_budgets
from app.llm.degraded import DegradedStore, default_degraded
from app.llm.langfuse import (
    Exporter,
    GenerationRecord,
    build_exporter,
    safe_export_text,
)
from app.llm.providers import build_provider
from app.llm.routes import (
    effective_route_timeout,
    load_routes,
    parse_attempt_shares,
    resolve_model,
)
from app.llm.types import (
    ChatMessage,
    Degraded,
    EmbeddingRequest,
    EmbeddingResult,
    InvalidRequest,
    LLMError,
    LLMResponse,
    OutputValidationError,
    Provider,
    ProviderRequest,
    Timeout,
    Unavailable,
    is_fallback_eligible,
)
from app.observability.trace import get_trace_id

_JSON_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)
_logger = structlog.get_logger(__name__)

DataClassification = Literal["synthetic", "real", "sensitive"]


def _provider_names(settings: Settings, override: Sequence[str] | None) -> list[str]:
    if override is not None:
        return list(override)
    if settings.llm_provider_order:
        return list(settings.llm_provider_order)
    if settings.env is Environment.LOCAL:
        return ["fake"]
    return []


def _select_provider(settings: Settings, override: Sequence[str] | None) -> str:
    order = _provider_names(settings, override)
    if not order:
        raise Unavailable("no LLM provider is configured")
    return order[0]


def _build_usage(
    *,
    route: str,
    model: str,
    tokens_in: int,
    tokens_out: int,
    tokens_cached: int,
    latency_ms: int,
    outcome: str,
    prompt_version: str | None,
    trace_id: str | None,
    complaint_id: str | None,
    actor_id: str | None = None,
    actor_role: str | None = None,
    provider: str | None = None,
) -> LLMUsage:
    return LLMUsage(
        id=new_ulid(),
        trace_id=trace_id,
        route=route,
        model=model,
        provider=provider,
        actor_id=actor_id,
        actor_role=actor_role,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        tokens_cached=tokens_cached,
        latency_ms=latency_ms,
        cost_estimate=0.0,
        cache_status="miss",
        outcome=outcome,
        prompt_version=prompt_version,
        complaint_id=complaint_id,
        created_at=datetime.now(UTC),
    )


async def _record_usage(row: LLMUsage, *, db: AsyncSession | None, settings: Settings) -> None:
    if db is not None:
        db.add(row)
        await db.flush()
        return
    engine = create_db_engine(settings.database_url)
    try:
        async with create_session_factory(engine)() as session:
            session.add(row)
            await session.commit()
    finally:
        await engine.dispose()


def _parse_structured(text: str, schema: type[BaseModel]) -> BaseModel:
    match = _JSON_FENCE.match(text)
    candidate = match.group(1) if match else text
    try:
        data: Any = json.loads(candidate)
    except ValueError:
        raise OutputValidationError("model output was not valid JSON") from None
    try:
        return schema.model_validate(data)
    except ValidationError:
        raise OutputValidationError("model output failed schema validation") from None


def _check_input_tokens(
    provider: Provider,
    system: str | None,
    messages: Sequence[ChatMessage],
    limit: int | None,
) -> None:
    if limit is None:
        return
    total = provider.count_tokens(system or "") + sum(
        provider.count_tokens(message.content) + 4 for message in messages
    )
    if total > limit:
        raise InvalidRequest("input exceeds the route token limit")


def _validate_actor(actor_id: str | None, actor_role: str | None) -> tuple[str, str]:
    if not actor_id or not actor_id.strip():
        raise InvalidRequest("actor_id is required for budget accounting")
    if actor_role not in ("citizen", "staff"):
        raise InvalidRequest("actor_role must be citizen or staff")
    return actor_id, actor_role


def _masked_input(system: str | None, messages: Sequence[ChatMessage]) -> str:
    parts: list[str] = []
    if system:
        parts.append(f"system: {system}")
    parts.extend(f"{message.role}: {message.content}" for message in messages)
    return "\n".join(parts)


async def _export_generation(
    exporter: Exporter,
    settings: Settings,
    record: GenerationRecord,
) -> None:
    timeout_s = max(0.05, int(getattr(settings, "langfuse_timeout_ms", 10_000)) / 1000)
    try:
        await asyncio.wait_for(exporter.record_generation(record), timeout=timeout_s)
    except Exception:
        _logger.debug("llm.langfuse_export_failed", route=record.route)


def _attempt_timeout_ms(
    remaining_ms: int,
    *,
    index: int,
    count: int,
    shares: Sequence[float],
    floor_ms: int,
) -> int:
    if count <= 1 or index >= count - 1:
        return remaining_ms
    share = shares[index] if index < len(shares) else shares[-1]
    share = min(max(share, 0.0), 1.0)
    resolved = int(remaining_ms * share)
    if resolved < 1:
        resolved = 1
    return min(remaining_ms, resolved)


async def complete(
    *,
    route: str,
    messages: Sequence[ChatMessage],
    system: str | None = None,
    response_schema: type[BaseModel] | None = None,
    tools: Sequence[Mapping[str, Any]] | None = None,
    temperature: float | None = None,
    max_output_tokens: int | None = None,
    timeout_ms: int | None = None,
    cache_prefix_id: str | None = None,
    metadata: Mapping[str, str] | None = None,
    prompt_version: str | None = None,
    trace_id: str | None = None,
    complaint_id: str | None = None,
    actor_id: str | None = None,
    actor_role: str | None = None,
    data_classification: DataClassification = "real",
    db: AsyncSession | None = None,
    provider_order: Sequence[str] | None = None,
    settings: Settings | None = None,
    breaker: CircuitBreaker | None = None,
    budgets: BudgetManager | None = None,
    degraded_store: DegradedStore | None = None,
    exporter: Exporter | None = None,
) -> LLMResponse:
    """Run one completion through the configured route with fallback.

    Pass the caller's AsyncSession as `db` so usage accounting commits with the
    caller's transaction. Without `db`, each row is written in its own session.
    """
    active = settings or get_settings()
    config = load_routes().get(route)
    if config.tier == "embedding":
        raise InvalidRequest("embedding routes use embed()")
    if not messages:
        raise InvalidRequest("messages must not be empty")
    for message in messages:
        if not message.content.strip():
            raise InvalidRequest("message content must not be empty")
    if max_output_tokens is not None:
        if max_output_tokens <= 0:
            raise InvalidRequest("max_output_tokens must be positive")
        if config.max_output_tokens is not None and max_output_tokens > config.max_output_tokens:
            raise InvalidRequest("max_output_tokens exceeds the route limit")
    if temperature is not None and not 0 <= temperature <= 2:
        raise InvalidRequest("temperature must be between 0 and 2")
    if timeout_ms is not None and timeout_ms <= 0:
        raise InvalidRequest("timeout_ms must be positive")
    if data_classification not in ("synthetic", "real", "sensitive"):
        raise InvalidRequest("data_classification must be synthetic, real or sensitive")
    resolved_actor_id, resolved_role = _validate_actor(actor_id, actor_role)
    # Defence in depth: no personal name/address/phone/email reaches any provider.
    messages = tuple(
        ChatMessage(role=message.role, content=mask_text(message.content)) for message in messages
    )

    resolved_timeout = timeout_ms or effective_route_timeout(route, active)
    resolved_max = max_output_tokens if max_output_tokens is not None else config.max_output_tokens
    resolved_temperature = temperature if temperature is not None else config.temperature
    effective_trace = trace_id or get_trace_id()
    degraded = degraded_store or default_degraded(active)
    budget_manager = budgets or default_budgets(active)

    try:
        decision = await budget_manager.check(
            actor_id=resolved_actor_id,
            actor_role=resolved_role,
            route_tier=config.tier,
            route=route,
        )
    except Degraded as error:
        reason = "budget_essential" if "essential" in str(error) else "economy_route_blocked"
        await degraded.record(reason, route)
        _logger.warning("llm.degraded", route=route, reason=reason, error=error.code)
        raise
    if decision.mode == "economy":
        resolved_max = budget_manager.economy_max_output(resolved_max)

    order = _provider_names(active, provider_order)
    if not order:
        raise Unavailable("no LLM provider is configured")

    breaker_client = breaker or default_breaker(active)
    exporter_client = exporter or build_exporter(active)
    shares = parse_attempt_shares(getattr(active, "llm_attempt_shares", "0.5,0.5"))
    floor_ms = max(0, int(getattr(active, "llm_timeout_floor_ms", 250)))
    deadline = time.monotonic() + resolved_timeout / 1000

    candidates: list[tuple[str, str, Provider]] = []
    last_setup_error: LLMError | None = None
    for name in order:
        try:
            model = resolve_model(route, name, active)
            provider = build_provider(name, active, model=model)
        except (Unavailable, InvalidRequest) as error:
            if last_setup_error is None or isinstance(error, Unavailable):
                last_setup_error = error
            continue
        if not provider.allows_data(data_classification):
            last_setup_error = Unavailable(
                f"{name} cannot receive {data_classification} complaint data"
            )
            continue
        _check_input_tokens(provider, system, messages, config.max_input_tokens)
        candidates.append((name, model, provider))

    if not candidates:
        if last_setup_error is not None:
            raise last_setup_error
        raise Unavailable("no LLM provider is configured")

    active_candidates: list[tuple[str, str, Provider]] = []
    open_skipped = 0
    for candidate in candidates:
        name, model, _provider = candidate
        if await breaker_client.is_open(name, model):
            open_skipped += 1
            continue
        active_candidates.append(candidate)

    if not active_candidates:
        await degraded.record("required_circuits_open", route)
        _logger.warning("llm.degraded", route=route, reason="required_circuits_open")
        raise Degraded("all configured providers are circuit-open")

    masked_input = safe_export_text(
        _masked_input(system, messages), sensitive=data_classification == "sensitive"
    )
    last_error: LLMError | None = None
    attempted = False

    for index, (name, model, provider) in enumerate(active_candidates):
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms < floor_ms:
            break
        attempt_timeout = _attempt_timeout_ms(
            remaining_ms,
            index=index,
            count=len(active_candidates),
            shares=shares,
            floor_ms=floor_ms,
        )
        if attempt_timeout <= 0:
            break
        attempted = True
        request = ProviderRequest(
            model=model,
            system=system,
            messages=tuple(messages),
            response_schema=response_schema.model_json_schema() if response_schema else None,
            tools=tuple(dict(tool) for tool in tools) if tools else None,
            temperature=resolved_temperature,
            max_output_tokens=resolved_max,
            timeout_ms=attempt_timeout,
            cache_prefix_id=cache_prefix_id,
            metadata=dict(metadata or {}),
            reasoning=config.tier != "fast",
        )
        started = time.perf_counter()
        try:
            response = await provider.generate(request)
        except LLMError as error:
            elapsed = int((time.perf_counter() - started) * 1000)
            row = _build_usage(
                route=route,
                model=model,
                tokens_in=0,
                tokens_out=0,
                tokens_cached=0,
                latency_ms=elapsed,
                outcome=error.code,
                prompt_version=prompt_version,
                trace_id=effective_trace,
                complaint_id=complaint_id,
                actor_id=resolved_actor_id,
                actor_role=resolved_role,
                provider=name,
            )
            await _record_usage(row, db=db, settings=active)
            await _export_generation(
                exporter_client,
                active,
                GenerationRecord(
                    trace_id=effective_trace or row.id,
                    generation_id=row.id,
                    route=route,
                    model=model,
                    provider=name,
                    prompt_version=prompt_version,
                    tokens_in=0,
                    tokens_out=0,
                    tokens_cached=0,
                    cost_estimate=0.0,
                    latency_ms=elapsed,
                    cache_status="miss",
                    outcome=error.code,
                    input_text=masked_input,
                    output_text=None,
                    metadata={"outcome": error.code},
                ),
            )
            if is_fallback_eligible(error):
                await breaker_client.record_failure(name, model)
                last_error = error
                continue
            raise

        elapsed = int((time.perf_counter() - started) * 1000)
        parsed: BaseModel | None = None
        outcome = "ok"
        validation_error: OutputValidationError | None = None
        if response_schema is not None:
            try:
                parsed = _parse_structured(response.text, response_schema)
            except OutputValidationError as error:
                outcome = error.code
                validation_error = error
        row = _build_usage(
            route=route,
            model=model,
            tokens_in=response.tokens_in,
            tokens_out=response.tokens_out,
            tokens_cached=response.tokens_cached,
            latency_ms=elapsed,
            outcome=outcome,
            prompt_version=prompt_version,
            trace_id=effective_trace,
            complaint_id=complaint_id,
            actor_id=resolved_actor_id,
            actor_role=resolved_role,
            provider=name,
        )
        await _record_usage(row, db=db, settings=active)
        await budget_manager.record_tokens(
            actor_id=resolved_actor_id,
            actor_role=resolved_role,
            tokens_in=response.tokens_in,
            tokens_out=response.tokens_out,
        )
        await breaker_client.record_success(name, model)
        masked_output = safe_export_text(
            response.text, sensitive=data_classification == "sensitive"
        )
        await _export_generation(
            exporter_client,
            active,
            GenerationRecord(
                trace_id=effective_trace or row.id,
                generation_id=row.id,
                route=route,
                model=model,
                provider=name,
                prompt_version=prompt_version,
                tokens_in=response.tokens_in,
                tokens_out=response.tokens_out,
                tokens_cached=response.tokens_cached,
                cost_estimate=0.0,
                latency_ms=elapsed,
                cache_status="miss",
                outcome=outcome,
                input_text=masked_input,
                output_text=masked_output,
                metadata={"outcome": outcome},
            ),
        )
        if validation_error is not None:
            raise validation_error
        return LLMResponse(
            text=response.text,
            parsed=parsed,
            model=model,
            route=route,
            prompt_version=prompt_version,
            tokens_in=response.tokens_in,
            tokens_out=response.tokens_out,
            tokens_cached=response.tokens_cached,
            latency_ms=elapsed,
            provider=name,
            degraded=False,
            degraded_reason=None,
        )

    if not attempted:
        if open_skipped == 0 and last_error is None:
            last_error = Timeout("route timeout exhausted before any provider attempt")
        await degraded.record("all_fallbacks_failed", route)
        _logger.warning(
            "llm.degraded",
            route=route,
            reason="all_fallbacks_failed",
            error=last_error.code if isinstance(last_error, LLMError) else None,
        )
        if last_error is not None:
            raise last_error
        raise Degraded("route timeout exhausted before any provider attempt")

    reason = "all_fallbacks_failed"
    await degraded.record(reason, route)
    _logger.warning(
        "llm.degraded",
        route=route,
        reason=reason,
        error=last_error.code if isinstance(last_error, LLMError) else None,
    )
    if last_error is not None:
        raise last_error
    raise Degraded("all providers failed")


async def embed(
    *,
    texts: Sequence[str],
    route: str = "embed",
    actor_id: str | None = None,
    actor_role: str | None = None,
    task_type: str | None = None,
    dimensions: int | None = None,
    timeout_ms: int | None = None,
    metadata: Mapping[str, str] | None = None,
    trace_id: str | None = None,
    complaint_id: str | None = None,
    db: AsyncSession | None = None,
    provider_order: Sequence[str] | None = None,
    settings: Settings | None = None,
    budgets: BudgetManager | None = None,
    degraded_store: DegradedStore | None = None,
) -> EmbeddingResult:
    """Run one embedding call. Model comes from MODEL_EMBED only; no fallback model."""
    active = settings or get_settings()
    config = load_routes().get(route)
    if config.tier != "embedding":
        raise InvalidRequest("embed() only accepts the embedding route")
    if not texts or any(not text.strip() for text in texts):
        raise InvalidRequest("texts must be non-empty")
    if dimensions is not None and dimensions <= 0:
        raise InvalidRequest("dimensions must be positive")
    if timeout_ms is not None and timeout_ms <= 0:
        raise InvalidRequest("timeout_ms must be positive")
    resolved_actor_id, resolved_role = _validate_actor(actor_id, actor_role)
    resolved_dimensions = dimensions if dimensions is not None else active.embed_dim
    budget_manager = budgets or default_budgets(active)
    degraded = degraded_store or default_degraded(active)
    try:
        await budget_manager.check(
            actor_id=resolved_actor_id,
            actor_role=resolved_role,
            route_tier=config.tier,
            route=route,
        )
    except Degraded as error:
        await degraded.record("budget_essential", route)
        _logger.warning("llm.degraded", route=route, reason="budget_essential")
        raise error
    if provider_order is not None:
        provider_name = _select_provider(active, provider_order)
    elif active.embed_provider_order:
        provider_name = active.embed_provider_order[0]
    else:
        provider_name = _select_provider(active, None)
    model = resolve_model(route, provider_name, active)
    provider = build_provider(provider_name, active, model=model)
    request = EmbeddingRequest(
        model=model,
        texts=tuple(texts),
        task_type=task_type,
        dimensions=resolved_dimensions,
        timeout_ms=timeout_ms or effective_route_timeout(route, active),
        metadata=dict(metadata or {}),
    )
    effective_trace = trace_id or get_trace_id()
    started = time.perf_counter()
    try:
        response = await provider.embed(request)
    except LLMError as error:
        elapsed = int((time.perf_counter() - started) * 1000)
        await _record_usage(
            _build_usage(
                route=route,
                model=model,
                tokens_in=0,
                tokens_out=0,
                tokens_cached=0,
                latency_ms=elapsed,
                outcome=error.code,
                prompt_version=None,
                trace_id=effective_trace,
                complaint_id=complaint_id,
                actor_id=resolved_actor_id,
                actor_role=resolved_role,
                provider=provider_name,
            ),
            db=db,
            settings=active,
        )
        raise
    elapsed = int((time.perf_counter() - started) * 1000)
    if len(response.vectors) != len(texts) or any(not v for v in response.vectors):
        await _record_usage(
            _build_usage(
                route=route,
                model=model,
                tokens_in=response.tokens_in,
                tokens_out=0,
                tokens_cached=0,
                latency_ms=elapsed,
                outcome=OutputValidationError.code,
                prompt_version=None,
                trace_id=effective_trace,
                complaint_id=complaint_id,
                actor_id=resolved_actor_id,
                actor_role=resolved_role,
                provider=provider_name,
            ),
            db=db,
            settings=active,
        )
        raise OutputValidationError("embedding response shape is invalid")
    if resolved_dimensions is not None and any(
        len(vector) != resolved_dimensions for vector in response.vectors
    ):
        await _record_usage(
            _build_usage(
                route=route,
                model=model,
                tokens_in=response.tokens_in,
                tokens_out=0,
                tokens_cached=0,
                latency_ms=elapsed,
                outcome=OutputValidationError.code,
                prompt_version=None,
                trace_id=effective_trace,
                complaint_id=complaint_id,
                actor_id=resolved_actor_id,
                actor_role=resolved_role,
                provider=provider_name,
            ),
            db=db,
            settings=active,
        )
        raise OutputValidationError("embedding dimension does not match configuration")
    await _record_usage(
        _build_usage(
            route=route,
            model=model,
            tokens_in=response.tokens_in,
            tokens_out=0,
            tokens_cached=0,
            latency_ms=elapsed,
            outcome="ok",
            prompt_version=None,
            trace_id=effective_trace,
            complaint_id=complaint_id,
            actor_id=resolved_actor_id,
            actor_role=resolved_role,
            provider=provider_name,
        ),
        db=db,
        settings=active,
    )
    await budget_manager.record_tokens(
        actor_id=resolved_actor_id,
        actor_role=resolved_role,
        tokens_in=response.tokens_in,
        tokens_out=0,
    )
    return EmbeddingResult(
        vectors=response.vectors,
        model=model,
        tokens_in=response.tokens_in,
        latency_ms=elapsed,
        provider=provider_name,
    )
