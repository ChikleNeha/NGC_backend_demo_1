"""Opt-in live provider tests. Skipped without a key; never run in CI.

Every completion tier is proven by a real completion, not by the model catalog.
OpenRouter tests only run configured free models (ids ending in :free) so a paid
model can never be called by accident.
"""

from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import app.llm as llm
from app.config import Settings
from app.llm.types import ChatMessage, Timeout, Unavailable

pytestmark = pytest.mark.live_llm

TIERS = (
    ("fast", "intent"),
    ("standard", "planner"),
    ("deep", "deep_review"),
)


class FakeSession:
    def __init__(self) -> None:
        self.rows: list[Any] = []

    def add(self, row: Any) -> None:
        self.rows.append(row)

    async def flush(self) -> None:
        return None


def _nim_model(settings: Settings, tier: str) -> str | None:
    return {
        "fast": settings.model_fast,
        "standard": settings.model_standard,
        "deep": settings.model_deep,
    }[tier]


def _openrouter_model(settings: Settings, tier: str) -> str | None:
    return {
        "fast": settings.openrouter_model_fast,
        "standard": settings.openrouter_model_standard,
        "deep": settings.openrouter_model_deep,
    }[tier]


async def _complete_and_check(
    *,
    settings: Settings,
    provider: str,
    route: str,
    model: str,
) -> None:
    fake = FakeSession()
    response = await llm.complete(
        route=route,
        messages=[ChatMessage(role="user", content="Reply with the single word OK.")],
        db=cast(AsyncSession, fake),
        provider_order=[provider],
        settings=settings,
    )
    assert response.text.strip()
    assert response.model == model
    assert fake.rows[-1].outcome == "ok"


@pytest.mark.parametrize(("tier", "route"), TIERS)
async def test_nim_live_complete_per_tier(
    live_llm_settings: Settings, tier: str, route: str
) -> None:
    settings = live_llm_settings
    if settings.nim_api_key is None:
        pytest.skip("NIM_API_KEY is not set")
    model = _nim_model(settings, tier)
    if not model:
        pytest.skip(f"MODEL_{tier.upper()} is not set")
    await _complete_and_check(settings=settings, provider="nim", route=route, model=model)


@pytest.mark.parametrize(("tier", "route"), TIERS)
async def test_openrouter_free_live_complete_per_tier(
    live_llm_settings: Settings, tier: str, route: str
) -> None:
    settings = live_llm_settings
    if settings.openrouter_api_key is None:
        pytest.skip("OPENROUTER_API_KEY is not set")
    model = _openrouter_model(settings, tier)
    if not model:
        pytest.skip(f"OPENROUTER_MODEL_{tier.upper()} is not set")
    if not model.endswith(":free"):
        pytest.fail(
            f"OPENROUTER_MODEL_{tier.upper()} is not a free model; "
            "live tests never call paid models"
        )
    try:
        await _complete_and_check(
            settings=settings, provider="openrouter", route=route, model=model
        )
    except Unavailable as error:
        pytest.fail(
            f"OPENROUTER_MODEL_{tier.upper()} could not be called: {error}. "
            "Pick another model whose id ends in :free."
        )


async def test_nim_live_embed(live_llm_settings: Settings) -> None:
    """Kept on the configured embedding model; skipped while NIM reports it degraded."""
    settings = live_llm_settings
    if settings.nim_api_key is None:
        pytest.skip("NIM_API_KEY is not set")
    if not settings.model_embed:
        pytest.skip("MODEL_EMBED is not set")
    fake = FakeSession()
    try:
        result = await llm.embed(
            texts=["synthetic test sentence"],
            db=cast(AsyncSession, fake),
            provider_order=["nim"],
            settings=settings,
            dimensions=settings.embed_dim,
        )
    except (Timeout, Unavailable) as error:
        pytest.skip(
            f"NIM embedding is unavailable or degraded right now ({error}); "
            "live embedding remains unverified"
        )
    assert len(result.vectors) == 1
    assert result.vectors[0]
    assert fake.rows[-1].outcome == "ok"
