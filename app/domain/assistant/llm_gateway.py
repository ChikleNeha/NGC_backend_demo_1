"""Thin view of the existing LLM gateway for the assistant (spec 7.1, 15.3).

All model calls still go through `app.llm.complete`. This module only names the route
and exposes the degraded check so the conversation code does not import provider details.
"""

from __future__ import annotations

from app.config import Settings
from app.llm import complete as _complete
from app.llm.degraded import default_degraded
from app.llm.types import LLMError, OutputValidationError

ASSISTANT_ROUTE = "assistant_chat"

complete = _complete

__all__ = ["ASSISTANT_ROUTE", "LLMError", "OutputValidationError", "complete", "is_degraded"]


async def is_degraded(settings: Settings) -> bool:
    """True when the gateway has recorded degraded mode for the assistant route."""
    store = default_degraded(settings)
    signal = await store.get(ASSISTANT_ROUTE)
    return signal is not None
