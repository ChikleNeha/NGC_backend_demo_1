"""Route configuration and model resolution (spec 7.1, 7.2).

Model ids come only from environment settings. This module never contains a model name.
"""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from app.config import Settings
from app.llm.types import InvalidRequest, Unavailable

ROUTES_PATH = Path(__file__).with_name("llm_routes.yaml")

Tier = Literal["fast", "standard", "deep", "embedding"]
ProviderName = Literal["nim", "openrouter", "ollama", "fake"]

ROUTE_TIERS: dict[str, Tier] = {
    "intent": "fast",
    "guard_classifier": "fast",
    "slot_extraction": "fast",
    "understand": "fast",
    "verifier": "fast",
    "rerank": "fast",
    "assistant_chat": "fast",
    "planner": "standard",
    "respond_citizen": "standard",
    "respond_staff": "standard",
    "draft_reply": "standard",
    "summarize_cluster": "standard",
    "deep_review": "deep",
    "embed": "embedding",
}

_TEXT_TIERS: tuple[Tier, ...] = ("fast", "standard", "deep")
_TIER_MODEL_FIELDS: dict[Tier, str] = {
    "fast": "model_fast",
    "standard": "model_standard",
    "deep": "model_deep",
    "embedding": "model_embed",
}
_OPENROUTER_MODEL_FIELDS: dict[Tier, str] = {
    "fast": "openrouter_model_fast",
    "standard": "openrouter_model_standard",
    "deep": "openrouter_model_deep",
}


class RouteConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tier: Tier
    max_input_tokens: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    temperature: float | None = Field(default=None, ge=0, le=2)
    timeout_ms: int = Field(gt=0)


@dataclass(frozen=True)
class Routes:
    routes: dict[str, RouteConfig]

    def get(self, route: str) -> RouteConfig:
        config = self.routes.get(route)
        if config is None:
            raise InvalidRequest(f"unknown route: {route}")
        return config


@lru_cache(maxsize=1)
def load_routes() -> Routes:
    raw: Any = yaml.safe_load(ROUTES_PATH.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("routes"), dict):
        raise ValueError("llm_routes.yaml must contain a routes mapping")
    parsed: dict[str, RouteConfig] = {}
    for name, value in raw["routes"].items():
        if not isinstance(name, str) or not isinstance(value, dict):
            raise ValueError("each route must be a mapping")
        config = RouteConfig.model_validate(value)
        expected_tier = ROUTE_TIERS.get(name)
        if expected_tier is None:
            raise ValueError(f"unknown route in config: {name}")
        if config.tier != expected_tier:
            raise ValueError(f"route {name} must use tier {expected_tier}")
        parsed[name] = config
    missing = set(ROUTE_TIERS) - set(parsed)
    if missing:
        raise ValueError("llm_routes.yaml is missing routes: " + ", ".join(sorted(missing)))
    return Routes(routes=parsed)


def effective_route_timeout(route: str, settings: Settings) -> int:
    """Route timeout from YAML, overridable per route via LLM_ROUTE_TIMEOUTS (route=ms,...)."""
    config = load_routes().get(route)
    raw = getattr(settings, "llm_route_timeouts", None)
    if not raw:
        return config.timeout_ms
    overrides: dict[str, int] = {}
    for entry in str(raw).split(","):
        name, separator, value = entry.strip().partition("=")
        if not separator or not name.strip():
            raise ValueError("LLM_ROUTE_TIMEOUTS entries must look like route=milliseconds")
        try:
            timeout = int(value.strip())
        except ValueError:
            raise ValueError("LLM_ROUTE_TIMEOUTS values must be whole milliseconds") from None
        if timeout <= 0:
            raise ValueError("LLM_ROUTE_TIMEOUTS values must be positive")
        overrides[name.strip()] = timeout
    return overrides.get(route, config.timeout_ms)


def parse_attempt_shares(raw: str) -> tuple[float, ...]:
    """Parse configured fallback attempt shares (positive fractions, e.g. '0.5,0.5')."""
    shares: list[float] = []
    for entry in str(raw).split(","):
        text = entry.strip()
        if not text:
            continue
        try:
            value = float(text)
        except ValueError:
            raise ValueError("LLM_ATTEMPT_SHARES values must be numbers") from None
        if not 0 < value <= 1:
            raise ValueError("LLM_ATTEMPT_SHARES values must be between 0 and 1")
        shares.append(value)
    if not shares:
        raise ValueError("LLM_ATTEMPT_SHARES must contain at least one value")
    return tuple(shares)


def resolve_model(route: str, provider: str, settings: Settings) -> str:
    """Resolve the model id for a route from environment settings only."""
    config = load_routes().get(route)
    if provider == "fake":
        return "fake"
    if provider == "nim":
        field_name = _TIER_MODEL_FIELDS[config.tier]
    elif provider == "openrouter":
        if config.tier not in _TEXT_TIERS:
            raise Unavailable("openrouter does not provide embeddings")
        field_name = _OPENROUTER_MODEL_FIELDS[config.tier]
    elif provider == "ollama":
        if config.tier == "embedding":
            embed_value = (
                settings.ollama_embed_model or settings.model_embed or settings.ollama_model
            )
            if not embed_value:
                raise Unavailable("ollama is missing an embed model id")
            return str(embed_value)
        field_name = "ollama_model"
    else:
        raise Unavailable(f"unknown provider: {provider}")
    value = getattr(settings, field_name, None)
    if not value:
        raise Unavailable(f"{provider} is missing a model id for route {route}")
    return str(value)
