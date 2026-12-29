"""Deterministic FakeProvider for tests and load tests (spec 7.1). No network, no model."""

import hashlib
import inspect
import math
import struct
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import ClassVar

from app.llm.types import (
    Capabilities,
    EmbeddingRequest,
    EmbeddingResponse,
    ProviderRequest,
    ProviderResponse,
    StreamChunk,
)

FakeGenerate = Callable[[ProviderRequest], ProviderResponse | Awaitable[ProviderResponse]]
FakeEmbed = Callable[[EmbeddingRequest], EmbeddingResponse | Awaitable[EmbeddingResponse]]
FAKE_MODEL = "fake"
DEFAULT_EMBED_DIM = 16

_generate_handler: FakeGenerate | None = None
_embed_handler: FakeEmbed | None = None


def configure_fake(*, generate: FakeGenerate | None = None, embed: FakeEmbed | None = None) -> None:
    """Install deterministic handlers; a handler set to None uses the default."""
    global _generate_handler, _embed_handler
    _generate_handler = generate
    _embed_handler = embed


def reset_fake() -> None:
    configure_fake()


def _default_generate(request: ProviderRequest) -> ProviderResponse:
    last = request.messages[-1].content if request.messages else ""
    text = f"fake:{last}"
    return ProviderResponse(
        text=text,
        tokens_in=len(text) // 4 + 1,
        tokens_out=max(1, len(text) // 4),
        finish_reason="stop",
    )


def _pseudo_vector(text: str, model: str, dimensions: int) -> tuple[float, ...]:
    seed = f"{model}:{dimensions}:{text}".encode()
    values: list[float] = []
    counter = 0
    while len(values) < dimensions:
        digest = hashlib.sha256(seed + struct.pack(">I", counter)).digest()
        for offset in range(0, len(digest), 4):
            if len(values) == dimensions:
                break
            integer = struct.unpack(">I", digest[offset : offset + 4])[0]
            values.append((integer / 0xFFFFFFFF) * 2.0 - 1.0)
        counter += 1
    norm = math.sqrt(sum(value * value for value in values)) or 1.0
    return tuple(value / norm for value in values)


def _default_embed(request: EmbeddingRequest) -> EmbeddingResponse:
    dimensions = request.dimensions or DEFAULT_EMBED_DIM
    vectors = tuple(_pseudo_vector(text, request.model, dimensions) for text in request.texts)
    tokens_in = sum(max(1, len(text) // 4) for text in request.texts)
    return EmbeddingResponse(vectors=vectors, tokens_in=tokens_in)


class FakeProvider:
    name: ClassVar[str] = "fake"
    capabilities: ClassVar[Capabilities] = Capabilities(
        structured_output=True,
        tool_calling=True,
        streaming=True,
        context_caching=True,
        max_context_tokens=1_000_000,
    )

    async def generate(self, request: ProviderRequest) -> ProviderResponse:
        handler = _generate_handler or _default_generate
        result = handler(request)
        if inspect.isawaitable(result):
            return await result
        return result

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        handler = _embed_handler or _default_embed
        result = handler(request)
        if inspect.isawaitable(result):
            return await result
        return result

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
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
