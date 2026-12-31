import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, ClassVar, cast

import httpx
import pytest
from pydantic import BaseModel, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

import app.llm as llm
import app.llm.gateway as gateway
from app.config import Environment, Settings
from app.db.models.llm import LLMUsage
from app.llm.breaker import BreakerConfig, CircuitBreaker
from app.llm.providers.openrouter import OpenRouterProvider
from app.llm.types import (
    Capabilities,
    ChatMessage,
    ContentBlocked,
    Degraded,
    EmbeddingRequest,
    EmbeddingResponse,
    InvalidRequest,
    OutputValidationError,
    ProviderRequest,
    ProviderResponse,
    QuotaExhausted,
    RateLimited,
    StreamChunk,
    Timeout,
    Unavailable,
)


class FakeSession:
    def __init__(self) -> None:
        self.rows: list[LLMUsage] = []

    def add(self, row: LLMUsage) -> None:
        self.rows.append(row)

    async def flush(self) -> None:
        return None


class Answer(BaseModel):
    verdict: str


Handler = Callable[[ProviderRequest], Awaitable[ProviderResponse]]


class ScriptedProvider:
    capabilities: ClassVar[Capabilities] = Capabilities(
        structured_output=True,
        tool_calling=True,
        streaming=False,
        context_caching=False,
        max_context_tokens=1000,
    )

    def __init__(self, name: str, handler: Handler, *, allows: bool = True) -> None:
        self.name = name
        self.handler = handler
        self.seen: list[ProviderRequest] = []
        self._allows = allows

    async def generate(self, request: ProviderRequest) -> ProviderResponse:
        self.seen.append(request)
        return await self.handler(request)

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        raise Unavailable("not used")

    def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        raise NotImplementedError

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def allows_data(self, classification: str) -> bool:
        return self._allows


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "env": Environment.LOCAL,
        "llm_provider_order": ["nim", "openrouter"],
        "nim_api_key": SecretStr("test-key"),
        "openrouter_api_key": SecretStr("test-key"),
        "model_fast": "nim-fast",
        "openrouter_model_fast": "or-fast",
        "llm_attempt_shares": "0.5,0.5",
        "llm_timeout_floor_ms": 50,
    }
    values.update(overrides)
    return Settings.model_construct(**cast(Any, values))


def message(text: str = "hello") -> list[ChatMessage]:
    return [ChatMessage(role="user", content=text)]


def patch_providers(monkeypatch: pytest.MonkeyPatch, providers: dict[str, Any]) -> None:
    def build(name: str, settings: Settings, *, model: str, transport: object = None) -> Any:
        return providers[name]

    monkeypatch.setattr(gateway, "build_provider", build)


@pytest.fixture(autouse=True)
def _reset_state() -> Any:
    llm.reset_breaker_memory()
    llm.reset_budget_memory()
    llm.reset_degraded_memory()
    yield
    llm.reset_breaker_memory()
    llm.reset_budget_memory()
    llm.reset_degraded_memory()


async def test_two_candidates_split_route_deadline_fifty_fifty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow_timeout(request: ProviderRequest) -> ProviderResponse:
        # Raise immediately without sleeping so the remaining budget assertion
        # cannot flake when a loaded runner oversleeps past the fallback floor.
        raise Timeout("primary timed out")

    async def fast_ok(request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(text="fallback ok", tokens_in=3, tokens_out=2)

    primary = ScriptedProvider("nim", slow_timeout)
    fallback = ScriptedProvider("openrouter", fast_ok)
    patch_providers(monkeypatch, {"nim": primary, "openrouter": fallback})
    fake = FakeSession()
    started = time.perf_counter()
    response = await llm.complete(
        route="intent",
        messages=message(),
        timeout_ms=200,
        actor_id="actor-1",
        actor_role="citizen",
        db=cast(AsyncSession, fake),
        settings=make_settings(),
    )
    elapsed = time.perf_counter() - started
    assert response.text == "fallback ok"
    assert response.provider == "openrouter"
    assert response.model == "or-fast"
    assert response.degraded is False
    # Setup consumes a little of the 200 ms route budget, so allow a small margin.
    assert 80 <= primary.seen[0].timeout_ms <= 100
    # The last candidate gets all remaining route budget (the primary failed fast),
    # which can never exceed the caller's 200 ms budget.
    assert primary.seen[0].timeout_ms <= fallback.seen[0].timeout_ms <= 200
    assert elapsed <= 0.35
    assert [row.outcome for row in fake.rows] == ["timeout", "ok"]
    assert [row.provider for row in fake.rows] == ["nim", "openrouter"]
    assert all(row.actor_id == "actor-1" for row in fake.rows)
    assert all(row.actor_role == "citizen" for row in fake.rows)
    assert all(row.cost_estimate == 0.0 for row in fake.rows)


async def test_primary_success_avoids_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ok(request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(text="primary", tokens_in=2, tokens_out=1)

    primary = ScriptedProvider("nim", ok)
    fallback = ScriptedProvider("openrouter", ok)
    patch_providers(monkeypatch, {"nim": primary, "openrouter": fallback})
    fake = FakeSession()
    response = await llm.complete(
        route="intent",
        messages=message(),
        timeout_ms=200,
        actor_id="actor-1",
        actor_role="citizen",
        db=cast(AsyncSession, fake),
        settings=make_settings(),
    )
    assert response.text == "primary"
    assert response.provider == "nim"
    assert primary.seen
    assert fallback.seen == []
    assert len(fake.rows) == 1
    assert fake.rows[0].outcome == "ok"


@pytest.mark.parametrize(
    "error",
    [Timeout("t"), RateLimited("r"), Unavailable("u"), QuotaExhausted("q")],
)
async def test_eligible_errors_fall_back(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    async def fail(request: ProviderRequest) -> ProviderResponse:
        raise error

    async def ok(request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(text="fallback", tokens_in=1, tokens_out=1)

    primary = ScriptedProvider("nim", fail)
    fallback = ScriptedProvider("openrouter", ok)
    patch_providers(monkeypatch, {"nim": primary, "openrouter": fallback})
    fake = FakeSession()
    response = await llm.complete(
        route="intent",
        messages=message(),
        timeout_ms=200,
        actor_id="actor-1",
        actor_role="citizen",
        db=cast(AsyncSession, fake),
        settings=make_settings(),
    )
    assert response.text == "fallback"
    assert len(fallback.seen) == 1
    assert len(fake.rows) == 2


@pytest.mark.parametrize("error", [InvalidRequest("bad"), ContentBlocked("blocked")])
async def test_non_eligible_errors_do_not_fall_back(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    async def fail(request: ProviderRequest) -> ProviderResponse:
        raise error

    async def ok(request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(text="fallback", tokens_in=1, tokens_out=1)

    primary = ScriptedProvider("nim", fail)
    fallback = ScriptedProvider("openrouter", ok)
    patch_providers(monkeypatch, {"nim": primary, "openrouter": fallback})
    fake = FakeSession()
    with pytest.raises(type(error)):
        await llm.complete(
            route="intent",
            messages=message(),
            timeout_ms=200,
            actor_id="actor-1",
            actor_role="citizen",
            db=cast(AsyncSession, fake),
            settings=make_settings(),
        )
    assert fallback.seen == []
    assert len(fake.rows) == 1


async def test_output_validation_failure_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def bad_json(request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(text="not json", tokens_in=5, tokens_out=3)

    async def ok(request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(text=json.dumps({"verdict": "ok"}), tokens_in=1, tokens_out=1)

    primary = ScriptedProvider("nim", bad_json)
    fallback = ScriptedProvider("openrouter", ok)
    patch_providers(monkeypatch, {"nim": primary, "openrouter": fallback})
    fake = FakeSession()
    with pytest.raises(OutputValidationError):
        await llm.complete(
            route="intent",
            messages=message(),
            response_schema=Answer,
            timeout_ms=200,
            actor_id="actor-1",
            actor_role="citizen",
            db=cast(AsyncSession, fake),
            settings=make_settings(),
        )
    assert fallback.seen == []
    assert len(fake.rows) == 1
    assert fake.rows[0].outcome == "invalid_output"


async def test_remaining_below_floor_skips_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow_timeout(request: ProviderRequest) -> ProviderResponse:
        await asyncio.sleep(request.timeout_ms / 1000)
        raise Timeout("timed out")

    async def ok(request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(text="unused")

    primary = ScriptedProvider("nim", slow_timeout)
    fallback = ScriptedProvider("openrouter", ok)
    patch_providers(monkeypatch, {"nim": primary, "openrouter": fallback})
    fake = FakeSession()
    settings = make_settings(llm_timeout_floor_ms=80)
    with pytest.raises(Timeout):
        await llm.complete(
            route="intent",
            messages=message(),
            timeout_ms=100,
            actor_id="actor-1",
            actor_role="citizen",
            db=cast(AsyncSession, fake),
            settings=settings,
        )
    assert 45 <= primary.seen[0].timeout_ms <= 50
    assert fallback.seen == []
    assert len(fake.rows) == 1


async def test_unconfigured_provider_is_skipped_without_usage_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def ok(request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(text="fallback", tokens_in=1, tokens_out=1)

    fallback = ScriptedProvider("openrouter", ok)
    patch_providers(monkeypatch, {"openrouter": fallback})
    fake = FakeSession()
    settings = make_settings(model_fast=None, llm_timeout_floor_ms=50)
    response = await llm.complete(
        route="intent",
        messages=message(),
        timeout_ms=200,
        actor_id="actor-1",
        actor_role="citizen",
        db=cast(AsyncSession, fake),
        settings=settings,
    )
    assert response.provider == "openrouter"
    # The gateway shrinks the attempt timeout by elapsed setup time, so the
    # remaining budget must be positive and never exceed the caller's 200 ms.
    assert 0 < fallback.seen[0].timeout_ms <= 200
    assert len(fake.rows) == 1


async def test_open_breaker_skips_provider_without_a_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def ok(request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(text="ok", tokens_in=1, tokens_out=1)

    primary = ScriptedProvider("nim", ok)
    fallback = ScriptedProvider("openrouter", ok)
    patch_providers(monkeypatch, {"nim": primary, "openrouter": fallback})
    breaker = CircuitBreaker(
        BreakerConfig(failures=5, window_s=30, open_s=20, successes=2),
        clock=lambda: 100.0,
    )
    for _ in range(5):
        await breaker.record_failure("nim", "nim-fast")
    fake = FakeSession()
    response = await llm.complete(
        route="intent",
        messages=message(),
        timeout_ms=200,
        actor_id="actor-1",
        actor_role="citizen",
        db=cast(AsyncSession, fake),
        settings=make_settings(),
        breaker=breaker,
    )
    assert response.provider == "openrouter"
    assert primary.seen == []
    assert len(fallback.seen) == 1


async def test_all_circuits_open_is_degraded(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ok(request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(text="ok")

    primary = ScriptedProvider("nim", ok)
    fallback = ScriptedProvider("openrouter", ok)
    patch_providers(monkeypatch, {"nim": primary, "openrouter": fallback})
    breaker = CircuitBreaker(
        BreakerConfig(failures=1, window_s=30, open_s=20, successes=2),
        clock=lambda: 100.0,
    )
    await breaker.record_failure("nim", "nim-fast")
    await breaker.record_failure("openrouter", "or-fast")
    store = llm.DegradedStore(settings=None)
    with pytest.raises(Degraded):
        await llm.complete(
            route="intent",
            messages=message(),
            timeout_ms=200,
            actor_id="actor-1",
            actor_role="citizen",
            data_classification="synthetic",
            settings=make_settings(),
            breaker=breaker,
            degraded_store=store,
        )
    assert primary.seen == []
    assert fallback.seen == []
    signal = await store.get("intent")
    assert signal is not None
    assert signal.reason == "required_circuits_open"


async def test_openrouter_free_variant_blocked_for_real_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1},
            },
        )

    provider = OpenRouterProvider(
        api_key="test-key",  # gitleaks:allow (fake test value)
        model="free-model:free",
        base_url="http://openrouter.test/api/v1",
        transport=httpx.MockTransport(handler),
    )
    patch_providers(monkeypatch, {"openrouter": provider})
    settings = make_settings(
        llm_provider_order=["openrouter"],
        openrouter_model_fast="free-model:free",
        nim_api_key=None,
    )
    fake = FakeSession()
    with pytest.raises(Unavailable):
        await llm.complete(
            route="intent",
            messages=message("real complaint text"),
            actor_id="actor-1",
            actor_role="citizen",
            data_classification="real",
            db=cast(AsyncSession, fake),
            settings=settings,
        )
    assert seen == []
    assert fake.rows == []

    response = await llm.complete(
        route="intent",
        messages=message("synthetic text"),
        actor_id="actor-1",
        actor_role="citizen",
        data_classification="synthetic",
        db=cast(AsyncSession, fake),
        settings=settings,
    )
    assert response.text == "ok"
    assert seen[0]["provider"] == {"zdr": True, "data_collection": "deny"}
