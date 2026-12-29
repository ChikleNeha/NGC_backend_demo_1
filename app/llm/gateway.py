"""Single gateway for completions and embeddings (spec 7.1).

Every model call goes through complete(route=...) or embed(route="embed").
Provider and model come from route config and environment, never from call sites.
"""

import json
import re
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import new_ulid
from app.config import Environment, Settings, get_settings
from app.db.models.llm import LLMUsage
from app.db.session import create_db_engine, create_session_factory
from app.llm.providers import build_provider
from app.llm.routes import load_routes, resolve_model
from app.llm.types import (
    ChatMessage,
    EmbeddingRequest,
    EmbeddingResult,
    InvalidRequest,
    LLMError,
    LLMResponse,
    OutputValidationError,
    Provider,
    ProviderRequest,
    Unavailable,
)
from app.observability.trace import get_trace_id

_JSON_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)


def _select_provider(settings: Settings, override: Sequence[str] | None) -> str:
    if override is not None:
        order = list(override)
    elif settings.llm_provider_order:
        order = list(settings.llm_provider_order)
    elif settings.env is Environment.LOCAL:
        order = ["fake"]
    else:
        order = []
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
) -> LLMUsage:
    return LLMUsage(
        id=new_ulid(),
        trace_id=trace_id,
        route=route,
        model=model,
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
    db: AsyncSession | None = None,
    provider_order: Sequence[str] | None = None,
    settings: Settings | None = None,
) -> LLMResponse:
    """Run one completion through the configured route.

    Pass the caller's AsyncSession as `db` so usage accounting commits with the
    caller's transaction. Without `db`, the row is written in its own session.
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

    resolved_timeout = timeout_ms or config.timeout_ms
    resolved_max = max_output_tokens if max_output_tokens is not None else config.max_output_tokens
    resolved_temperature = temperature if temperature is not None else config.temperature
    provider_name = _select_provider(active, provider_order)
    model = resolve_model(route, provider_name, active)
    provider = build_provider(provider_name, active, model=model)
    _check_input_tokens(provider, system, messages, config.max_input_tokens)

    request = ProviderRequest(
        model=model,
        system=system,
        messages=tuple(messages),
        response_schema=response_schema.model_json_schema() if response_schema else None,
        tools=tuple(dict(tool) for tool in tools) if tools else None,
        temperature=resolved_temperature,
        max_output_tokens=resolved_max,
        timeout_ms=resolved_timeout,
        cache_prefix_id=cache_prefix_id,
        metadata=dict(metadata or {}),
        reasoning=config.tier != "fast",
    )
    effective_trace = trace_id or get_trace_id()
    started = time.perf_counter()
    try:
        response = await provider.generate(request)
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
                prompt_version=prompt_version,
                trace_id=effective_trace,
                complaint_id=complaint_id,
            ),
            db=db,
            settings=active,
        )
        raise

    elapsed = int((time.perf_counter() - started) * 1000)
    parsed: BaseModel | None = None
    outcome = "ok"
    try:
        if response_schema is not None:
            parsed = _parse_structured(response.text, response_schema)
    except OutputValidationError:
        outcome = OutputValidationError.code
        await _record_usage(
            _build_usage(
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
            ),
            db=db,
            settings=active,
        )
        raise

    await _record_usage(
        _build_usage(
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
        ),
        db=db,
        settings=active,
    )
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
    )


async def embed(
    *,
    texts: Sequence[str],
    route: str = "embed",
    task_type: str | None = None,
    dimensions: int | None = None,
    timeout_ms: int | None = None,
    metadata: Mapping[str, str] | None = None,
    trace_id: str | None = None,
    complaint_id: str | None = None,
    db: AsyncSession | None = None,
    provider_order: Sequence[str] | None = None,
    settings: Settings | None = None,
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
    resolved_dimensions = dimensions if dimensions is not None else active.embed_dim
    provider_name = _select_provider(active, provider_order)
    model = resolve_model(route, provider_name, active)
    provider = build_provider(provider_name, active, model=model)
    request = EmbeddingRequest(
        model=model,
        texts=tuple(texts),
        task_type=task_type,
        dimensions=resolved_dimensions,
        timeout_ms=timeout_ms or config.timeout_ms,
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
        ),
        db=db,
        settings=active,
    )
    return EmbeddingResult(
        vectors=response.vectors,
        model=model,
        tokens_in=response.tokens_in,
        latency_ms=elapsed,
    )
