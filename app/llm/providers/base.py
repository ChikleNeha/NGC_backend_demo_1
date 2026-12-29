"""Shared provider helpers: capability defaults, streaming fallback and HTTP error mapping."""

from collections.abc import AsyncIterator
from typing import ClassVar

import httpx

from app.llm.types import (
    Capabilities,
    EmbeddingRequest,
    EmbeddingResponse,
    InvalidRequest,
    ProviderRequest,
    ProviderResponse,
    QuotaExhausted,
    RateLimited,
    StreamChunk,
    Timeout,
    Unavailable,
)


class BaseProvider:
    name: ClassVar[str] = "base"
    capabilities: ClassVar[Capabilities] = Capabilities(
        structured_output=False,
        tool_calling=False,
        streaming=False,
        context_caching=False,
        max_context_tokens=0,
    )

    async def generate(self, request: ProviderRequest) -> ProviderResponse:
        raise NotImplementedError

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        raise Unavailable(f"{self.name} does not support embeddings")

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        """Fallback stream: one chunk. Adapters enable real SSE when that route needs it."""
        response = await self.generate(request)
        yield StreamChunk(
            text=response.text,
            tokens_in=response.tokens_in,
            tokens_out=response.tokens_out,
            finish_reason=response.finish_reason,
        )

    def count_tokens(self, text: str) -> int:
        if not text:
            return 0
        return max(1, len(text) // 4)

    def allows_data(self, classification: str) -> bool:
        return True


def _response_detail(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    for key in ("detail", "message"):
        value = data.get(key)
        if isinstance(value, str):
            return value[:300]
    error = data.get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return str(error["message"])[:300]
    return ""


def map_http_error(status_code: int, provider: str, detail: str = "") -> Exception:
    """Map provider HTTP status to a normalized error without echoing response bodies."""
    if status_code == 429:
        return RateLimited(f"{provider} rate limited the request")
    if status_code == 402:
        return QuotaExhausted(f"{provider} quota exhausted")
    lowered = detail.lower()
    if status_code in (400, 422) and (
        "degraded" in lowered or "function cannot be invoked" in lowered
    ):
        return Unavailable(f"{provider} model is degraded or unavailable")
    if status_code in (400, 401, 403, 422):
        return InvalidRequest(f"{provider} rejected the request")
    if status_code == 404:
        return Unavailable(f"{provider} model or endpoint unavailable")
    if status_code >= 500:
        return Unavailable(f"{provider} is unavailable")
    return InvalidRequest(f"{provider} returned status {status_code}")


async def post_json(
    *,
    provider: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, object],
    timeout_ms: int,
    transport: httpx.AsyncBaseTransport | None,
) -> dict[str, object]:
    timeout = httpx.Timeout(timeout_ms / 1000)
    try:
        async with httpx.AsyncClient(transport=transport, timeout=timeout) as client:
            response = await client.post(url, headers=headers, json=payload)
    except httpx.TimeoutException:
        raise Timeout(f"{provider} timed out") from None
    except httpx.HTTPError:
        raise Unavailable(f"{provider} is unreachable") from None
    if response.status_code >= 400:
        raise map_http_error(response.status_code, provider, _response_detail(response))
    try:
        data = response.json()
    except ValueError:
        raise Unavailable(f"{provider} returned an unreadable response") from None
    if not isinstance(data, dict):
        raise Unavailable(f"{provider} returned an unexpected response")
    return data


def as_int(value: object) -> int:
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value))
    return 0
