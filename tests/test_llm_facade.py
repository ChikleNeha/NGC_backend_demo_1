import json
from typing import Any, cast

import pytest
from pydantic import BaseModel, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

import app.llm as llm
from app.config import Environment, Settings
from app.db.models.llm import LLMUsage
from app.llm.providers.fake import configure_fake, reset_fake
from app.llm.types import (
    ChatMessage,
    EmbeddingResponse,
    InvalidRequest,
    OutputValidationError,
    ProviderResponse,
    RateLimited,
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
    confidence: float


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


@pytest.fixture(autouse=True)
def _reset_fake() -> Any:
    reset_fake()
    llm.reset_breaker_memory()
    llm.reset_budget_memory()
    llm.reset_degraded_memory()
    yield
    reset_fake()
    llm.reset_breaker_memory()
    llm.reset_budget_memory()
    llm.reset_degraded_memory()


def message(text: str = "hello") -> list[ChatMessage]:
    return [ChatMessage(role="user", content=text)]


async def test_facade_complete_records_usage() -> None:
    fake = FakeSession()
    response = await llm.complete(
        actor_id="test-actor",
        actor_role="citizen",
        route="intent",
        messages=message("check status"),
        system="be brief",
        prompt_version="v1",
        trace_id="trace-1",
        db=cast(AsyncSession, fake),
        settings=make_settings(),
    )
    assert response.text == "fake:check status"
    assert response.route == "intent"
    assert response.model == "fake"
    assert response.prompt_version == "v1"
    assert response.parsed is None
    assert len(fake.rows) == 1
    row = fake.rows[0]
    assert row.route == "intent"
    assert row.model == "fake"
    assert row.prompt_version == "v1"
    assert row.trace_id == "trace-1"
    assert row.outcome == "ok"
    assert row.cost_estimate == 0
    assert row.cache_status == "miss"
    assert row.tokens_in > 0


async def test_structured_output_is_validated_in_code() -> None:
    fake = FakeSession()
    configure_fake(
        generate=lambda req: ProviderResponse(
            text=json.dumps({"verdict": "ok", "confidence": 0.9}),
            tokens_in=10,
            tokens_out=5,
        )
    )
    response = await llm.complete(
        actor_id="test-actor",
        actor_role="citizen",
        route="understand",
        messages=message("pothole on main road"),
        response_schema=Answer,
        db=cast(AsyncSession, fake),
        settings=make_settings(),
    )
    assert isinstance(response.parsed, Answer)
    assert response.parsed.verdict == "ok"
    assert response.tokens_out == 5


async def test_structured_output_rejects_invalid_json_and_records_outcome() -> None:
    fake = FakeSession()
    configure_fake(generate=lambda req: ProviderResponse(text="not json"))
    with pytest.raises(OutputValidationError):
        await llm.complete(
            actor_id="test-actor",
            actor_role="citizen",
            route="understand",
            messages=message(),
            response_schema=Answer,
            db=cast(AsyncSession, fake),
            settings=make_settings(),
        )
    assert fake.rows[0].outcome == "invalid_output"


async def test_structured_output_rejects_wrong_shape() -> None:
    fake = FakeSession()
    configure_fake(generate=lambda req: ProviderResponse(text=json.dumps({"verdict": "ok"})))
    with pytest.raises(OutputValidationError):
        await llm.complete(
            actor_id="test-actor",
            actor_role="citizen",
            route="understand",
            messages=message(),
            response_schema=Answer,
            db=cast(AsyncSession, fake),
            settings=make_settings(),
        )


async def test_structured_output_accepts_json_code_fence() -> None:
    fake = FakeSession()
    configure_fake(
        generate=lambda req: ProviderResponse(
            text='```json\n{"verdict": "ok", "confidence": 1}\n```'
        )
    )
    response = await llm.complete(
        actor_id="test-actor",
        actor_role="citizen",
        route="understand",
        messages=message(),
        response_schema=Answer,
        db=cast(AsyncSession, fake),
        settings=make_settings(),
    )
    assert isinstance(response.parsed, Answer)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"messages": []},
        {"messages": [ChatMessage(role="user", content="   ")]},
        {"messages": message(), "max_output_tokens": 1000},
        {"messages": message(), "temperature": 3.0},
        {"messages": message(), "timeout_ms": 0},
        {"messages": message(), "route": "embed"},
        {"messages": message(), "route": "not_a_route"},
        {"messages": message("a" * 5000), "route": "guard_classifier"},
    ],
)
async def test_invalid_requests_never_call_provider(kwargs: dict[str, Any]) -> None:
    fake = FakeSession()
    called = False

    def handler(req: Any) -> ProviderResponse:
        nonlocal called
        called = True
        return ProviderResponse(text="unexpected")

    configure_fake(generate=handler)
    values: dict[str, Any] = {
        "actor_id": "test-actor",
        "actor_role": "citizen",
        "route": "intent",
        "messages": message(),
        "db": cast(AsyncSession, fake),
        "settings": make_settings(),
    }
    values.update(kwargs)
    with pytest.raises(InvalidRequest):
        await llm.complete(**values)
    assert called is False
    assert fake.rows == []


async def test_provider_error_is_normalized_and_recorded() -> None:
    fake = FakeSession()

    def limited(req: Any) -> ProviderResponse:
        raise RateLimited("slow down")

    configure_fake(generate=limited)
    with pytest.raises(RateLimited):
        await llm.complete(
            actor_id="test-actor",
            actor_role="citizen",
            route="intent",
            messages=message(),
            db=cast(AsyncSession, fake),
            settings=make_settings(),
        )
    assert fake.rows[0].outcome == "rate_limited"
    assert fake.rows[0].tokens_in == 0


async def test_missing_provider_or_model_is_unavailable() -> None:
    fake = FakeSession()
    with pytest.raises(Unavailable):
        await llm.complete(
            actor_id="test-actor",
            actor_role="citizen",
            route="intent",
            messages=message(),
            db=cast(AsyncSession, fake),
            settings=make_settings(env=Environment.PRODUCTION, llm_provider_order=None),
        )
    with pytest.raises(Unavailable):
        await llm.complete(
            actor_id="test-actor",
            actor_role="citizen",
            route="intent",
            messages=message(),
            db=cast(AsyncSession, fake),
            settings=make_settings(llm_provider_order=["nim"]),
        )
    with pytest.raises(Unavailable):
        await llm.complete(
            actor_id="test-actor",
            actor_role="citizen",
            route="intent",
            messages=message(),
            db=cast(AsyncSession, fake),
            settings=make_settings(
                llm_provider_order=["nim"], nim_api_key=SecretStr("key"), model_fast=None
            ),
        )


async def test_embed_uses_gateway_and_records_usage() -> None:
    fake = FakeSession()
    configure_fake(embed=lambda req: EmbeddingResponse(vectors=((0.1, 0.2),), tokens_in=4))
    result = await llm.embed(
        actor_id="test-actor",
        actor_role="citizen",
        texts=["hello"],
        dimensions=2,
        complaint_id=None,
        db=cast(AsyncSession, fake),
        settings=make_settings(),
    )
    assert result.model == "fake"
    assert result.vectors == ((0.1, 0.2),)
    assert result.tokens_in == 4
    row = fake.rows[0]
    assert row.route == "embed"
    assert row.outcome == "ok"
    assert row.tokens_out == 0


async def test_embed_rejects_bad_inputs_before_calling_provider() -> None:
    fake = FakeSession()
    called = False

    def handler(req: Any) -> EmbeddingResponse:
        nonlocal called
        called = True
        return EmbeddingResponse(vectors=((0.1,),))

    configure_fake(embed=handler)
    cases: list[dict[str, Any]] = [
        {"texts": []},
        {"texts": ["ok", "  "]},
        {"texts": ["ok"], "dimensions": 0},
        {"texts": ["ok"], "route": "intent"},
    ]
    for kwargs in cases:
        with pytest.raises(InvalidRequest):
            await llm.embed(
                actor_id="test-actor",
                actor_role="citizen",
                db=cast(AsyncSession, fake),
                settings=make_settings(),
                **kwargs,
            )
    assert called is False


async def test_embed_dimension_mismatch_records_invalid_output() -> None:
    fake = FakeSession()
    configure_fake(embed=lambda req: EmbeddingResponse(vectors=((0.1, 0.2, 0.3),)))
    with pytest.raises(OutputValidationError):
        await llm.embed(
            actor_id="test-actor",
            actor_role="citizen",
            texts=["hello"],
            dimensions=2,
            db=cast(AsyncSession, fake),
            settings=make_settings(),
        )
    assert fake.rows[0].outcome == "invalid_output"


async def test_embed_provider_error_is_recorded() -> None:
    fake = FakeSession()

    def down(req: Any) -> EmbeddingResponse:
        raise Unavailable("down")

    configure_fake(embed=down)
    with pytest.raises(Unavailable):
        await llm.embed(
            actor_id="test-actor",
            actor_role="citizen",
            texts=["hello"],
            db=cast(AsyncSession, fake),
            settings=make_settings(),
        )
    assert fake.rows[0].outcome == "unavailable"


async def test_embed_has_no_cross_provider_model() -> None:
    fake = FakeSession()
    with pytest.raises(Unavailable):
        await llm.embed(
            actor_id="test-actor",
            actor_role="citizen",
            texts=["hello"],
            db=cast(AsyncSession, fake),
            settings=make_settings(
                llm_provider_order=["openrouter"],
                openrouter_api_key=SecretStr("key"),
                model_embed="configured-embed",
            ),
        )


async def test_fake_embed_default_is_deterministic() -> None:
    fake = FakeSession()
    first = await llm.embed(
        actor_id="test-actor",
        actor_role="citizen",
        texts=["same text"],
        db=cast(AsyncSession, fake),
        settings=make_settings(),
    )
    second = await llm.embed(
        actor_id="test-actor",
        actor_role="citizen",
        texts=["same text"],
        db=cast(AsyncSession, fake),
        settings=make_settings(),
    )
    assert first.vectors == second.vectors
    assert len(first.vectors[0]) == 16
