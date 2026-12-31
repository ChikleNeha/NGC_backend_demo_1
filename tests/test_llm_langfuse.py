import asyncio
import json
import time
from typing import Any, cast

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import app.llm as llm
from app.config import Environment, Settings
from app.db.models.llm import LLMUsage
from app.llm.langfuse import (
    GenerationRecord,
    LangfuseExporter,
    NoopExporter,
    build_exporter,
    flush_langfuse,
    safe_export_text,
)
from app.llm.providers.fake import configure_fake, reset_fake
from app.llm.types import ChatMessage, ProviderResponse


class FakeSession:
    def __init__(self) -> None:
        self.rows: list[LLMUsage] = []

    def add(self, row: LLMUsage) -> None:
        self.rows.append(row)

    async def flush(self) -> None:
        return None


class RecordingExporter:
    def __init__(self) -> None:
        self.records: list[GenerationRecord] = []

    async def record_generation(self, record: GenerationRecord) -> None:
        self.records.append(record)


class FailingExporter:
    async def record_generation(self, record: GenerationRecord) -> None:
        raise RuntimeError("langfuse down")


class SlowExporter:
    async def record_generation(self, record: GenerationRecord) -> None:
        await asyncio.sleep(2)


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "env": Environment.LOCAL,
        "llm_provider_order": ["fake"],
        "langfuse_timeout_ms": 50,
    }
    values.update(overrides)
    return Settings.model_construct(**cast(Any, values))


def span_attributes(payload: dict[str, Any]) -> dict[str, str]:
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    return {
        attribute["key"]: attribute["value"]["stringValue"] for attribute in spans[0]["attributes"]
    }


def message(text: str) -> list[ChatMessage]:
    return [ChatMessage(role="user", content=text)]


@pytest.fixture(autouse=True)
def _reset() -> Any:
    reset_fake()
    llm.reset_breaker_memory()
    llm.reset_budget_memory()
    llm.reset_degraded_memory()
    yield
    reset_fake()
    llm.reset_breaker_memory()
    llm.reset_budget_memory()
    llm.reset_degraded_memory()


def test_noop_exporter_when_langfuse_keys_are_unset() -> None:
    assert isinstance(build_exporter(make_settings()), NoopExporter)
    assert isinstance(
        build_exporter(make_settings(langfuse_host="http://langfuse.test")), NoopExporter
    )


async def test_exporter_receives_masked_text_and_fields() -> None:
    raw_input = "my email is asha@example.com and phone 9876543210"
    raw_output = "contact asha@example.com on 9876543210"
    configure_fake(
        generate=lambda req: ProviderResponse(
            text=raw_output, tokens_in=12, tokens_out=4, tokens_cached=1
        )
    )
    exporter = RecordingExporter()
    fake = FakeSession()
    response = await llm.complete(
        route="intent",
        messages=message(raw_input),
        system="be brief",
        prompt_version="v1",
        trace_id="trace-1",
        actor_id="actor-1",
        actor_role="citizen",
        data_classification="real",
        db=cast(AsyncSession, fake),
        settings=make_settings(),
        exporter=exporter,
    )
    assert response.text == raw_output
    assert len(exporter.records) == 1
    record = exporter.records[0]
    assert record.trace_id == "trace-1"
    assert record.route == "intent"
    assert record.model == "fake"
    assert record.provider == "fake"
    assert record.prompt_version == "v1"
    assert record.tokens_in == 12
    assert record.tokens_out == 4
    assert record.tokens_cached == 1
    assert record.cost_estimate == 0.0
    assert record.latency_ms >= 0
    assert record.cache_status == "miss"
    assert record.input_text is not None
    assert record.output_text is not None
    assert "asha@example.com" not in record.input_text
    assert "9876543210" not in record.input_text
    assert "asha@example.com" not in record.output_text
    assert "9876543210" not in record.output_text
    assert "[EMAIL]" in record.input_text
    assert "[PHONE]" in record.output_text


async def test_sensitive_data_is_never_exported() -> None:
    secret_text = "sealed complaint about asha@example.com 9876543210"
    configure_fake(generate=lambda req: ProviderResponse(text=secret_text))
    exporter = RecordingExporter()
    await llm.complete(
        route="intent",
        messages=message(secret_text),
        actor_id="actor-1",
        actor_role="citizen",
        data_classification="sensitive",
        db=cast(AsyncSession, FakeSession()),
        settings=make_settings(),
        exporter=exporter,
    )
    record = exporter.records[0]
    assert record.input_text is None
    assert record.output_text is None
    langfuse = LangfuseExporter(
        host="http://langfuse.test",
        public_key="pk-test",
        secret_key="sk-test",
    )
    payload = json.dumps(langfuse.build_payload(record))
    assert "sealed complaint" not in payload
    assert "asha@example.com" not in payload


async def test_langfuse_payload_scan_contains_no_pii_or_secrets() -> None:
    exporter = LangfuseExporter(
        host="http://langfuse.test",
        public_key="pk-test",
        secret_key="sk-secret-value",
        timeout_ms=500,
    )
    record = GenerationRecord(
        trace_id="trace-2",
        generation_id="gen-1",
        route="understand",
        model="configured-model",
        provider="nim",
        prompt_version="v2",
        tokens_in=10,
        tokens_out=5,
        tokens_cached=0,
        cost_estimate=0.0,
        latency_ms=120,
        cache_status="miss",
        outcome="ok",
        input_text=safe_export_text("email a@b.com phone 9876543210"),
        output_text=safe_export_text("contact 9876543210"),
    )
    payload = json.dumps(exporter.build_payload(record))
    assert "a@b.com" not in payload
    assert "9876543210" not in payload
    assert "sk-secret-value" not in payload
    body = exporter.build_payload(record)
    attributes = span_attributes(body)
    assert attributes["langfuse.observation.metadata.route"] == "understand"
    assert attributes["langfuse.observation.metadata.model"] == "configured-model"
    assert attributes["langfuse.observation.metadata.prompt_version"] == "v2"
    assert attributes["langfuse.observation.metadata.cost_estimate"] == "0.0"
    assert attributes["langfuse.observation.metadata.cache_status"] == "miss"
    usage = json.loads(attributes["langfuse.observation.usage_details"])
    assert usage == {"input": 10, "output": 5, "total": 15}


async def test_exporter_failure_or_timeout_never_fails_completion() -> None:
    configure_fake(generate=lambda req: ProviderResponse(text="ok", tokens_in=1, tokens_out=1))
    settings = make_settings(langfuse_timeout_ms=50)
    started = time.perf_counter()
    response = await llm.complete(
        route="intent",
        messages=message("hi"),
        actor_id="actor-1",
        actor_role="citizen",
        db=cast(AsyncSession, FakeSession()),
        settings=settings,
        exporter=SlowExporter(),
    )
    assert response.text == "ok"
    assert time.perf_counter() - started < 0.5
    response = await llm.complete(
        route="intent",
        messages=message("hi"),
        actor_id="actor-1",
        actor_role="citizen",
        db=cast(AsyncSession, FakeSession()),
        settings=settings,
        exporter=FailingExporter(),
    )
    assert response.text == "ok"


async def test_langfuse_http_exporter_posts_otlp_span() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/public/projects":
            assert request.headers["authorization"] == "Bearer sk-test"
            return httpx.Response(200, json={"data": [{"id": "project-1"}]})
        return httpx.Response(200, json={"partialSuccess": {}})

    exporter = LangfuseExporter(
        host="http://langfuse.test",
        public_key="pk-test",
        secret_key="sk-test",
        timeout_ms=500,
        transport=httpx.MockTransport(handler),
    )
    record = GenerationRecord(
        trace_id="a" * 32,
        generation_id="12345678-1234-5678-1234-567812345678",
        route="intent",
        model="configured-model",
        provider="nim",
        prompt_version="v1",
        tokens_in=3,
        tokens_out=2,
        tokens_cached=0,
        cost_estimate=0.0,
        latency_ms=42,
        cache_status="miss",
        outcome="ok",
        input_text="masked",
        output_text="ok",
    )
    await exporter.record_generation(record)
    await flush_langfuse(timeout_s=2)

    assert [request.url.path for request in seen] == [
        "/api/public/projects",
        "/api/public/otel/v1/traces",
    ]
    post = seen[1]
    assert post.headers["authorization"] == "Bearer sk-test"
    assert post.headers["langfuse-project-id"] == "project-1"
    assert post.headers["x-langfuse-ingestion-version"] == "4"
    payload = json.loads(post.content)
    span = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    assert span["traceId"] == "a" * 32
    assert span["spanId"] == "1234567812345678"
    assert int(span["endTimeUnixNano"]) - int(span["startTimeUnixNano"]) == 42_000_000
    attributes = span_attributes(payload)
    assert attributes["langfuse.observation.type"] == "generation"
    assert attributes["langfuse.observation.model.name"] == "configured-model"
    assert attributes["langfuse.observation.metadata.latency_ms"] == "42"
    assert attributes["langfuse.observation.input"] == "masked"
    assert attributes["langfuse.observation.output"] == "ok"
    assert "sk-test" not in json.dumps(payload)


async def test_langfuse_http_error_is_swallowed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(410, json={"message": "deprecated"})

    exporter = LangfuseExporter(
        host="http://langfuse.test",
        public_key="pk-test",
        secret_key="sk-test",
        project_id="project-1",
        timeout_ms=500,
        transport=httpx.MockTransport(handler),
    )
    record = GenerationRecord(
        trace_id="trace-4",
        generation_id="gen-4",
        route="intent",
        model="configured-model",
        provider="nim",
        prompt_version=None,
        tokens_in=1,
        tokens_out=1,
        tokens_cached=0,
        cost_estimate=0.0,
        latency_ms=10,
        cache_status="miss",
        outcome="ok",
    )
    await exporter.record_generation(record)
    await flush_langfuse(timeout_s=2)
