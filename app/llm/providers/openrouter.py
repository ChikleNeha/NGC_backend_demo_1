"""OpenRouter adapter (OpenAI-compatible chat; no embeddings)."""

from typing import ClassVar

import httpx

from app.llm.providers.openai_compat import OpenAICompatibleProvider
from app.llm.types import EmbeddingRequest, EmbeddingResponse, ProviderRequest, Unavailable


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
        zero_data_retention: bool = True,
    ) -> None:
        super().__init__(api_key=api_key, model=model, base_url=base_url, transport=transport)
        self._zero_data_retention = zero_data_retention
        self.is_free_variant = model.endswith(":free")

    def extra_payload(self, request: ProviderRequest) -> dict[str, object]:
        if not self._zero_data_retention:
            return {}
        # OpenRouter provider routing: only route to ZDR providers and deny data collection.
        return {"provider": {"zdr": True, "data_collection": "deny"}}

    def allows_data(self, classification: str) -> bool:
        # Free variants may only see synthetic/test traffic, never real or sensitive text.
        return not (self.is_free_variant and classification in {"real", "sensitive"})

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse:
        raise Unavailable("openrouter does not provide embeddings")
