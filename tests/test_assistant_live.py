"""Opt-in live assistant smoke tests (Phase 5 Slice B).

Skipped without a provider key and never run in CI. They use only synthetic text and
prove the model proposes the right write tool from the v2 prompts instead of claiming
the action was already done. Set `-m live_llm` to run them.
"""

from __future__ import annotations

from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import app.llm as llm
from app.config import Settings
from app.domain.assistant.chat import AssistantPlan
from app.domain.assistant.context_builder import build_context
from app.domain.assistant.tools import registry
from app.llm.types import Timeout, Unavailable

pytestmark = pytest.mark.live_llm


class FakeSession:
    def __init__(self) -> None:
        self.rows: list[Any] = []

    def add(self, row: Any) -> None:
        self.rows.append(row)

    async def flush(self) -> None:
        return None


async def _plan(settings: Settings, provider: str, message: str) -> AssistantPlan:
    context = build_context(
        language="en",
        role="citizen",
        current_message=message,
        tool_specs=registry().for_role("citizen"),
    )
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            response = await llm.complete(
                actor_id="live-assistant-test",
                actor_role="citizen",
                route="assistant_chat",
                system=context.system,
                messages=context.messages(),
                response_schema=AssistantPlan,
                prompt_version=context.prompt_version,
                data_classification="synthetic",
                db=cast(AsyncSession, FakeSession()),
                provider_order=[provider],
                settings=settings,
                timeout_ms=30_000,
            )
            break
        except (Timeout, Unavailable) as error:
            # Live providers occasionally exceed the short production route budget.
            last_error = error
            if attempt == 2:
                raise
    else:
        raise AssertionError(f"live provider failed: {last_error}")
    parsed = response.parsed
    if isinstance(parsed, AssistantPlan):
        return parsed
    raise AssertionError(f"assistant plan was not parsed: {response.text[:200]}")


def _tool_names(plan: AssistantPlan) -> list[str]:
    return [call.name for call in plan.tool_calls]


@pytest.mark.parametrize("provider", ["nim", "openrouter"])
async def test_live_assistant_proposes_update_preferences(
    live_llm_settings: Settings, provider: str
) -> None:
    settings = live_llm_settings
    if provider == "nim":
        if settings.nim_api_key is None:
            pytest.skip("NIM_API_KEY is not set")
        model = settings.model_fast
    else:
        if settings.openrouter_api_key is None:
            pytest.skip("OPENROUTER_API_KEY is not set")
        model = settings.openrouter_model_fast
        if model and not model.endswith(":free"):
            pytest.fail("live tests never call paid models")
        settings = settings.model_copy(update={"openrouter_zdr": False})
    if not model:
        pytest.skip(f"fast model for {provider} is not set")

    plan = await _plan(settings, provider, "Please change my language to Marathi.")
    assert "update_preferences" in _tool_names(plan), plan


@pytest.mark.parametrize("provider", ["nim", "openrouter"])
async def test_live_assistant_proposes_escalate_to_human(
    live_llm_settings: Settings, provider: str
) -> None:
    settings = live_llm_settings
    if provider == "nim":
        if settings.nim_api_key is None:
            pytest.skip("NIM_API_KEY is not set")
        model = settings.model_fast
    else:
        if settings.openrouter_api_key is None:
            pytest.skip("OPENROUTER_API_KEY is not set")
        model = settings.openrouter_model_fast
        if model and not model.endswith(":free"):
            pytest.fail("live tests never call paid models")
        settings = settings.model_copy(update={"openrouter_zdr": False})
    if not model:
        pytest.skip(f"fast model for {provider} is not set")

    plan = await _plan(settings, provider, "I want to talk to a person.")
    assert "escalate_to_human" in _tool_names(plan), plan
