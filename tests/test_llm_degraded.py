from typing import Any, cast

import pytest
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

import app.llm as llm
from app.config import Environment, Settings
from app.db.models.llm import LLMUsage
from app.llm.breaker import BreakerConfig, CircuitBreaker
from app.llm.budgets import BudgetManager
from app.llm.degraded import DegradedStore
from app.llm.providers.fake import configure_fake, reset_fake
from app.llm.types import ChatMessage, Degraded, ProviderResponse, Unavailable


class FakeSession:
    def __init__(self) -> None:
        self.rows: list[LLMUsage] = []

    def add(self, row: LLMUsage) -> None:
        self.rows.append(row)

    async def flush(self) -> None:
        return None


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "env": Environment.LOCAL,
        "llm_provider_order": ["fake"],
        "llm_degraded_ttl_s": 300,
    }
    values.update(overrides)
    return Settings.model_construct(**cast(Any, values))


def message(text: str = "hello") -> list[ChatMessage]:
    return [ChatMessage(role="user", content=text)]


@pytest.fixture(autouse=True)
def _reset() -> Any:
    reset_fake()
    llm.reset_breaker_memory()
    llm.reset_budget_memory()
    llm.reset_degraded_memory()
    yield
    reset_fake()
    llm.reset_breaker_memory()
    llm.reset_budget_memory()
    llm.reset_degraded_memory()


class BrokenRedis:
    async def get(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisError("redis down")

    async def set(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisError("redis down")

    async def delete(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisError("redis down")


async def test_all_fallbacks_failed_records_degraded_and_raises_last_error() -> None:
    def down(request: Any) -> Any:
        raise Unavailable("down")

    configure_fake(generate=down)
    settings = make_settings(llm_provider_order=["fake"])
    store = DegradedStore(settings=settings)
    with pytest.raises(Unavailable):
        await llm.complete(
            route="intent",
            messages=message(),
            actor_id="actor-1",
            actor_role="citizen",
            db=cast(AsyncSession, FakeSession()),
            settings=settings,
            degraded_store=store,
        )
    signal = await store.get("intent")
    assert signal is not None
    assert signal.reason == "all_fallbacks_failed"


async def test_degraded_state_has_ttl_with_fake_clock() -> None:
    now = [1000.0]
    store = DegradedStore(
        clock=lambda: now[0],
        ttl_s=10,
    )
    await store.record("budget_essential", "intent")
    assert await store.get("intent") is not None
    now[0] += 10.0
    assert await store.get("intent") is None


async def test_degraded_state_writes_redis_with_ttl() -> None:
    class FakeRedis:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}
            self.ttls: dict[str, int] = {}

        async def get(self, key: str) -> str | None:
            return self.values.get(key)

        async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
            self.values[key] = value
            if ex is not None:
                self.ttls[key] = ex
            return True

        async def delete(self, key: str) -> int:
            self.values.pop(key, None)
            return 1

    redis = FakeRedis()
    store = DegradedStore(redis=redis, ttl_s=42)  # type: ignore[arg-type]
    await store.record("required_circuits_open", "intent")
    assert "llm:degraded:intent" in redis.values
    assert redis.ttls["llm:degraded:intent"] == 42
    signal = await store.get("intent")
    assert signal is not None
    assert signal.reason == "required_circuits_open"


async def test_redis_loss_never_blocks_completion() -> None:
    configure_fake(generate=lambda req: ProviderResponse(text="ok", tokens_in=1, tokens_out=1))
    settings = make_settings()
    broken = BrokenRedis()
    breaker = CircuitBreaker(
        BreakerConfig(failures=2),
        redis=cast(Any, broken),
        clock=lambda: 100.0,
    )
    budgets = BudgetManager(settings, redis=broken)  # type: ignore[arg-type]
    store = DegradedStore(settings=settings, redis=broken)  # type: ignore[arg-type]
    response = await llm.complete(
        route="intent",
        messages=message(),
        actor_id="actor-1",
        actor_role="citizen",
        db=cast(AsyncSession, FakeSession()),
        settings=settings,
        breaker=breaker,
        budgets=budgets,
        degraded_store=store,
    )
    assert response.text == "ok"
    assert response.provider == "fake"


async def test_essential_mode_returns_degraded_signal() -> None:
    configure_fake(generate=lambda req: ProviderResponse(text="ok", tokens_in=1, tokens_out=1))
    settings = make_settings(
        llm_global_daily_token_cap=10,
        llm_daily_tokens_citizen=1_000_000,
        llm_budget_alert_percentages="",
    )
    budgets = llm.default_budgets(settings)
    await budgets.record_tokens(actor_id="seed", actor_role="staff", tokens_in=10, tokens_out=0)
    store = DegradedStore(settings=settings)
    with pytest.raises(Degraded):
        await llm.complete(
            route="intent",
            messages=message(),
            actor_id="actor-1",
            actor_role="citizen",
            db=cast(AsyncSession, FakeSession()),
            settings=settings,
            budgets=budgets,
            degraded_store=store,
        )
    signal = await store.get("intent")
    assert signal is not None
    assert signal.reason == "budget_essential"


async def test_open_breaker_state_persists_in_store_ttl() -> None:
    store = DegradedStore(ttl_s=5)
    await store.record("required_circuits_open", "intent")
    signal = await store.get("intent")
    assert signal is not None
    await store.clear("intent")
    assert await store.get("intent") is None
