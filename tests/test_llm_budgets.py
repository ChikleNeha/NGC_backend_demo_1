from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

import app.llm as llm
from app.config import Environment, Settings
from app.db.models.llm import LLMUsage
from app.llm.budgets import BudgetManager
from app.llm.providers.fake import configure_fake, reset_fake
from app.llm.types import (
    BudgetExceeded,
    ChatMessage,
    Degraded,
    InvalidRequest,
    ProviderRequest,
    ProviderResponse,
)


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
        "llm_daily_tokens_citizen": 60_000,
        "llm_daily_tokens_staff": 400_000,
        "llm_global_daily_token_cap": 5_000_000,
        "llm_economy_percent": 80,
        "llm_essential_percent": 100,
        "llm_economy_output_factor": 0.5,
        "llm_budget_alert_percentages": "50,80,100",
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


async def test_per_user_daily_token_budget_blocks_without_provider_call() -> None:
    calls: list[ProviderRequest] = []

    def handler(request: ProviderRequest) -> ProviderResponse:
        calls.append(request)
        return ProviderResponse(text="ok", tokens_in=6, tokens_out=0)

    configure_fake(generate=handler)
    settings = make_settings(llm_daily_tokens_citizen=10)
    fake = FakeSession()
    for _ in range(2):
        response = await llm.complete(
            route="intent",
            messages=message(),
            actor_id="citizen-1",
            actor_role="citizen",
            db=cast(AsyncSession, fake),
            settings=settings,
        )
        assert response.text == "ok"
    with pytest.raises(BudgetExceeded):
        await llm.complete(
            route="intent",
            messages=message(),
            actor_id="citizen-1",
            actor_role="citizen",
            db=cast(AsyncSession, fake),
            settings=settings,
        )
    assert len(calls) == 2
    assert len(fake.rows) == 2
    assert all(row.cost_estimate == 0.0 for row in fake.rows)


async def test_staff_budget_is_separate_and_role_specific() -> None:
    configure_fake(generate=lambda req: ProviderResponse(text="ok", tokens_in=6, tokens_out=0))
    settings = make_settings(llm_daily_tokens_citizen=5, llm_daily_tokens_staff=100)
    fake = FakeSession()
    response = await llm.complete(
        route="intent",
        messages=message(),
        actor_id="staff-1",
        actor_role="staff",
        db=cast(AsyncSession, fake),
        settings=settings,
    )
    assert response.text == "ok"


async def test_actor_id_and_role_are_required() -> None:
    configure_fake()
    fake = FakeSession()
    cases: list[dict[str, Any]] = [
        {"actor_id": None, "actor_role": "citizen"},
        {"actor_id": "u", "actor_role": None},
    ]
    for kwargs in cases:
        with pytest.raises(InvalidRequest, match="actor"):
            await llm.complete(
                route="intent",
                messages=message(),
                db=cast(AsyncSession, fake),
                settings=make_settings(),
                **kwargs,
            )
    assert fake.rows == []


async def test_economy_mode_scales_outputs_and_then_essential_degrades() -> None:
    calls: list[ProviderRequest] = []
    tokens = iter([85, 20, 5])

    def handler(request: ProviderRequest) -> ProviderResponse:
        calls.append(request)
        return ProviderResponse(text="ok", tokens_in=next(tokens), tokens_out=0)

    configure_fake(generate=handler)
    settings = make_settings(
        llm_global_daily_token_cap=100,
        llm_daily_tokens_citizen=1_000_000,
        llm_budget_alert_percentages="",
    )
    store = llm.DegradedStore(settings=settings)
    fake = FakeSession()
    first = await llm.complete(
        route="intent",
        messages=message(),
        actor_id="actor-1",
        actor_role="citizen",
        db=cast(AsyncSession, fake),
        settings=settings,
        degraded_store=store,
    )
    assert first.text == "ok"
    assert calls[0].max_output_tokens == 150

    second = await llm.complete(
        route="intent",
        messages=message(),
        actor_id="actor-1",
        actor_role="citizen",
        db=cast(AsyncSession, fake),
        settings=settings,
        degraded_store=store,
    )
    assert second.text == "ok"
    assert calls[1].max_output_tokens == 75

    with pytest.raises(Degraded):
        await llm.complete(
            route="intent",
            messages=message(),
            actor_id="actor-1",
            actor_role="citizen",
            db=cast(AsyncSession, fake),
            settings=settings,
            degraded_store=store,
        )
    assert len(calls) == 2
    signal = await store.get("intent")
    assert signal is not None
    assert signal.reason == "budget_essential"


async def test_economy_mode_blocks_deep_route() -> None:
    configure_fake(generate=lambda req: ProviderResponse(text="ok", tokens_in=85, tokens_out=0))
    settings = make_settings(
        llm_global_daily_token_cap=100,
        llm_daily_tokens_staff=1_000_000,
        llm_budget_alert_percentages="",
    )
    store = llm.DegradedStore(settings=settings)
    fake = FakeSession()
    await llm.complete(
        route="intent",
        messages=message(),
        actor_id="staff-1",
        actor_role="staff",
        db=cast(AsyncSession, fake),
        settings=settings,
        degraded_store=store,
    )
    with pytest.raises(Degraded, match="economy"):
        await llm.complete(
            route="deep_review",
            messages=message(),
            actor_id="staff-1",
            actor_role="staff",
            db=cast(AsyncSession, fake),
            settings=settings,
            degraded_store=store,
        )
    assert (await store.get("deep_review")) is not None


async def test_budget_alerts_fire_once_per_threshold() -> None:
    amounts = iter([60, 25, 5, 1])

    def handler(request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(text="ok", tokens_in=next(amounts), tokens_out=0)

    configure_fake(generate=handler)
    settings = make_settings(
        llm_global_daily_token_cap=100,
        llm_daily_tokens_citizen=1_000_000,
    )
    fake = FakeSession()
    with capture_logs() as logs:
        for _ in range(3):
            await llm.complete(
                route="intent",
                messages=message(),
                actor_id="actor-1",
                actor_role="citizen",
                db=cast(AsyncSession, fake),
                settings=settings,
            )
    alerts = [entry for entry in logs if entry.get("event") == "llm.budget_alert"]
    assert [entry["threshold_percent"] for entry in alerts] == [50, 80]
    assert all(entry["global_token_cap"] == 100 for entry in alerts)


async def test_budget_manager_fails_open_when_redis_is_broken() -> None:
    class BrokenRedis:
        async def get(self, *args: Any, **kwargs: Any) -> Any:
            raise OSError("redis down")

        async def set(self, *args: Any, **kwargs: Any) -> Any:
            raise OSError("redis down")

        async def incrby(self, *args: Any, **kwargs: Any) -> Any:
            raise OSError("redis down")

        async def expire(self, *args: Any, **kwargs: Any) -> Any:
            raise OSError("redis down")

    settings = make_settings(llm_daily_tokens_citizen=1)
    manager = BudgetManager(settings, redis=BrokenRedis())  # type: ignore[arg-type]
    decision = await manager.check(
        actor_id="u", actor_role="citizen", route_tier="fast", route="intent"
    )
    assert decision.mode == "normal"
    await manager.record_tokens(actor_id="u", actor_role="citizen", tokens_in=10, tokens_out=0)


def test_budget_manager_validates_role() -> None:
    manager = BudgetManager(make_settings())
    with pytest.raises(ValueError):
        manager.actor_limit("other")


def test_economy_scaling_helpers_are_deterministic() -> None:
    manager = BudgetManager(make_settings(llm_economy_output_factor=0.5))
    assert manager.economy_max_output(150) == 75
    assert manager.economy_max_output(None) is None
    assert manager.economy_max_output(1) == 1
