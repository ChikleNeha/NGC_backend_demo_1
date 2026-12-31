"""Offline evaluation runner for the Category Master (spec 17.2).

The runner is deterministic and local: it matches the masked case text against the
current category master names/subcategories. It never stores or returns raw case
text in metrics, results or logs and never calls a provider without an explicit
route, so tests and workers stay safe when no model keys are configured.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from time import perf_counter
from typing import Any

import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.crypto import new_ulid
from app.db.models import Category, EvalCase, EvalResult, EvalRun
from app.domain.audit import append_event
from app.domain.masking import mask_text

logger = structlog.get_logger(__name__)

_TOKEN = re.compile(r"[a-z0-9\u0900-\u097F]+", re.IGNORECASE)


def _tokens(value: str) -> set[str]:
    return {token.lower() for token in _TOKEN.findall(value) if len(token) >= 3}


def _options(metrics_raw: str | None) -> dict[str, Any]:
    if not metrics_raw:
        return {}
    try:
        parsed = json.loads(metrics_raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _predict(
    text: str,
    categories: list[Category],
) -> tuple[str | None, int]:
    lowered = text.lower()
    for category in categories:
        if category.category_id.lower() in lowered:
            return category.category_id, int(category.sensitive)
    text_tokens = _tokens(text)
    best: tuple[int, str, Category] | None = None
    for category in categories:
        name = f"{category.category} {category.subcategory or ''}"
        overlap = len(text_tokens & _tokens(name))
        if overlap:
            candidate = (overlap, category.category_id, category)
            if best is None or candidate[:2] > best[:2]:
                best = candidate
    if best is None:
        return None, 0
    return best[2].category_id, int(best[2].sensitive)


async def run_eval(
    factory: async_sessionmaker[AsyncSession],
    run_id: str,
) -> dict[str, Any]:
    """Execute one evaluation run idempotently and return safe metric codes."""
    async with factory.begin() as db:
        run = await db.scalar(select(EvalRun).where(EvalRun.run_id == run_id).with_for_update())
        if run is None:
            return {"run_id": run_id, "status": "missing", "evaluated": 0}
        current = _options(run.metrics_json)
        if current.get("status") == "completed":
            return {
                "run_id": run_id,
                "status": "completed",
                "evaluated": int(current.get("evaluated", 0)),
            }
        tag = current.get("tag")
        limit_raw = current.get("limit")
        query = select(EvalCase).order_by(EvalCase.case_id)
        if isinstance(tag, str) and tag:
            query = query.where(EvalCase.tag == tag)
        if isinstance(limit_raw, int) and limit_raw > 0:
            query = query.limit(limit_raw)
        cases = list(await db.scalars(query))
        categories = list(await db.scalars(select(Category).order_by(Category.category_id)))
        await db.execute(delete(EvalResult).where(EvalResult.run_id == run_id))

        correct_total = 0
        sensitive_false_negative = 0
        sensitive_total = 0
        latency_total = 0
        by_language: dict[str, dict[str, int]] = {}
        for case in cases:
            started = perf_counter()
            predicted_id, predicted_sensitive = _predict(mask_text(case.text), categories)
            latency_ms = max(0, int((perf_counter() - started) * 1000))
            correct = int(predicted_id == case.expected_category_id)
            if case.expected_sensitive:
                sensitive_total += 1
                if case.expected_sensitive and not predicted_sensitive:
                    sensitive_false_negative += 1
            correct_total += correct
            latency_total += latency_ms
            bucket = by_language.setdefault(case.language, {"total": 0, "correct": 0})
            bucket["total"] += 1
            bucket["correct"] += correct
            db.add(
                EvalResult(
                    run_id=run_id,
                    case_id=case.case_id,
                    predicted_category_id=predicted_id,
                    predicted_sensitive=predicted_sensitive,
                    correct=correct,
                    latency_ms=latency_ms,
                    trace_id=new_ulid(),
                )
            )
        total = len(cases)
        metrics: dict[str, Any] = {
            "status": "completed",
            "evaluated": total,
            "correct": correct_total,
            "accuracy": (correct_total / total) if total else 0.0,
            "sensitive_total": sensitive_total,
            "sensitive_false_negative": sensitive_false_negative,
            "sensitive_false_negative_rate": (
                sensitive_false_negative / sensitive_total if sensitive_total else 0.0
            ),
            "average_latency_ms": (latency_total / total) if total else 0.0,
            "by_language": {
                language: {
                    "total": values["total"],
                    "correct": values["correct"],
                    "accuracy": values["correct"] / values["total"] if values["total"] else 0.0,
                }
                for language, values in sorted(by_language.items())
            },
            "completed_at": datetime.now(UTC).isoformat(),
        }
        if isinstance(tag, str) and tag:
            metrics["tag"] = tag
        if isinstance(limit_raw, int) and limit_raw > 0:
            metrics["limit"] = limit_raw
        run.metrics_json = json.dumps(metrics, sort_keys=True)
        await append_event(
            db,
            complaint_id=None,
            actor_type="system",
            actor_id="system:eval",
            action="eval_run_completed",
            detail={
                "run_id": run_id,
                "evaluated": total,
                "correct": correct_total,
                "accuracy": metrics["accuracy"],
            },
        )
    logger.info(
        "eval.run_completed",
        run_id=run_id,
        evaluated=total,
        correct=correct_total,
    )
    return {"run_id": run_id, "status": "completed", "evaluated": total}
