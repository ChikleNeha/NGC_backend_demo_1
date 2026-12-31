import re
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from app.config import Environment, Settings
from app.llm.routes import (
    ROUTE_TIERS,
    effective_route_timeout,
    load_routes,
    parse_attempt_shares,
    resolve_model,
)
from app.llm.types import InvalidRequest, Unavailable

ROOT = Path(__file__).resolve().parents[1]
MODEL_LITERAL_PATTERNS = [
    r"nvidia/",
    r"nemotron",
    r"llama3",
    r"gpt-",
    r"claude",
    r"openrouter/",
]


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "env": Environment.LOCAL,
        "llm_provider_order": ["fake"],
        "nim_api_key": None,
        "nim_base_url": None,
        "openrouter_api_key": None,
        "ollama_base_url": None,
        "ollama_model": None,
        "model_fast": None,
        "model_standard": None,
        "model_deep": None,
        "model_embed": None,
        "embed_dim": None,
        "openrouter_model_fast": None,
        "openrouter_model_standard": None,
        "openrouter_model_deep": None,
    }
    values.update(overrides)
    return Settings.model_construct(**cast(Any, values))


def test_every_spec_route_is_registered_with_expected_tier() -> None:
    routes = load_routes()
    assert set(routes.routes) == set(ROUTE_TIERS)
    for name, expected_tier in ROUTE_TIERS.items():
        assert routes.get(name).tier == expected_tier
    assert routes.get("intent").max_input_tokens == 2000
    assert routes.get("intent").max_output_tokens == 150
    assert routes.get("intent").timeout_ms == 6000
    assert routes.get("guard_classifier").timeout_ms == 6000
    assert routes.get("understand").timeout_ms == 6000
    assert routes.get("summarize_cluster").timeout_ms == 20000
    assert routes.get("deep_review").max_output_tokens == 1000
    assert routes.get("embed").timeout_ms == 10000
    assert routes.get("embed").max_input_tokens is None


def test_unknown_route_is_rejected() -> None:
    with pytest.raises(InvalidRequest):
        load_routes().get("no_such_route")


def test_yaml_contains_no_model_ids() -> None:
    raw = yaml.safe_load((ROOT / "app/llm/llm_routes.yaml").read_text(encoding="utf-8"))
    for route, config in raw["routes"].items():
        assert set(config) <= {
            "tier",
            "max_input_tokens",
            "max_output_tokens",
            "temperature",
            "timeout_ms",
        }, route


def test_source_contains_no_model_literals() -> None:
    files = [*list((ROOT / "app/llm").rglob("*.py")), ROOT / "app/llm/llm_routes.yaml"]
    for path in files:
        text = path.read_text(encoding="utf-8")
        for pattern in MODEL_LITERAL_PATTERNS:
            assert re.search(pattern, text, re.IGNORECASE) is None, (path, pattern)


def test_models_resolve_from_environment_settings_only() -> None:
    settings = make_settings(
        model_fast="env-fast",
        model_standard="env-standard",
        model_deep="env-deep",
        model_embed="env-embed",
        openrouter_model_fast="or-fast",
        openrouter_model_standard="or-standard",
        openrouter_model_deep="or-deep",
        ollama_model="local-model",
    )
    assert resolve_model("intent", "nim", settings) == "env-fast"
    assert resolve_model("summarize_cluster", "nim", settings) == "env-standard"
    assert resolve_model("deep_review", "nim", settings) == "env-deep"
    assert resolve_model("embed", "nim", settings) == "env-embed"
    assert resolve_model("intent", "openrouter", settings) == "or-fast"
    assert resolve_model("planner", "openrouter", settings) == "or-standard"
    assert resolve_model("deep_review", "openrouter", settings) == "or-deep"
    assert resolve_model("understand", "ollama", settings) == "local-model"
    assert resolve_model("intent", "fake", settings) == "fake"


def test_missing_model_setting_is_unavailable() -> None:
    settings = make_settings()
    with pytest.raises(Unavailable):
        resolve_model("intent", "nim", settings)
    with pytest.raises(Unavailable):
        resolve_model("embed", "openrouter", settings)
    with pytest.raises(Unavailable):
        resolve_model("intent", "ollama", settings)


def test_unknown_provider_is_unavailable() -> None:
    with pytest.raises(Unavailable):
        resolve_model("intent", "other", make_settings())


def test_embed_route_rejects_openrouter_without_a_model_setting() -> None:
    settings = make_settings(openrouter_model_fast="or-fast")
    with pytest.raises(Unavailable, match="embeddings"):
        resolve_model("embed", "openrouter", settings)


def test_route_timeout_is_configurable_by_environment_string() -> None:
    settings = make_settings(llm_route_timeouts="intent=7000,guard_classifier=6500")
    assert effective_route_timeout("intent", settings) == 7000
    assert effective_route_timeout("guard_classifier", settings) == 6500
    assert effective_route_timeout("understand", settings) == 6000
    assert effective_route_timeout("intent", make_settings()) == 6000


def test_bad_route_timeout_override_is_rejected() -> None:
    for raw in ("intent", "intent=abc", "intent=0"):
        with pytest.raises(ValueError):
            effective_route_timeout("intent", make_settings(llm_route_timeouts=raw))


def test_attempt_shares_are_parsed_and_validated() -> None:
    assert parse_attempt_shares("0.5,0.5") == (0.5, 0.5)
    for raw in ("", "0.5,0", "0.5,nope", "1.5"):
        with pytest.raises(ValueError):
            parse_attempt_shares(raw)
