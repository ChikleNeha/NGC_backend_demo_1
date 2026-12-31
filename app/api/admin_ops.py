"""Admin operations: caches, usage, equity, evaluations and masked trace links.

All endpoints are admin-only. Mutations write the hash-chained audit log with ids and
codes only. Reports return aggregates and masked metadata; prompts, raw complaint
text, sealed text, contact details, credentials and auth tokens are never returned.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

import structlog
from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_audit import _safe_detail
from app.api.auth import no_store
from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.idempotency import claim
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.config import Settings, get_settings
from app.db.models import (
    Complaint,
    ComplaintEvent,
    EvalCase,
    EvalResult,
    EvalRun,
    LLMUsage,
    PolicyVersion,
)
from app.domain.audit import append_event
from app.domain.policy import invalidate_reference_cache
from app.domain.search.cache import purge_search_caches
from app.llm.budgets import BudgetManager
from app.workers import tasks as worker_tasks

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/v1/admin", tags=["admin"], dependencies=[Depends(no_store)])

AdminReader = Annotated[Principal, Depends(require(Permission.READ_AUDIT))]
AdminWriter = Annotated[Principal, Depends(require(Permission.WRITE_REFERENCE))]
Db = Annotated[AsyncSession, Depends(get_db)]


def _invalid(detail: str) -> AppError:
    return AppError(ErrorCode.VALIDATION_ERROR, detail)


def _cache_client(request: Request) -> Any:
    clients = getattr(request.app.state, "redis_clients", None)
    if clients and len(clients) > 1:
        return clients[1]
    return None


def _settings(auth: Auth) -> Settings:
    settings = auth.settings
    if hasattr(settings, "redis_cache_url"):
        return settings
    try:
        return get_settings()
    except Exception:
        return settings


class CachePurgeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    target: Literal["all", "both", "semantic", "retrieval", "semantic_cache", "retrieval_cache"] = (
        Field(
            default="all",
            validation_alias=AliasChoices("target", "scope", "kind", "cache"),
        )
    )


class CachePurgeOut(BaseModel):
    target: str
    deleted: int
    purged: int
    count: int


@router.post("/cache/purge", response_model=CachePurgeOut)
async def purge_caches(
    request: Request,
    principal: AdminWriter,
    auth: Auth,
    db: Db,
    body: CachePurgeIn | None = None,
    scope: str | None = None,
) -> CachePurgeOut:
    requested = (body.target if body is not None else None) or scope or "all"
    normalized = requested.strip().lower()
    if normalized in {"semantic", "semantic_cache", "semantic-cache"}:
        target = "semantic"
        patterns: tuple[str, ...] | None = ("cc:semantic:*",)
    elif normalized in {"retrieval", "retrieval_cache", "retrieval-cache"}:
        target = "retrieval"
        patterns = ("cc:retrieval:*",)
    elif normalized in {"all", "both", "all_caches", "all-caches"}:
        target = "all"
        patterns = None
    else:
        raise _invalid("target must be all, semantic or retrieval.")
    settings = _settings(auth)
    try:
        if patterns is None:
            deleted = await purge_search_caches(settings)
        else:
            deleted = await purge_search_caches(settings, patterns=patterns)
    except Exception as error:  # cache outage must not leak internals or crash admin
        logger.warning("admin.cache_purge_failed", error=type(error).__name__)
        deleted = 0
    active_version_id = await db.scalar(
        select(PolicyVersion.policy_version_id).where(PolicyVersion.status == "active").limit(1)
    )
    await append_event(
        db,
        complaint_id=None,
        actor_type="admin",
        actor_id=principal.subject_id,
        action="cache_purged",
        detail={"target": target, "deleted": int(deleted)},
        trace_id=getattr(request.state, "trace_id", None),
    )
    await db.commit()
    cache = _cache_client(request)
    if cache is not None:
        try:
            await invalidate_reference_cache(cache, old_version_id=active_version_id)
        except Exception as error:
            logger.warning("admin.reference_cache_purge_failed", error=type(error).__name__)
    return CachePurgeOut(
        target=target, deleted=int(deleted), purged=int(deleted), count=int(deleted)
    )


class UsageTotals(BaseModel):
    calls: int
    tokens_in: int
    tokens_out: int
    tokens_cached: int
    tokens_total: int
    cost_estimate: float


class UsageGroup(UsageTotals):
    route: str | None = None
    model: str | None = None
    provider: str | None = None
    actor_role: str | None = None


class BudgetOut(BaseModel):
    mode: str
    global_tokens_used: int
    global_tokens_used_today: int
    global_token_cap: int
    economy_percent: int
    essential_percent: int
    citizen_daily_limit: int
    staff_daily_limit: int


class UsageOut(BaseModel):
    period_days: int
    calls: int
    tokens_in: int
    tokens_out: int
    tokens_cached: int
    tokens_total: int
    cost_estimate: float
    budget_mode: str
    global_tokens_used: int
    global_token_cap: int
    totals: UsageTotals
    by_route: list[UsageGroup]
    by_model: list[UsageGroup]
    by_role: list[UsageGroup]
    budget: BudgetOut


def _int(value: Any) -> int:
    return int(value or 0)


def _float(value: Any) -> float:
    return float(value or 0.0)


@router.get("/usage", response_model=UsageOut)
async def usage_report(
    request: Request,
    principal: AdminReader,
    auth: Auth,
    db: Db,
    days: Annotated[int, Query(ge=1, le=90)] = 30,
) -> UsageOut:
    cutoff = datetime.now(UTC) - timedelta(days=days)
    filters = (LLMUsage.created_at >= cutoff,)
    totals_query = select(
        func.count(LLMUsage.id),
        func.coalesce(func.sum(LLMUsage.tokens_in), 0),
        func.coalesce(func.sum(LLMUsage.tokens_out), 0),
        func.coalesce(func.sum(LLMUsage.tokens_cached), 0),
        func.coalesce(func.sum(LLMUsage.cost_estimate), 0.0),
    ).where(*filters)
    row = (await db.execute(totals_query)).one()
    total_calls = _int(row[0])
    tokens_in = _int(row[1])
    tokens_out = _int(row[2])
    tokens_cached = _int(row[3])
    cost = _float(row[4])
    totals = UsageTotals(
        calls=total_calls,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        tokens_cached=tokens_cached,
        tokens_total=tokens_in + tokens_out,
        cost_estimate=cost,
    )

    async def grouped(column: Any, field_name: str) -> list[UsageGroup]:
        query = (
            select(
                column,
                func.count(LLMUsage.id),
                func.coalesce(func.sum(LLMUsage.tokens_in), 0),
                func.coalesce(func.sum(LLMUsage.tokens_out), 0),
                func.coalesce(func.sum(LLMUsage.tokens_cached), 0),
                func.coalesce(func.sum(LLMUsage.cost_estimate), 0.0),
            )
            .where(*filters)
            .group_by(column)
            .order_by(func.count(LLMUsage.id).desc())
        )
        rows = (await db.execute(query)).all()
        result: list[UsageGroup] = []
        for key, calls, tokens_in_sum, tokens_out_sum, tokens_cached_sum, cost_sum in rows:
            typed_in = _int(tokens_in_sum)
            typed_out = _int(tokens_out_sum)
            result.append(
                UsageGroup(
                    route=str(key) if field_name == "route" and key is not None else None,
                    model=str(key) if field_name == "model" and key is not None else None,
                    provider=(str(key) if field_name == "provider" and key is not None else None),
                    actor_role=(
                        str(key) if field_name == "actor_role" and key is not None else None
                    ),
                    calls=_int(calls),
                    tokens_in=typed_in,
                    tokens_out=typed_out,
                    tokens_cached=_int(tokens_cached_sum),
                    tokens_total=typed_in + typed_out,
                    cost_estimate=_float(cost_sum),
                )
            )
        return result

    by_route = await grouped(LLMUsage.route, "route")
    by_model = await grouped(LLMUsage.model, "model")
    by_role = await grouped(LLMUsage.actor_role, "actor_role")
    budget_manager = BudgetManager(_settings(auth), redis=_cache_client(request))
    status = await budget_manager.status()
    budget = BudgetOut(
        mode=status.mode,
        global_tokens_used=status.global_tokens_used,
        global_tokens_used_today=status.global_tokens_used,
        global_token_cap=status.global_token_cap,
        economy_percent=status.economy_percent,
        essential_percent=status.essential_percent,
        citizen_daily_limit=status.citizen_daily_limit,
        staff_daily_limit=status.staff_daily_limit,
    )
    return UsageOut(
        period_days=days,
        calls=total_calls,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        tokens_cached=tokens_cached,
        tokens_total=tokens_in + tokens_out,
        cost_estimate=cost,
        budget_mode=status.mode,
        global_tokens_used=status.global_tokens_used,
        global_token_cap=status.global_token_cap,
        totals=totals,
        by_route=by_route,
        by_model=by_model,
        by_role=by_role,
        budget=budget,
    )


class EquityBucket(BaseModel):
    language: str | None = None
    input_mode: str | None = None
    locality: str | None = None
    total: int
    resolved: int
    resolution_rate: float
    avg_resolution_hours: float | None = None
    eval_cases: int = 0
    eval_correct: int = 0
    eval_accuracy: float | None = None


class EvalAccuracyOut(BaseModel):
    cases: int
    correct: int
    accuracy: float
    by_language: dict[str, dict[str, float | int]]


class EquityOut(BaseModel):
    total_complaints: int
    resolved_complaints: int
    resolution_rate: float
    by_language: list[EquityBucket]
    by_input_mode: list[EquityBucket]
    by_locality: list[EquityBucket]
    eval: EvalAccuracyOut


def _resolved_expr() -> Any:
    return or_(
        Complaint.resolved_at.is_not(None),
        Complaint.status.in_(["resolved_pending_confirmation", "closed"]),
    )


async def _equity_buckets(
    db: AsyncSession,
    column: Any,
    *,
    field_name: str,
) -> list[EquityBucket]:
    resolved = _resolved_expr()
    hours = (
        func.extract(
            "epoch",
            func.coalesce(Complaint.resolved_at, Complaint.closed_at) - Complaint.filed_at,
        )
        / 3600.0
    )
    query = (
        select(
            column,
            func.count(Complaint.complaint_id),
            func.coalesce(func.sum(case((resolved, 1), else_=0)), 0),
            func.avg(case((resolved, hours), else_=None)),
        )
        .group_by(column)
        .order_by(func.count(Complaint.complaint_id).desc())
    )
    rows = (await db.execute(query)).all()
    buckets: list[EquityBucket] = []
    for key, total, resolved_count, avg_hours in rows:
        total_int = _int(total)
        resolved_int = _int(resolved_count)
        buckets.append(
            EquityBucket(
                **{field_name: key},
                total=total_int,
                resolved=resolved_int,
                resolution_rate=resolved_int / total_int if total_int else 0.0,
                avg_resolution_hours=(float(avg_hours) if avg_hours is not None else None),
            )
        )
    return buckets


@router.get("/equity", response_model=EquityOut)
async def equity_report(principal: AdminReader, db: Db) -> EquityOut:
    total = _int(await db.scalar(select(func.count(Complaint.complaint_id))))
    resolved_count = _int(
        await db.scalar(select(func.count(Complaint.complaint_id)).where(_resolved_expr()))
    )
    by_language = await _equity_buckets(db, Complaint.language, field_name="language")
    by_input_mode = await _equity_buckets(db, Complaint.input_mode, field_name="input_mode")
    by_locality = await _equity_buckets(db, Complaint.locality, field_name="locality")

    eval_query = (
        select(
            EvalCase.language,
            func.count(EvalResult.case_id),
            func.coalesce(func.sum(case((EvalResult.correct == 1, 1), else_=0)), 0),
        )
        .join(EvalResult, EvalResult.case_id == EvalCase.case_id)
        .group_by(EvalCase.language)
    )
    eval_rows = (await db.execute(eval_query)).all()
    eval_by_language: dict[str, dict[str, float | int]] = {}
    eval_cases = 0
    eval_correct = 0
    for language, count, correct in eval_rows:
        count_int = _int(count)
        correct_int = _int(correct)
        eval_cases += count_int
        eval_correct += correct_int
        eval_by_language[str(language)] = {
            "cases": count_int,
            "correct": correct_int,
            "accuracy": correct_int / count_int if count_int else 0.0,
        }
    for bucket in by_language:
        if bucket.language in eval_by_language:
            values = eval_by_language[bucket.language]
            bucket.eval_cases = int(values["cases"])
            bucket.eval_correct = int(values["correct"])
            bucket.eval_accuracy = float(values["accuracy"])
    return EquityOut(
        total_complaints=total,
        resolved_complaints=resolved_count,
        resolution_rate=resolved_count / total if total else 0.0,
        by_language=by_language,
        by_input_mode=by_input_mode,
        by_locality=by_locality,
        eval=EvalAccuracyOut(
            cases=eval_cases,
            correct=eval_correct,
            accuracy=eval_correct / eval_cases if eval_cases else 0.0,
            by_language=eval_by_language,
        ),
    )


class EvalRunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tag: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")] | None = None
    limit: Annotated[int, Field(ge=1, le=1000)] | None = None


class EvalResultOut(BaseModel):
    case_id: str
    predicted_category_id: str | None
    predicted_sensitive: bool | None
    correct: bool
    latency_ms: int | None
    trace_id: str | None


class EvalRunOut(BaseModel):
    run_id: str
    started_at: datetime
    model: str | None
    status: str
    total_cases: int
    completed_cases: int
    metrics: dict[str, Any]
    results: list[EvalResultOut] = Field(default_factory=list)


def _metrics(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


async def _eval_out(db: AsyncSession, run: EvalRun, *, include_results: bool) -> EvalRunOut:
    metrics = _metrics(run.metrics_json)
    results: list[EvalResultOut] = []
    if include_results:
        rows = (
            await db.scalars(
                select(EvalResult)
                .where(EvalResult.run_id == run.run_id)
                .order_by(EvalResult.case_id)
            )
        ).all()
        results = [
            EvalResultOut(
                case_id=row.case_id,
                predicted_category_id=row.predicted_category_id,
                predicted_sensitive=(
                    bool(row.predicted_sensitive) if row.predicted_sensitive is not None else None
                ),
                correct=bool(row.correct),
                latency_ms=row.latency_ms,
                trace_id=row.trace_id,
            )
            for row in rows
        ]
    result_count = len(results)
    if not include_results:
        result_count = _int(
            await db.scalar(
                select(func.count(EvalResult.case_id)).where(EvalResult.run_id == run.run_id)
            )
        )
    total_cases = _int(metrics.get("total_cases", metrics.get("evaluated", result_count)))
    completed_cases = _int(metrics.get("evaluated", result_count))
    if completed_cases == 0 and result_count:
        completed_cases = result_count
    status = metrics.get("status")
    if not isinstance(status, str) or not status:
        status = "completed" if results or result_count else "queued"
    public_metrics = {key: value for key, value in metrics.items() if key != "status"}
    return EvalRunOut(
        run_id=run.run_id,
        started_at=run.started_at,
        model=run.model,
        status=status,
        total_cases=total_cases,
        completed_cases=completed_cases,
        metrics=public_metrics,
        results=results,
    )


@router.post("/eval/runs", status_code=202, response_model=EvalRunOut)
async def create_eval_run(
    request: Request,
    principal: AdminReader,
    auth: Auth,
    db: Db,
    body: EvalRunIn | None = None,
) -> Any:
    payload = body or EvalRunIn()
    entry = await claim(db, request, auth.settings, principal, "admin.eval.runs", payload)
    if entry.replay is not None:
        entry.replay.headers["Cache-Control"] = "no-store"
        return entry.replay

    count_query = select(func.count(EvalCase.case_id))
    if payload.tag is not None:
        count_query = count_query.where(EvalCase.tag == payload.tag)
    available = _int(await db.scalar(count_query))
    total_cases = min(available, payload.limit) if payload.limit is not None else available
    now = datetime.now(UTC)
    run_id = new_ulid()
    initial: dict[str, Any] = {"status": "queued", "total_cases": total_cases}
    if payload.tag is not None:
        initial["tag"] = payload.tag
    if payload.limit is not None:
        initial["limit"] = payload.limit
    run = EvalRun(
        run_id=run_id,
        started_at=now,
        model=None,
        metrics_json=json.dumps(initial, sort_keys=True),
    )
    db.add(run)
    await append_event(
        db,
        complaint_id=None,
        actor_type="admin",
        actor_id=principal.subject_id,
        action="eval_run_created",
        detail={"run_id": run_id, "total_cases": total_cases},
        trace_id=getattr(request.state, "trace_id", None),
    )
    await db.flush()
    out = await _eval_out(db, run, include_results=False)
    response = await entry.finish(202, out)
    try:
        worker_tasks.enqueue_eval(run_id)
    except Exception as error:
        logger.warning("admin.eval_enqueue_failed", run_id=run_id, error=type(error).__name__)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/eval/runs", response_model=list[EvalRunOut])
async def list_eval_runs(
    principal: AdminReader,
    db: Db,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[EvalRunOut]:
    runs = (
        await db.scalars(
            select(EvalRun).order_by(EvalRun.started_at.desc(), EvalRun.run_id.desc()).limit(limit)
        )
    ).all()
    return [await _eval_out(db, run, include_results=False) for run in runs]


@router.get("/eval/runs/{run_id}", response_model=EvalRunOut)
async def get_eval_run(
    run_id: Annotated[str, Path(min_length=1, max_length=128)],
    principal: AdminReader,
    db: Db,
) -> EvalRunOut:
    run = await db.get(EvalRun, run_id)
    if run is None:
        raise AppError(ErrorCode.NOT_FOUND)
    return await _eval_out(db, run, include_results=True)


class TraceUsageOut(BaseModel):
    usage_id: str
    route: str
    model: str
    provider: str | None
    actor_role: str | None
    latency_ms: int
    outcome: str
    cache_status: str
    prompt_version: str | None
    created_at: datetime


class TraceEventOut(BaseModel):
    event_id: int
    complaint_id: str | None
    actor_type: str
    action: str
    from_status: str | None
    to_status: str | None
    detail: dict[str, Any] | None
    policy_rule: str | None
    created_at: datetime


class TraceLinkOut(BaseModel):
    complaint_id: str
    public_id: str


class TraceLinksOut(BaseModel):
    complaints: list[TraceLinkOut]
    langfuse: str | None
    masked: bool = True


class TraceOut(BaseModel):
    trace_id: str
    links: TraceLinksOut
    usage: list[TraceUsageOut]
    events: list[TraceEventOut]


def _langfuse_link(settings: Settings, trace_id: str) -> str | None:
    host = getattr(settings, "langfuse_host", None)
    if not host:
        return None
    base = str(host).rstrip("/")
    project_id = getattr(settings, "langfuse_project_id", None)
    if project_id:
        return f"{base}/project/{project_id}/traces/{trace_id}"
    return f"{base}/trace/{trace_id}"


@router.get("/traces/{trace_id}", response_model=TraceOut)
async def get_trace(
    trace_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
    principal: AdminReader,
    auth: Auth,
    request: Request,
    db: Db,
) -> TraceOut:
    usages = (
        await db.scalars(
            select(LLMUsage)
            .where(LLMUsage.trace_id == trace_id)
            .order_by(LLMUsage.created_at.asc(), LLMUsage.id.asc())
            .limit(200)
        )
    ).all()
    events = (
        await db.scalars(
            select(ComplaintEvent)
            .where(ComplaintEvent.trace_id == trace_id)
            .order_by(ComplaintEvent.event_id.asc())
            .limit(200)
        )
    ).all()
    if not usages and not events:
        raise AppError(ErrorCode.NOT_FOUND)

    complaint_ids = {
        value
        for value in [
            *(usage.complaint_id for usage in usages),
            *(event.complaint_id for event in events),
        ]
        if value
    }
    complaints: list[TraceLinkOut] = []
    if complaint_ids:
        rows = (
            await db.execute(
                select(Complaint.complaint_id, Complaint.public_id)
                .where(Complaint.complaint_id.in_(complaint_ids))
                .order_by(Complaint.public_id)
            )
        ).all()
        complaints = [
            TraceLinkOut(complaint_id=complaint_id, public_id=public_id)
            for complaint_id, public_id in rows
        ]

    return TraceOut(
        trace_id=trace_id,
        links=TraceLinksOut(
            complaints=complaints,
            langfuse=_langfuse_link(_settings(auth), trace_id),
            masked=True,
        ),
        usage=[
            TraceUsageOut(
                usage_id=row.id,
                route=row.route,
                model=row.model,
                provider=row.provider,
                actor_role=row.actor_role,
                latency_ms=int(row.latency_ms),
                outcome=row.outcome,
                cache_status=row.cache_status,
                prompt_version=row.prompt_version,
                created_at=row.created_at,
            )
            for row in usages
        ],
        events=[
            TraceEventOut(
                event_id=int(event.event_id),
                complaint_id=event.complaint_id,
                actor_type=event.actor_type,
                action=event.action,
                from_status=event.from_status,
                to_status=event.to_status,
                detail=_safe_detail(event.detail_json),
                policy_rule=event.policy_rule,
                created_at=event.created_at,
            )
            for event in events
        ],
    )
