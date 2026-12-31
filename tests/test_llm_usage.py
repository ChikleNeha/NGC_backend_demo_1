from datetime import UTC, datetime

from app.db.models.llm import LLMUsage
from app.llm.gateway import _build_usage


def test_usage_row_defaults_cost_to_zero_and_records_identifiers() -> None:
    row = _build_usage(
        route="understand",
        model="configured-model",
        tokens_in=120,
        tokens_out=40,
        tokens_cached=10,
        latency_ms=55,
        outcome="ok",
        prompt_version="v2",
        trace_id="trace-9",
        complaint_id=None,
        actor_id="actor-1",
        actor_role="citizen",
        provider="nim",
    )
    assert isinstance(row, LLMUsage)
    assert row.id
    assert row.route == "understand"
    assert row.model == "configured-model"
    assert row.provider == "nim"
    assert row.actor_id == "actor-1"
    assert row.actor_role == "citizen"
    assert row.tokens_in == 120
    assert row.tokens_out == 40
    assert row.tokens_cached == 10
    assert row.latency_ms == 55
    assert row.cost_estimate == 0.0
    assert row.cache_status == "miss"
    assert row.outcome == "ok"
    assert row.prompt_version == "v2"
    assert row.trace_id == "trace-9"
    assert row.complaint_id is None
    assert isinstance(row.created_at, datetime)
    assert row.created_at.tzinfo is UTC
