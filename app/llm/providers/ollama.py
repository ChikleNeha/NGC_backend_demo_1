"""Ollama adapter (chat and embed APIs)."""

from typing import Any, ClassVar

import httpx

from app.llm.providers.base import BaseProvider, as_int, post_json
from app.llm.types import (
    Capabilities,
    EmbeddingRequest,
    EmbeddingResponse,
    ProviderRequest,
    ProviderResponse,
    Unavailable,
)


class OllamaProvider(BaseProvider):
    name: ClassVar[str] = "ollama"
    capabilities: ClassVar[Capabilities] = Capabilities(
        structured_output=True,
        tool_calling=False,
        streaming=False,
        context_caching=False,
        max_context_tokens=32_000,
    )
    default_base_url: ClassVar[str] = "http://localhost:11434"

    def __init__(
        self,
        *,
        model: str,
        base_url: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._model = model
        self._base_url = (base_url or self.default_base_url).rstrip("/")
        self._transport = transport

    def build_chat_payload(self, request: ProviderRequest) -> dict[str, object]:
        messages: list[dict[str, str]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        messages.extend(
            {"role": message.role, "content": message.content} for message in request.messages
        )
        options: dict[str, object] = {}
        if request.temperature is not None:
            options["temperature"] = request.temperature
        if request.max_output_tokens is not None:
            options["num_predict"] = request.max_output_tokens
        payload: dict[str, object] = {
            "model": request.model,
            "messages": messages,
            "stream": False,
        }
        if options:
            payload["options"] = options
        if request.response_schema is not None:
            payload["format"] = request.response_schema
        return payload

    async def generate(self, request: ProviderRequest) -> ProviderResponse:
        data = await post_json(
            provider=self.name,
            url=f"{self._base_url}/api/chat",
            headers={"Content-Type": "application/json"},
            payload=self.build_chat_payload(request),
            timeout_ms=request.timeout_ms,
            transport=self._transport,
        )
        return self.parse_chat_response(data)

    def parse_chat_response(self, data: dict[str, Any]) -> ProviderResponse:
        message = data.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), str):
            raise Unavailable("ollama returned no message")
        return ProviderResponse(
            text=message["content"],
            tokens_in=as_int(data.get("prompt_eval_count")),
            tokens_out=as_int(data.get("eval_count")),
            tokens_cached=0,
            finish_reason=data.get("done_reason")
            if isinstance(data.get("done_reason"), str)
            else None,
        )

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        payload: dict[str, object] = {"model": request.model, "input": list(request.texts)}
        if request.dimensions:
            payload["dimensions"] = request.dimensions
        data = await post_json(
            provider=self.name,
            url=f"{self._base_url}/api/embed",
            headers={"Content-Type": "application/json"},
            payload=payload,
            timeout_ms=request.timeout_ms,
            transport=self._transport,
        )
        return self.parse_embedding_response(data, expected=len(request.texts))

    def parse_embedding_response(self, data: dict[str, Any], *, expected: int) -> EmbeddingResponse:
        raw = data.get("embeddings")
        if not isinstance(raw, list) or len(raw) != expected:
            raise Unavailable("ollama returned an unexpected embedding count")
        vectors: list[tuple[float, ...]] = []
        for embedding in raw:
            if not isinstance(embedding, list) or not embedding:
                raise Unavailable("ollama returned an invalid embedding")
            vector = tuple(float(value) for value in embedding if isinstance(value, int | float))
            if len(vector) != len(embedding):
                raise Unavailable("ollama returned a non-numeric embedding value")
            vectors.append(vector)
        return EmbeddingResponse(
            vectors=tuple(vectors),
            tokens_in=as_int(data.get("prompt_eval_count")),
        )
