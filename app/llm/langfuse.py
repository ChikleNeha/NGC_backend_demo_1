"""Optional Langfuse exporter (spec 16.1).

No-op when LANGFUSE_* keys are unset. Exported payloads carry only masked
text (or no text at all for sensitive data), never API keys or raw complaint
text. Any export timeout or error is swallowed so it never blocks a request.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
import structlog

from app.config import Settings
from app.domain.masking import mask_text
from app.observability.redaction import redact_secrets

_logger = structlog.get_logger(__name__)
_PROJECT_IDS: dict[tuple[str, str], str] = {}
_PENDING_EXPORTS: set[asyncio.Task[None]] = set()


async def flush_langfuse(timeout_s: float = 10.0) -> None:
    """Wait for background export tasks; used by live checks and graceful shutdown."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while _PENDING_EXPORTS:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        await asyncio.wait(list(_PENDING_EXPORTS), timeout=remaining)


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


def _otlp_id(value: str, length: int) -> str:
    compact = value.replace("-", "").lower()
    if len(compact) >= length and all(char in "0123456789abcdef" for char in compact):
        return compact[:length]
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def _string_attribute(key: str, value: object) -> dict[str, Any]:
    return {"key": key, "value": {"stringValue": str(value)}}


class LangfuseExporter:
    def __init__(
        self,
        *,
        host: str,
        public_key: str,
        secret_key: str,
        project_id: str | None = None,
        timeout_ms: int = 1000,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._host = host.rstrip("/")
        self._public_key = public_key
        self._secret_key = secret_key
        self._project_id = project_id
        self._timeout_s = max(0.05, timeout_ms / 1000)
        self._transport = transport

    def build_payload(self, record: GenerationRecord) -> dict[str, Any]:
        end_ns = time.time_ns()
        start_ns = max(0, end_ns - record.latency_ms * 1_000_000)
        attributes = [
            _string_attribute("langfuse.trace.name", record.route),
            _string_attribute("langfuse.observation.type", "generation"),
            _string_attribute("langfuse.observation.model.name", record.model),
            _string_attribute(
                "langfuse.observation.usage_details",
                json.dumps(
                    {
                        "input": record.tokens_in,
                        "output": record.tokens_out,
                        "total": record.tokens_in + record.tokens_out,
                    },
                    separators=(",", ":"),
                ),
            ),
            _string_attribute(
                "langfuse.observation.cost_details",
                json.dumps({"total": record.cost_estimate}, separators=(",", ":")),
            ),
        ]
        metadata = {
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
        }
        attributes.extend(
            _string_attribute(f"langfuse.observation.metadata.{key}", value)
            for key, value in metadata.items()
            if value is not None
        )
        if record.input_text is not None:
            attributes.append(_string_attribute("langfuse.observation.input", record.input_text))
        if record.output_text is not None:
            attributes.append(_string_attribute("langfuse.observation.output", record.output_text))

        span = {
            "traceId": _otlp_id(record.trace_id, 32),
            "spanId": _otlp_id(record.generation_id, 16),
            "name": record.route,
            "startTimeUnixNano": str(start_ns),
            "endTimeUnixNano": str(end_ns),
            "attributes": attributes,
        }
        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            _string_attribute("service.name", "constellation-civic"),
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "constellation-civic.llm"},
                            "spans": [span],
                        }
                    ],
                }
            ]
        }

    async def _resolve_project_id(self, client: httpx.AsyncClient) -> str | None:
        if self._project_id:
            return self._project_id
        cache_key = (self._host, self._public_key)
        cached = _PROJECT_IDS.get(cache_key)
        if cached:
            self._project_id = cached
            return cached
        response = await client.get(
            f"{self._host}/api/public/projects",
            headers={"Authorization": f"Bearer {self._secret_key}"},
        )
        response.raise_for_status()
        projects = response.json().get("data") or []
        if not projects or not projects[0].get("id"):
            return None
        self._project_id = str(projects[0]["id"])
        _PROJECT_IDS[cache_key] = self._project_id
        return self._project_id

    async def _send(self, record: GenerationRecord) -> None:
        async with httpx.AsyncClient(timeout=self._timeout_s, transport=self._transport) as client:
            project_id = await self._resolve_project_id(client)
            if not project_id:
                return
            response = await client.post(
                f"{self._host}/api/public/otel/v1/traces",
                headers={
                    "Authorization": f"Bearer {self._secret_key}",
                    "langfuse-project-id": project_id,
                    "x-langfuse-ingestion-version": "4",
                },
                json=self.build_payload(record),
            )
            response.raise_for_status()

    async def _export(self, record: GenerationRecord) -> None:
        try:
            await asyncio.wait_for(self._send(record), timeout=self._timeout_s)
        except httpx.HTTPStatusError as exc:
            _logger.warning("llm.langfuse_export_failed", status_code=exc.response.status_code)
        except Exception:
            _logger.warning("llm.langfuse_export_failed")

    async def record_generation(self, record: GenerationRecord) -> None:
        # Network export runs off the request path. The task is bounded by the
        # exporter timeout and keeps a strong reference until it finishes.
        task = asyncio.create_task(self._export(record))
        _PENDING_EXPORTS.add(task)
        task.add_done_callback(_PENDING_EXPORTS.discard)


def build_exporter(settings: Settings) -> Exporter:
    host = getattr(settings, "langfuse_host", None)
    public_key = getattr(settings, "langfuse_public_key", None)
    secret = getattr(settings, "langfuse_secret_key", None)
    if not (host and public_key and secret):
        return NoopExporter()
    secret_value = secret.get_secret_value() if hasattr(secret, "get_secret_value") else str(secret)
    project_id = getattr(settings, "langfuse_project_id", None)
    return LangfuseExporter(
        host=str(host),
        public_key=str(public_key),
        secret_key=secret_value,
        project_id=str(project_id) if project_id else None,
        timeout_ms=int(getattr(settings, "langfuse_timeout_ms", 10_000)),
    )
