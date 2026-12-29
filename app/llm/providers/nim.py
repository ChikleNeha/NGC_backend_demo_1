"""NVIDIA NIM adapter (OpenAI-compatible chat and embeddings)."""

from typing import Any, ClassVar

import httpx

from app.llm.providers.base import as_int, post_json
from app.llm.providers.openai_compat import OpenAICompatibleProvider
from app.llm.types import EmbeddingRequest, EmbeddingResponse, Unavailable


class NimProvider(OpenAICompatibleProvider):
    name: ClassVar[str] = "nim"
    default_base_url: ClassVar[str] = "https://integrate.api.nvidia.com/v1"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(api_key=api_key, model=model, base_url=base_url, transport=transport)

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        payload: dict[str, object] = {"model": request.model, "input": list(request.texts)}
        if request.task_type:
            payload["input_type"] = request.task_type
        if request.dimensions:
            payload["dimensions"] = request.dimensions
        data = await post_json(
            provider=self.name,
            url=f"{self._base_url}/embeddings",
            headers=self.headers(),
            payload=payload,
            timeout_ms=request.timeout_ms,
            transport=self._transport,
        )
        return self.parse_embedding_response(data, expected=len(request.texts))

    def parse_embedding_response(self, data: dict[str, Any], *, expected: int) -> EmbeddingResponse:
        items = data.get("data")
        if not isinstance(items, list) or len(items) != expected:
            raise Unavailable("nim returned an unexpected embedding count")
        ordered = sorted(
            (item for item in items if isinstance(item, dict)),
            key=lambda item: as_int(item.get("index")),
        )
        vectors: list[tuple[float, ...]] = []
        for item in ordered:
            embedding = item.get("embedding")
            if not isinstance(embedding, list) or not embedding:
                raise Unavailable("nim returned an invalid embedding")
            vector = tuple(float(value) for value in embedding if isinstance(value, int | float))
            if len(vector) != len(embedding):
                raise Unavailable("nim returned a non-numeric embedding value")
            vectors.append(vector)
        if len(vectors) != expected:
            raise Unavailable("nim returned an unexpected embedding count")
        usage = data.get("usage")
        usage_dict = usage if isinstance(usage, dict) else {}
        return EmbeddingResponse(
            vectors=tuple(vectors),
            tokens_in=as_int(usage_dict.get("prompt_tokens")),
        )
