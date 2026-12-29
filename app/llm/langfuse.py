"""Optional Langfuse exporter (spec 16.1).

No-op when LANGFUSE_* keys are unset. Exported payloads carry only masked
text (or no text at all for sensitive data), never API keys or raw complaint
text. Any export timeout or error is swallowed so it never blocks a request.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
import structlog

from app.config import Settings
from app.domain.masking import mask_text
from app.observability.redaction import redact_secrets

_logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class GenerationRecord:
    trace_id: str
    generation_id: str
    route: str
    model: str
    provider: str
    prompt_version: str | None
    tokens_in: int
    tokens_out: int
    tokens_cached: int
    cost_estimate: float
    latency_ms: int
    cache_status: str
    outcome: str
    input_text: str | None = None
    output_text: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)


class Exporter(Protocol):
    async def record_generation(self, record: GenerationRecord) -> None: ...


def safe_export_text(text: str | None, *, sensitive: bool = False) -> str | None:
    if text is None or sensitive:
        return None
    return redact_secrets(mask_text(text))


class NoopExporter:
    async def record_generation(self, record: GenerationRecord) -> None:
        return None


class LangfuseExporter:
    def __init__(
        self,
        *,
        host: str,
        public_key: str,
        secret_key: str,
        timeout_ms: int = 1000,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._host = host.rstrip("/")
        self._auth = (public_key, secret_key)
        self._timeout_s = max(0.05, timeout_ms / 1000)
        self._transport = transport

    def build_payload(self, record: GenerationRecord) -> dict[str, Any]:
        body: dict[str, Any] = {
            "traceId": record.trace_id,
            "id": record.generation_id,
            "name": record.route,
            "model": record.model,
            "startTime": record.latency_ms,
            "metadata": {
                "route": record.route,
                "model": record.model,
                "provider": record.provider,
                "prompt_version": record.prompt_version,
                "tokens_in": record.tokens_in,
                "tokens_out": record.tokens_out,
                "tokens_cached": record.tokens_cached,
                "cost_estimate": record.cost_estimate,
                "latency_ms": record.latency_ms,
                "cache_status": record.cache_status,
                "outcome": record.outcome,
                **record.metadata,
            },
            "usage": {
                "input": record.tokens_in,
                "output": record.tokens_out,
                "total": record.tokens_in + record.tokens_out,
                "unit": "TOKENS",
            },
        }
        if record.input_text is not None:
            body["input"] = record.input_text
        if record.output_text is not None:
            body["output"] = record.output_text
        return body

    async def record_generation(self, record: GenerationRecord) -> None:
        payload = {
            "batch": [
                {
                    "id": record.generation_id,
                    "type": "generation-create",
                    "timestamp": None,
                    "body": self.build_payload(record),
                }
            ]
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_s, transport=self._transport
            ) as client:
                await asyncio.wait_for(
                    client.post(
                        f"{self._host}/api/public/ingestion",
                        auth=self._auth,
                        json=payload,
                    ),
                    timeout=self._timeout_s,
                )
        except Exception:
            _logger.debug("llm.langfuse_export_failed")


def build_exporter(settings: Settings) -> Exporter:
    host = getattr(settings, "langfuse_host", None)
    public_key = getattr(settings, "langfuse_public_key", None)
    secret = getattr(settings, "langfuse_secret_key", None)
    if not (host and public_key and secret):
        return NoopExporter()
    secret_value = secret.get_secret_value() if hasattr(secret, "get_secret_value") else str(secret)
    return LangfuseExporter(
        host=str(host),
        public_key=str(public_key),
        secret_key=secret_value,
        timeout_ms=int(getattr(settings, "langfuse_timeout_ms", 1000)),
    )
