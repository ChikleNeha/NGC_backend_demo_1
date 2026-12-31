"""Celery tasks (spec 15.2): outbox sweep + delivery, promise watchtower, retention.

Every task takes ids or nothing, is safe to run again, and creates and disposes its
own database engine inside one event loop so it works under any worker pool.
"""

import asyncio
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.db.session import create_db_engine, create_session_factory
from app.domain.autonomy import evaluate_autonomy_movements
from app.domain.closure import send_confirmation_reminders
from app.domain.escalation import check_escalations
from app.domain.eval import run_eval
from app.domain.hotspots import detect_recurrence, group_incidents
from app.domain.promises import export_promise_ledger
from app.domain.retention import purge_expired
from app.domain.risk import compute_all_recurrence_risk, compute_all_sla_risk
from app.domain.search.cache import purge_search_caches
from app.domain.search.pipeline import mark_failed, run_document_pipeline
from app.domain.silent import check_reply_reminders
from app.domain.watchtower import check_promises
from app.workers.celery_app import celery_app, publish_outbox_row
from app.workers.outbox import (
    BATCH_SIZE,
    LEASE_SECONDS,
    TASK_DELIVER,
    deliver_outbox_row,
    sweep_outbox,
)

TASK_SWEEP = "workers.sweep_outbox"
TASK_WATCHTOWER = "workers.check_promises"
TASK_ESCALATIONS = "workers.check_escalations"
TASK_RETENTION = "workers.purge_retention"
TASK_INDEX_DOCUMENT = "workers.index_document"
TASK_RISK_SLA = "workers.compute_sla_risk"
TASK_RISK_RECURRENCE = "workers.compute_recurrence_risk"
TASK_AUTONOMY_MOVEMENT = "workers.evaluate_autonomy"
TASK_PROMISE_EXPORT = "workers.export_promise_ledger"
TASK_CONFIRMATION_REMINDERS = "workers.send_confirmation_reminders"
TASK_CHECK_REMINDERS = "workers.check_reminders"
TASK_DETECT_HOTSPOTS = "workers.detect_hotspots"
TASK_RUN_EVAL = "workers.run_eval"

type Work[T] = Callable[[async_sessionmaker[AsyncSession]], Awaitable[T]]


async def _with_factory[T](work: Work[T]) -> T:
    engine = create_db_engine(get_settings().database_url)
    try:
        return await work(create_session_factory(engine))
    finally:
        await engine.dispose()


async def _sweep() -> dict[str, int]:
    report = await _with_factory(
        lambda factory: sweep_outbox(
            factory,
            publish_outbox_row,
            lease_seconds=LEASE_SECONDS,
            limit=BATCH_SIZE,
        )
    )
    return {
        "claimed": report.claimed,
        "published": report.published,
        "failed": report.failed,
        "dead": report.dead,
    }


async def _deliver(outbox_id: str) -> str:
    return await _with_factory(lambda factory: deliver_outbox_row(factory, outbox_id))


async def _watchtower() -> dict[str, int]:
    async def work(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
        async with factory.begin() as db:
            report = await check_promises(db)
        return {
            "broken": report.broken,
            "escalated": report.escalated,
            "alerts": report.alerts,
            "notified": report.notified,
        }

    return await _with_factory(work)


async def _escalations() -> dict[str, int]:
    async def work(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
        async with factory.begin() as db:
            report = await check_escalations(db)
        return {
            "triggered": report.triggered,
            "advanced": report.advanced,
            "human_flagged": report.human_flagged,
        }

    return await _with_factory(work)


async def _retention() -> dict[str, int]:
    settings = get_settings()

    async def work(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
        async with factory.begin() as db:
            report = await purge_expired(db, settings=settings)
        return {
            "idempotency_deleted": report.idempotency_deleted,
            "drafts_deleted": report.drafts_deleted,
        }

    return await _with_factory(work)


async def _risk_sla() -> dict[str, int]:
    async def work(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
        async with factory.begin() as db:
            report = await compute_all_sla_risk(db)
        return {"computed": report.computed, "alerts": report.alerts}

    return await _with_factory(work)


async def _risk_recurrence() -> dict[str, int]:
    async def work(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
        async with factory.begin() as db:
            report = await compute_all_recurrence_risk(db)
        return {
            "computed": report.computed,
            "clusters_flagged": report.clusters_flagged,
        }

    return await _with_factory(work)


async def _autonomy_movement() -> dict[str, int]:
    async def work(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
        async with factory.begin() as db:
            report = await evaluate_autonomy_movements(db)
        return {
            "evaluated": report.evaluated,
            "promoted": report.promoted,
            "demoted": report.demoted,
            "unchanged": report.unchanged,
        }

    return await _with_factory(work)


async def _confirmation_reminders() -> dict[str, int]:
    settings = get_settings()

    async def work(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
        async with factory.begin() as db:
            report = await send_confirmation_reminders(db, settings=settings)
        return {
            "scheduled": report.scheduled,
            "already_present": report.already_present,
        }

    return await _with_factory(work)


async def _check_reminders() -> dict[str, int]:
    settings = get_settings()

    async def work(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
        async with factory.begin() as db:
            report = await check_reply_reminders(db, settings=settings)
        return {
            "sent": report.sent,
            "cancelled": report.cancelled,
            "urgent_flagged": report.urgent_flagged,
        }

    return await _with_factory(work)


async def _detect_hotspots() -> dict[str, int]:
    settings = get_settings()

    async def work(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
        async with factory.begin() as db:
            grouped = await group_incidents(db, settings=settings)
            recurrent = await detect_recurrence(db, settings=settings)
        return {
            "incidents_created": grouped.incidents_created,
            "complaints_grouped": grouped.complaints_grouped,
            "incidents_resolved": grouped.incidents_resolved,
            "proposals_created": recurrent.proposals_created,
        }

    return await _with_factory(work)


async def _promise_export() -> dict[str, int | str | bool | None]:
    settings = get_settings()

    async def work(
        factory: async_sessionmaker[AsyncSession],
    ) -> dict[str, int | str | bool | None]:
        async with factory.begin() as db:
            report = await export_promise_ledger(db, path=settings.promise_ledger_export_path)
        return {
            "exported": report.exported,
            "skipped_existing": report.skipped_existing,
            "path": report.path,
            "chain_count": report.chain_count,
            "head_hash": report.head_hash,
        }

    return await _with_factory(work)


async def _index_document(document_id: str) -> dict[str, int]:
    settings = get_settings()
    result = await _with_factory(
        lambda factory: run_document_pipeline(factory, document_id, settings=settings)
    )
    await purge_search_caches(settings)
    return result


async def _mark_document_failed(document_id: str, error_code: str) -> None:
    await _with_factory(lambda factory: mark_failed(factory, document_id, error_code))


def enqueue_document(document_id: str) -> None:
    """Enqueue a document pipeline job on the indexing queue."""
    celery_app.send_task(TASK_INDEX_DOCUMENT, args=[document_id], queue="indexing")


async def _eval(run_id: str) -> dict[str, object]:
    return await _with_factory(lambda factory: run_eval(factory, run_id))


def enqueue_eval(run_id: str) -> None:
    """Enqueue an evaluation run on the low priority queue."""
    celery_app.send_task(TASK_RUN_EVAL, args=[run_id], queue="low")


# Retries: 5 with exponential backoff and jitter (spec 15.2). Outbox rows that still
# fail are marked dead by the row logic, not retried forever.
RETRY = {
    "autoretry_for": (Exception,),
    "retry_backoff": True,
    "retry_backoff_max": 600,
    "retry_jitter": True,
    "max_retries": 5,
}


@celery_app.task(name=TASK_SWEEP, **RETRY)  # type: ignore[untyped-decorator]
def sweep_outbox_task() -> dict[str, int]:
    return asyncio.run(_sweep())


@celery_app.task(name=TASK_DELIVER, **RETRY)  # type: ignore[untyped-decorator]
def deliver_outbox_task(outbox_id: str) -> str:
    return asyncio.run(_deliver(outbox_id))


@celery_app.task(name=TASK_WATCHTOWER, **RETRY)  # type: ignore[untyped-decorator]
def check_promises_task() -> dict[str, int]:
    return asyncio.run(_watchtower())


@celery_app.task(name=TASK_ESCALATIONS, **RETRY)  # type: ignore[untyped-decorator]
def check_escalations_task() -> dict[str, int]:
    return asyncio.run(_escalations())


@celery_app.task(name=TASK_RETENTION, **RETRY)  # type: ignore[untyped-decorator]
def purge_retention_task() -> dict[str, int]:
    return asyncio.run(_retention())


@celery_app.task(name=TASK_RISK_SLA, **RETRY)  # type: ignore[untyped-decorator]
def compute_sla_risk_task() -> dict[str, int]:
    return asyncio.run(_risk_sla())


@celery_app.task(name=TASK_RISK_RECURRENCE, **RETRY)  # type: ignore[untyped-decorator]
def compute_recurrence_risk_task() -> dict[str, int]:
    return asyncio.run(_risk_recurrence())


@celery_app.task(name=TASK_AUTONOMY_MOVEMENT, **RETRY)  # type: ignore[untyped-decorator]
def evaluate_autonomy_task() -> dict[str, int]:
    return asyncio.run(_autonomy_movement())


@celery_app.task(name=TASK_PROMISE_EXPORT, **RETRY)  # type: ignore[untyped-decorator]
def export_promise_ledger_task() -> dict[str, int | str | bool | None]:
    return asyncio.run(_promise_export())


@celery_app.task(name=TASK_CONFIRMATION_REMINDERS, **RETRY)  # type: ignore[untyped-decorator]
def send_confirmation_reminders_task() -> dict[str, int]:
    return asyncio.run(_confirmation_reminders())


@celery_app.task(name=TASK_CHECK_REMINDERS, **RETRY)  # type: ignore[untyped-decorator]
def check_reminders_task() -> dict[str, int]:
    return asyncio.run(_check_reminders())


@celery_app.task(name=TASK_DETECT_HOTSPOTS, **RETRY)  # type: ignore[untyped-decorator]
def detect_hotspots_task() -> dict[str, int]:
    return asyncio.run(_detect_hotspots())


@celery_app.task(name=TASK_RUN_EVAL, **RETRY)  # type: ignore[untyped-decorator]
def run_eval_task(run_id: str) -> dict[str, object]:
    return asyncio.run(_eval(run_id))


@celery_app.task(  # type: ignore[untyped-decorator]
    name=TASK_INDEX_DOCUMENT,
    bind=True,
    max_retries=3,
    retry_backoff=True,
    retry_backoff_max=60,
    retry_jitter=True,
)
def index_document_task(self: object, document_id: str) -> dict[str, int]:
    request = getattr(self, "request", None)
    retries = int(getattr(request, "retries", 0))
    retry = getattr(self, "retry", None)
    try:
        return asyncio.run(_index_document(document_id))
    except Exception as error:
        if retries < 3 and callable(retry):
            raise retry(exc=error, countdown=2**retries) from None
        asyncio.run(_mark_document_failed(document_id, type(error).__name__))
        raise
