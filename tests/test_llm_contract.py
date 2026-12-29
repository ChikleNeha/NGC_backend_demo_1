import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from app.llm.providers.fake import FakeProvider, configure_fake, reset_fake
from app.llm.providers.nim import NimProvider
from app.llm.providers.ollama import OllamaProvider
from app.llm.providers.openrouter import OpenRouterProvider
from app.llm.types import (
    ChatMessage,
    ContentBlocked,
    EmbeddingRequest,
    InvalidRequest,
    Provider,
    ProviderRequest,
    ProviderResponse,
    QuotaExhausted,
    RateLimited,
    Timeout,
    Unavailable,
)

ADAPTERS = ["fake", "nim", "openrouter", "ollama"]
Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def _reset_fake() -> Any:
    reset_fake()
    yield
    reset_fake()


def _provider(name: str, handler: Handler) -> Provider:
    transport = httpx.MockTransport(handler)
    if name == "fake":
        return FakeProvider()
    if name == "nim":
        return NimProvider(
            api_key="test-key",  # gitleaks:allow (fake test value)
            model="configured-model",
            base_url="http://nim.test/v1",
            transport=transport,
        )
    if name == "openrouter":
        return OpenRouterProvider(
            api_key="test-key",  # gitleaks:allow (fake test value)
            model="configured-model",
            base_url="http://openrouter.test/api/v1",
            transport=transport,
        )
    return OllamaProvider(
        model="configured-model", base_url="http://ollama.test", transport=transport
    )


def _chat_request(**overrides: Any) -> ProviderRequest:
    values: dict[str, Any] = {
        "model": "configured-model",
        "system": "system text",
        "messages": (ChatMessage(role="user", content="hello"),),
        "response_schema": None,
        "tools": None,
        "temperature": 0.0,
        "max_output_tokens": 50,
        "timeout_ms": 1000,
        "cache_prefix_id": None,
        "metadata": {},
    }
    values.update(overrides)
    return ProviderRequest(**values)


def _embed_request() -> EmbeddingRequest:
    return EmbeddingRequest(
        model="configured-model",
        texts=("first", "second"),
        task_type=None,
        dimensions=2,
        timeout_ms=1000,
        metadata={},
    )


def _success_handler(name: str) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if name == "fake":
            configure_fake(
                generate=lambda req: ProviderResponse(
                    text="fake answer",
                    tokens_in=11,
                    tokens_out=7,
                    tokens_cached=2,
                    finish_reason="stop",
                )
            )
            return httpx.Response(200)
        if name == "ollama":
            return httpx.Response(
                200,
                json={
                    "message": {"content": "ollama answer"},
                    "prompt_eval_count": 11,
                    "eval_count": 7,
                    "done_reason": "stop",
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": f"{name} answer"}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 11,
                    "completion_tokens": 7,
                    "prompt_tokens_details": {"cached_tokens": 2},
                },
            },
        )

    return handler


@pytest.mark.parametrize("name", ADAPTERS)
async def test_generate_returns_normalized_text_and_usage(name: str) -> None:
    if name == "fake":
        configure_fake(
            generate=lambda req: ProviderResponse(
                text="fake answer",
                tokens_in=11,
                tokens_out=7,
                tokens_cached=2,
                finish_reason="stop",
            )
        )
    provider = _provider(name, _success_handler(name))
    response = await provider.generate(_chat_request())
    assert response.tokens_in == 11
    assert response.tokens_out == 7
    assert response.finish_reason == "stop"
    if name == "ollama":
        assert response.text == "ollama answer"
        assert response.tokens_cached == 0
    elif name == "fake":
        assert response.text == "fake answer"
        assert response.tokens_cached == 2
    else:
        assert response.text == f"{name} answer"
        assert response.tokens_cached == 2


@pytest.mark.parametrize("name", ADAPTERS)
async def test_capabilities_are_declared(name: str) -> None:
    provider = _provider(name, _success_handler(name))
    assert provider.capabilities.max_context_tokens > 0
    assert isinstance(provider.capabilities.structured_output, bool)
    assert provider.name in ADAPTERS


@pytest.mark.parametrize("name", ADAPTERS)
async def test_rate_limit_and_timeout_are_normalized(name: str) -> None:
    if name == "fake":

        def fake_limited(req: ProviderRequest) -> Any:
            raise RateLimited("limited")

        configure_fake(generate=fake_limited)
        provider = _provider(name, _success_handler(name))
        with pytest.raises(RateLimited):
            await provider.generate(_chat_request())
        return

    def limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "slow down"})

    provider = _provider(name, limited)
    with pytest.raises(RateLimited):
        await provider.generate(_chat_request())

    def expired(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    provider = _provider(name, expired)
    with pytest.raises(Timeout):
        await provider.generate(_chat_request())


@pytest.mark.parametrize("name", ADAPTERS)
async def test_http_errors_map_to_normalized_errors(name: str) -> None:
    if name == "fake":

        def unavailable(req: ProviderRequest) -> Any:
            raise Unavailable("down")

        configure_fake(generate=unavailable)
        with pytest.raises(Unavailable):
            await _provider(name, _success_handler(name)).generate(_chat_request())
        return

    for status, expected in (
        (400, InvalidRequest),
        (401, InvalidRequest),
        (402, QuotaExhausted),
        (404, Unavailable),
        (500, Unavailable),
    ):

        def status_handler(request: httpx.Request, code: int = status) -> httpx.Response:
            return httpx.Response(code, json={})

        with pytest.raises(expected):
            await _provider(name, status_handler).generate(_chat_request())


@pytest.mark.parametrize("name", ADAPTERS)
async def test_content_blocked_is_normalized(name: str) -> None:
    if name == "fake":

        def fake_blocked(req: ProviderRequest) -> Any:
            raise ContentBlocked("blocked")

        configure_fake(generate=fake_blocked)
        with pytest.raises(ContentBlocked):
            await _provider(name, _success_handler(name)).generate(_chat_request())
        return
    if name == "ollama":
        pytest.skip("ollama has no content filter equivalent in this adapter")

    def blocked(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": "", "refusal": "no"},
                        "finish_reason": "content_filter",
                    }
                ]
            },
        )

    with pytest.raises(ContentBlocked):
        await _provider(name, blocked).generate(_chat_request())


@pytest.mark.parametrize("name", ADAPTERS)
async def test_structured_schema_is_sent_when_supported(name: str) -> None:
    if name == "fake":
        pytest.skip("fake provider does not send HTTP payloads")
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _success_handler(name)(request)

    provider = _provider(name, handler)
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    await provider.generate(_chat_request(response_schema=schema))
    assert seen
    if name == "ollama":
        assert seen[0]["format"] == schema
    else:
        assert seen[0]["response_format"]["json_schema"]["schema"] == schema


@pytest.mark.parametrize("name", ["nim", "openrouter"])
async def test_fast_tier_disables_reasoning_for_openai_compatible(name: str) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _success_handler(name)(request)

    provider = _provider(name, handler)
    await provider.generate(_chat_request(reasoning=False))
    assert seen[0]["reasoning"] == {"enabled": False}
    await provider.generate(_chat_request(reasoning=True))
    assert "reasoning" not in seen[1]


@pytest.mark.parametrize("name", ADAPTERS)
async def test_stream_yields_text(name: str) -> None:
    provider = _provider(name, _success_handler(name))
    chunks = [chunk async for chunk in provider.stream(_chat_request())]
    assert "".join(chunk.text for chunk in chunks)


@pytest.mark.parametrize("name", ADAPTERS)
def test_count_tokens_is_positive(name: str) -> None:
    provider = _provider(name, _success_handler(name))
    assert provider.count_tokens("") == 0
    assert provider.count_tokens("some text here") > 0


async def test_openrouter_sends_zero_data_retention_routing() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _success_handler("openrouter")(request)

    provider = OpenRouterProvider(
        api_key="test-key",  # gitleaks:allow (fake test value)
        model="configured-model",
        base_url="http://openrouter.test/api/v1",
        transport=httpx.MockTransport(handler),
    )
    await provider.generate(_chat_request())
    assert seen[0]["provider"] == {"zdr": True, "data_collection": "deny"}


def test_openrouter_free_variant_blocks_real_and_sensitive_data() -> None:
    free = OpenRouterProvider(
        api_key="test-key",  # gitleaks:allow (fake test value)
        model="configured-model:free",
    )
    assert free.is_free_variant is True
    assert free.allows_data("synthetic") is True
    assert free.allows_data("real") is False
    assert free.allows_data("sensitive") is False
    paid = OpenRouterProvider(
        api_key="test-key",  # gitleaks:allow (fake test value)
        model="configured-model",
    )
    assert paid.is_free_variant is False
    assert paid.allows_data("real") is True
    assert paid.allows_data("sensitive") is True


@pytest.mark.parametrize("name", ADAPTERS)
async def test_embed_returns_vectors_or_unsupported_error(name: str) -> None:
    if name == "fake":
        response = await _provider(name, _success_handler(name)).embed(_embed_request())
        assert len(response.vectors) == 2
        assert all(len(vector) == 2 for vector in response.vectors)
        return
    if name == "openrouter":
        with pytest.raises(Unavailable):
            await _provider(name, _success_handler(name)).embed(_embed_request())
        return

    def handler(request: httpx.Request) -> httpx.Response:
        if name == "ollama":
            return httpx.Response(
                200,
                json={"embeddings": [[0.1, 0.2], [0.3, 0.4]], "prompt_eval_count": 5},
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.3, 0.4]},
                    {"index": 0, "embedding": [0.1, 0.2]},
                ],
                "usage": {"prompt_tokens": 5},
            },
        )

    response = await _provider(name, handler).embed(_embed_request())
    assert response.vectors == ((0.1, 0.2), (0.3, 0.4))
    assert response.tokens_in == 5


@pytest.mark.parametrize("name", ["nim", "ollama"])
async def test_embed_errors_are_normalized(name: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={})

    with pytest.raises(RateLimited):
        await _provider(name, handler).embed(_embed_request())


async def test_fake_provider_embed_is_deterministic() -> None:
    provider = FakeProvider()
    first = await provider.embed(_embed_request())
    second = await provider.embed(_embed_request())
    assert first == second
    other = await provider.embed(
        EmbeddingRequest(
            model="configured-model",
            texts=("different", "second"),
            task_type=None,
            dimensions=2,
            timeout_ms=1000,
            metadata={},
        )
    )
    assert first.vectors[0] != other.vectors[0]
