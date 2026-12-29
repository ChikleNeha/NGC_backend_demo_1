"""OpenAI-compatible chat adapter shared internally by NIM and OpenRouter."""

from typing import Any, ClassVar

import httpx

from app.llm.providers.base import BaseProvider, as_int, post_json
from app.llm.types import (
    Capabilities,
    ContentBlocked,
    ProviderRequest,
    ProviderResponse,
    Unavailable,
)


class OpenAICompatibleProvider(BaseProvider):
    """Not instantiated directly; subclasses set name, endpoint and headers."""

    capabilities: ClassVar[Capabilities] = Capabilities(
        structured_output=True,
        tool_calling=True,
        streaming=False,
        context_caching=False,
        max_context_tokens=128_000,
    )
    default_base_url: ClassVar[str] = ""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._base_url = (base_url or self.default_base_url).rstrip("/")
        self._transport = transport

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}

    def build_chat_payload(self, request: ProviderRequest) -> dict[str, object]:
        messages: list[dict[str, str]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        messages.extend(
            {"role": message.role, "content": message.content} for message in request.messages
        )
        payload: dict[str, object] = {"model": request.model, "messages": messages}
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.max_output_tokens is not None:
            payload["max_tokens"] = request.max_output_tokens
        if request.response_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "response",
                    "strict": True,
                    "schema": request.response_schema,
                },
            }
        if request.tools:
            payload["tools"] = list(request.tools)
        if not request.reasoning:
            payload["reasoning"] = {"enabled": False}
        payload.update(self.extra_payload(request))
        return payload

    def extra_payload(self, request: ProviderRequest) -> dict[str, object]:
        """Provider-specific routing/options merged into the chat payload."""
        return {}

    async def generate(self, request: ProviderRequest) -> ProviderResponse:
        data = await post_json(
            provider=self.name,
            url=f"{self._base_url}/chat/completions",
            headers=self.headers(),
            payload=self.build_chat_payload(request),
            timeout_ms=request.timeout_ms,
            transport=self._transport,
        )
        return self.parse_chat_response(data)

    def parse_chat_response(self, data: dict[str, Any]) -> ProviderResponse:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise Unavailable(f"{self.name} returned no choices")
        choice = choices[0]
        message = choice.get("message")
        if not isinstance(message, dict):
            raise Unavailable(f"{self.name} returned no message")
        finish_reason = choice.get("finish_reason")
        if finish_reason == "content_filter" or message.get("refusal"):
            raise ContentBlocked(f"{self.name} blocked the content")
        content = message.get("content")
        if not isinstance(content, str):
            raise Unavailable(f"{self.name} returned no text")
        usage = data.get("usage")
        usage_dict = usage if isinstance(usage, dict) else {}
        details = usage_dict.get("prompt_tokens_details")
        cached = details.get("cached_tokens") if isinstance(details, dict) else None
        if cached is None:
            cached = usage_dict.get("cached_tokens")
        return ProviderResponse(
            text=content,
            tokens_in=as_int(usage_dict.get("prompt_tokens")),
            tokens_out=as_int(usage_dict.get("completion_tokens")),
            tokens_cached=as_int(cached),
            finish_reason=finish_reason if isinstance(finish_reason, str) else None,
        )
