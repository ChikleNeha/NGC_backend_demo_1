"""Normalized LLM types and errors (spec 7.1). No provider SDK types leave the adapters."""

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, ClassVar, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.observability.redaction import redact_secrets


class Role(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1)


@dataclass(frozen=True)
class ProviderRequest:
    """A single provider call after route policy and model resolution."""

    model: str
    system: str | None
    messages: tuple[ChatMessage, ...]
    response_schema: dict[str, Any] | None
    tools: tuple[dict[str, Any], ...] | None
    temperature: float | None
    max_output_tokens: int | None
    timeout_ms: int
    cache_prefix_id: str | None
    metadata: Mapping[str, str] = field(default_factory=dict)
    reasoning: bool = True


@dataclass(frozen=True)
class ProviderResponse:
    text: str
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_cached: int = 0
    finish_reason: str | None = None


@dataclass(frozen=True)
class StreamChunk:
    text: str
    tokens_in: int = 0
    tokens_out: int = 0
    finish_reason: str | None = None


@dataclass(frozen=True)
class EmbeddingRequest:
    model: str
    texts: tuple[str, ...]
    task_type: str | None
    dimensions: int | None
    timeout_ms: int
    metadata: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class EmbeddingResponse:
    vectors: tuple[tuple[float, ...], ...]
    tokens_in: int = 0


@dataclass(frozen=True)
class Capabilities:
    structured_output: bool
    tool_calling: bool
    streaming: bool
    context_caching: bool
    max_context_tokens: int
    free_variant: bool = False


class LLMError(Exception):
    """Base for normalized errors (spec 7.1). Never carries secrets or raw user text."""

    code: ClassVar[str] = "unavailable"

    def __init__(self, message: str = "") -> None:
        # Defense in depth: even a careless message can never carry a provider key.
        super().__init__(redact_secrets(message))


class RateLimited(LLMError):
    code: ClassVar[str] = "rate_limited"


class Timeout(LLMError):
    code: ClassVar[str] = "timeout"


class ContentBlocked(LLMError):
    code: ClassVar[str] = "content_blocked"


class InvalidRequest(LLMError):
    code: ClassVar[str] = "invalid_request"


class Unavailable(LLMError):
    code: ClassVar[str] = "unavailable"


class QuotaExhausted(LLMError):
    code: ClassVar[str] = "quota_exhausted"


class OutputValidationError(LLMError):
    code: ClassVar[str] = "invalid_output"


class BudgetExceeded(LLMError):
    code: ClassVar[str] = "budget_exceeded"


class Degraded(LLMError):
    code: ClassVar[str] = "degraded"


def is_fallback_eligible(error: LLMError) -> bool:
    """Only transient/quota failures may move to the next provider (spec 7.3)."""
    return isinstance(error, Timeout | RateLimited | Unavailable | QuotaExhausted)


@dataclass(frozen=True)
class LLMResponse:
    text: str
    parsed: BaseModel | None
    model: str
    route: str
    prompt_version: str | None
    tokens_in: int
    tokens_out: int
    tokens_cached: int
    latency_ms: int
    provider: str = ""
    degraded: bool = False
    degraded_reason: str | None = None


@dataclass(frozen=True)
class EmbeddingResult:
    vectors: tuple[tuple[float, ...], ...]
    model: str
    tokens_in: int
    latency_ms: int
    provider: str = ""
    degraded: bool = False
    degraded_reason: str | None = None


class Provider(Protocol):
    name: ClassVar[str]
    capabilities: ClassVar[Capabilities]

    async def generate(self, request: ProviderRequest) -> ProviderResponse: ...

    async def embed(self, request: EmbeddingRequest) -> EmbeddingResponse: ...

    def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]: ...

    def count_tokens(self, text: str) -> int: ...

    def allows_data(self, classification: str) -> bool: ...
