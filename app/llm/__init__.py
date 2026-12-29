"""LLM gateway facade. Call only `complete(route=...)` and `embed(route="embed")`."""

from app.llm.gateway import complete, embed
from app.llm.types import (
    ChatMessage,
    ContentBlocked,
    EmbeddingResult,
    InvalidRequest,
    LLMError,
    LLMResponse,
    OutputValidationError,
    ProviderRequest,
    ProviderResponse,
    QuotaExhausted,
    RateLimited,
    Timeout,
    Unavailable,
)

__all__ = [
    "ChatMessage",
    "ContentBlocked",
    "EmbeddingResult",
    "InvalidRequest",
    "LLMError",
    "LLMResponse",
    "OutputValidationError",
    "ProviderRequest",
    "ProviderResponse",
    "QuotaExhausted",
    "RateLimited",
    "Timeout",
    "Unavailable",
    "complete",
    "embed",
]
