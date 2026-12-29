"""Provider registry. Only this package knows provider-specific details."""

import httpx

from app.config import Settings
from app.llm.providers.base import BaseProvider
from app.llm.providers.fake import FakeProvider
from app.llm.providers.nim import NimProvider
from app.llm.providers.ollama import OllamaProvider
from app.llm.providers.openrouter import OpenRouterProvider
from app.llm.types import InvalidRequest, Provider, Unavailable


def build_provider(
    name: str,
    settings: Settings,
    *,
    model: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Provider:
    if name == "fake":
        return FakeProvider()
    if name == "nim":
        if settings.nim_api_key is None:
            raise Unavailable("nim api key is not configured")
        return NimProvider(
            api_key=settings.nim_api_key.get_secret_value(),
            model=model,
            base_url=settings.nim_base_url,
            transport=transport,
        )
    if name == "openrouter":
        if settings.openrouter_api_key is None:
            raise Unavailable("openrouter api key is not configured")
        return OpenRouterProvider(
            api_key=settings.openrouter_api_key.get_secret_value(),
            model=model,
            base_url=None,
            transport=transport,
            zero_data_retention=bool(getattr(settings, "openrouter_zdr", True)),
        )
    if name == "ollama":
        return OllamaProvider(model=model, base_url=settings.ollama_base_url, transport=transport)
    raise InvalidRequest(f"unknown provider: {name}")


__all__ = [
    "BaseProvider",
    "FakeProvider",
    "NimProvider",
    "OllamaProvider",
    "OpenRouterProvider",
    "build_provider",
]
