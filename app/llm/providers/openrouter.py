"""OpenRouter adapter (OpenAI-compatible chat; no embeddings)."""

from typing import ClassVar

import httpx

from app.llm.providers.openai_compat import OpenAICompatibleProvider
from app.llm.types import EmbeddingRequest, EmbeddingResponse, Unavailable


class OpenRouterProvider(OpenAICompatibleProvider):
    name: ClassVar[str] = "openrouter"
    default_base_url: ClassVar[str] = "https://openrouter.ai/api/v1"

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
        raise Unavailable("openrouter does not provide embeddings")
