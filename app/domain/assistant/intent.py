"""Fast-route intent classification and the deterministic navigation whitelist.

The model may classify the turn and name one of a small set of known navigation
destinations. It never emits a URL or route path; the server maps a known id from a
fixed whitelist to the route id returned to the client. Unknown or failed
classification degrades to the existing assistant pipeline.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.config import Settings
from app.domain.assistant import llm_gateway
from app.domain.guard import wrap_untrusted
from app.domain.masking import mask_text
from app.llm.types import ChatMessage

ASSISTANT_INTENT_ROUTE = "intent"

# A fixed whitelist. The model can only choose one of these targets; the server maps
# it to a route id and never echoes a model-provided string directly as a URL.
NAV_ROUTES: dict[str, str] = {
    "complaints": "complaints",
    "new_complaint": "new_complaint",
    "knowledge": "knowledge",
    "home": "home",
    "profile": "profile",
}

IntentName = Literal[
    "chat",
    "complaint_filing",
    "mixed",
    "navigation",
    "unknown",
]
NavTarget = Literal["complaints", "new_complaint", "knowledge", "home", "profile"]


class IntentResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: IntentName = "chat"
    navigation_target: NavTarget | None = None
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)


_SYSTEM = (
    "Classify the citizen's message for a civic grievance assistant. Choose exactly one "
    "intent:\n"
    "- chat: a question or conversation about policy, services or their own complaint.\n"
    "- complaint_filing: they want to file a new complaint.\n"
    "- mixed: both a chat question and a wish to file a complaint.\n"
    "- navigation: they want to open a screen in the app.\n"
    "For navigation only, choose navigation_target from this fixed list: "
    "complaints, new_complaint, knowledge, home, profile. Never return a URL or path. "
    "If unsure choose unknown. Reply JSON only: "
    '{"intent": "<name>", "navigation_target": null, "confidence": 0.0}.'
)


async def classify_intent(
    *,
    db: Any,
    settings: Settings,
    principal: Any,
    message: str,
    trace_id: str | None,
    conversation_id: str,
) -> IntentResult | None:
    """Classify one turn on the fast route. Failure-isolated; returns None on failure."""
    if await llm_gateway.is_degraded(settings):
        return None
    safe = wrap_untrusted(mask_text(message))
    try:
        response = await llm_gateway.complete(
            route=ASSISTANT_INTENT_ROUTE,
            system=_SYSTEM,
            messages=[ChatMessage(role="user", content=safe)],
            response_schema=IntentResult,
            prompt_version="assistant/intent/v1",
            actor_id=principal.subject_id,
            actor_role="staff" if principal.role in ("officer", "admin") else "citizen",
            data_classification="real",
            db=db,
            trace_id=trace_id,
            metadata={"conversation_id": conversation_id},
            settings=settings,
        )
    except Exception:
        return None
    parsed = response.parsed
    if isinstance(parsed, IntentResult):
        return parsed
    return None


def resolve_nav_hint(result: IntentResult | None) -> str | None:
    """Map a classified navigation intent to a fixed route id, or None."""
    if result is None or result.intent != "navigation":
        return None
    if result.navigation_target is None:
        return NAV_ROUTES["complaints"]
    return NAV_ROUTES.get(result.navigation_target)
