"""LLM gateway facade. Call only `complete(route=...)` and `embed(route="embed")`."""

from app.llm.breaker import (
    BreakerConfig,
    CircuitBreaker,
    default_breaker,
    reset_breaker_memory,
)
from app.llm.budgets import (
    BudgetDecision,
    BudgetManager,
    BudgetStatus,
    default_budgets,
    reset_budget_memory,
)
from app.llm.degraded import (
    DegradedSignal,
    DegradedStore,
    default_degraded,
    reset_degraded_memory,
)
from app.llm.gateway import complete, embed
from app.llm.langfuse import Exporter, GenerationRecord, LangfuseExporter, NoopExporter
from app.llm.types import (
    BudgetExceeded,
    ChatMessage,
    ContentBlocked,
    Degraded,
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
    "BreakerConfig",
    "BudgetDecision",
    "BudgetExceeded",
    "BudgetManager",
    "BudgetStatus",
    "ChatMessage",
    "CircuitBreaker",
    "ContentBlocked",
    "Degraded",
    "DegradedSignal",
    "DegradedStore",
    "EmbeddingResult",
    "Exporter",
    "GenerationRecord",
    "InvalidRequest",
    "LLMError",
    "LLMResponse",
    "LangfuseExporter",
    "NoopExporter",
    "OutputValidationError",
    "ProviderRequest",
    "ProviderResponse",
    "QuotaExhausted",
    "RateLimited",
    "Timeout",
    "Unavailable",
    "complete",
    "default_breaker",
    "default_budgets",
    "default_degraded",
    "embed",
    "reset_breaker_memory",
    "reset_budget_memory",
    "reset_degraded_memory",
]
