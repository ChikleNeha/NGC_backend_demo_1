"""M6 worker rules that need no database: templates, topics, backoff, Celery config, beat lock."""

import base64
import sys
import time
import uuid
from collections.abc import Iterator
from typing import cast

import pytest
from celery import Celery
from redis import Redis

from app.config import Settings, get_settings
from app.db.models import Notification, Outbox
from app.domain.notifications import (
    CITIZEN_TEMPLATES,
    DISCREET_TEMPLATES,
    STAFF_TEMPLATES,
    TOPIC_DEPARTMENT_REASSIGNED,
    TOPIC_PROMISE_BROKEN,
    TOPIC_SUBMITTED,
    NoopSender,
    UnhandledTopicError,
    handle_outbox_topic,
    notification_id_for,
    render_citizen,
    render_staff,
    stable_ulid,
)
from app.workers.beat_lock import (
    LOCK_KEY,
    BeatLock,
    BeatLockError,
    BeatLockLost,
    LockedScheduler,
    LockRenewer,
)
from app.workers.outbox import backoff_seconds, queue_for_topic

CROCKFORD = set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")

# Every topic the application writes today, plus the one M6 adds (spec 15.2).
WRITTEN_TOPICS = {
    "notification.complaint_submitted",
    "notification.promise_broken",
    "notification.information_request",
    "department.reassigned",
    "webhook.department",
    "admin_alert.no_officer",
    "admin_alert.no_triage_officer",
    "admin_alert.no_triage_reveal",
    "admin_alert.promise_broken",
    "notification.sla_breach_risk",
    "notification.confirmation_reminder",
    "notification.reply_reminder",
    "admin_alert.silent_citizen_urgent",
    "notification.fix_watch_recurrence",
    "notification.staff_reply",
    "notification.staff_role_changed",
    "notification.staff_activation_changed",
}


def _worker_env(redis_url: str) -> dict[str, str]:
    key = base64.b64encode(bytes(range(32))).decode()
    return {
        "ENV": "local",
        "API_BASE_URL": "http://localhost:8000",
        "CORS_ORIGINS": "http://localhost:3000",
        "COOKIE_DOMAIN": "localhost",
        "DATABASE_URL": "postgresql+asyncpg://app:pw@localhost:5432/civic",
        "MIGRATION_DATABASE_URL": "postgresql+asyncpg://app:pw@localhost:5432/civic",
        "REDIS_BROKER_URL": redis_url,
        "REDIS_CACHE_URL": redis_url,
        "SESSION_SECRET": "s" * 40,
        "OTP_HMAC_SECRET": "o" * 40,
        "PHONE_PEPPER": "p" * 40,
        "FIELD_ENCRYPTION_KEYS": f"k1:{key}",
        "INTERNAL_TOKEN_SECRET": "i" * 40,
        "STAFF_EMAIL_DOMAINS": "civic.test",
    }


@pytest.fixture(autouse=True)
def worker_env(monkeypatch: pytest.MonkeyPatch, auth_redis_url: str) -> Iterator[None]:
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    for name, value in _worker_env(auth_redis_url).items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    sys.modules.pop("app.workers.celery_config", None)
    yield
    get_settings.cache_clear()
    sys.modules.pop("app.workers.celery_config", None)


def fresh_app() -> Celery:
    sys.modules.pop("app.workers.celery_config", None)
    app = Celery(f"test-{uuid.uuid4().hex}")
    app.config_from_object("app.workers.celery_config")
    return app


# Templates ---------------------------------------------------------------------------


@pytest.mark.parametrize("template_key", sorted(CITIZEN_TEMPLATES))
@pytest.mark.parametrize("language", ["en", "mr", "hi"])
def test_citizen_templates_are_localized_and_carry_only_the_reference(
    template_key: str, language: str
) -> None:
    body = render_citizen(template_key, language, "GRV-482130", discreet=False)
    assert "GRV-482130" in body
    assert "sign in" in body.lower() or "साइन इन" in body
    assert body == CITIZEN_TEMPLATES[template_key][language].format(public_id="GRV-482130")


@pytest.mark.parametrize("template_key", sorted(CITIZEN_TEMPLATES))
@pytest.mark.parametrize("language", ["en", "mr", "hi"])
def test_discreet_messages_hold_only_the_number_and_sign_in_prompt(
    template_key: str, language: str
) -> None:
    public_id = "GRV-482130"
    body = render_citizen(template_key, language, public_id, discreet=True)
    assert body == DISCREET_TEMPLATES[language].format(public_id=public_id)
    assert public_id in body
    # Nothing about the complaint itself, not even which event happened: just the
    # number (with its label) and the sign-in prompt.
    words = body.replace(public_id, "").lower()
    for leakage in ("received", "promise", "missed", "vachan", "वचन", "वादा", "escalat"):
        assert leakage not in words
    assert len(body) < 85


def test_citizen_languages_actually_differ() -> None:
    for template_key in CITIZEN_TEMPLATES:
        bodies = {
            render_citizen(template_key, lang, "GRV-1", discreet=False)
            for lang in ("en", "mr", "hi")
        }
        assert len(bodies) == 3
        assert len(set(DISCREET_TEMPLATES.values())) == 3


def test_unknown_language_falls_back_to_english() -> None:
    assert render_citizen("promise_broken", "fr", "GRV-1", discreet=True) == (
        DISCREET_TEMPLATES["en"].format(public_id="GRV-1")
    )
    assert render_citizen("promise_broken", "fr", "GRV-1", discreet=False) == (
        CITIZEN_TEMPLATES["promise_broken"]["en"].format(public_id="GRV-1")
    )


def test_staff_templates_are_english_ids_only() -> None:
    for key in (
        TOPIC_DEPARTMENT_REASSIGNED,
        *sorted(k for k in STAFF_TEMPLATES if k.startswith("admin_alert.")),
    ):
        template = STAFF_TEMPLATES[key]
        body = render_staff(key, reference="GRV-9", outbox_id="01OUTBOX", topic=key)
        assert "Sign in" in body
        if "{reference}" in template:
            assert "GRV-9" in body
        if "{outbox_id}" in template:
            assert "01OUTBOX" in body
        if "{topic}" in template:
            assert key in body
        assert any(p in template for p in ("{reference}", "{outbox_id}", "{topic}"))


def test_unknown_templates_are_refused() -> None:
    with pytest.raises(ValueError, match="citizen template"):
        render_citizen("no_such_key", "en", "GRV-1", discreet=False)
    with pytest.raises(ValueError, match="staff template"):
        render_staff("no_such_key", reference="GRV-1", outbox_id="x", topic="x")


# Ids and sender ----------------------------------------------------------------------


def test_deterministic_ids_are_ulid_shaped_and_stable() -> None:
    first = notification_id_for("01OUTBOX", "01CITIZEN")
    assert first == notification_id_for("01OUTBOX", "01CITIZEN")
    assert len(first) == 26
    assert set(first) <= CROCKFORD
    assert first != notification_id_for("01OUTBOX", "01OTHER")
    assert stable_ulid("a", "b") == stable_ulid("a", "b")
    assert stable_ulid("a", "b") != stable_ulid("a", "bc")


@pytest.mark.asyncio
async def test_noop_sender_returns_a_local_reference_without_the_body() -> None:
    row = Notification(notification_id="01N", body="Complaint GRV-1. Sign in to view updates.")
    reference = await NoopSender().send(row)
    assert reference == "noop:01N"
    assert "GRV-1" not in reference


# Topic routing -----------------------------------------------------------------------


def test_queue_for_topic() -> None:
    assert queue_for_topic("admin_alert.no_officer") == "critical"
    assert queue_for_topic("admin_alert.outbox_dead") == "critical"
    assert queue_for_topic(TOPIC_SUBMITTED) == "notifications"
    assert queue_for_topic(TOPIC_PROMISE_BROKEN) == "notifications"
    assert queue_for_topic(TOPIC_DEPARTMENT_REASSIGNED) == "notifications"
    assert queue_for_topic("webhook.department") == "notifications"
    assert queue_for_topic("something.else") == "default"


def test_every_written_topic_has_an_explicit_classification() -> None:
    """The handler table names each written topic. webhook.department has no consumer yet."""
    handled = {
        "notification.complaint_submitted",
        "notification.promise_broken",
        "notification.information_request",
        "department.reassigned",
        "admin_alert.no_officer",
        "admin_alert.no_triage_officer",
        "admin_alert.no_triage_reveal",
        "admin_alert.promise_broken",
        "admin_alert.outbox_dead",
        "notification.sla_breach_risk",
        "notification.confirmation_reminder",
        "notification.reply_reminder",
        "admin_alert.silent_citizen_urgent",
        "notification.fix_watch_recurrence",
        "notification.staff_reply",
        "notification.staff_role_changed",
        "notification.staff_activation_changed",
    }
    assert WRITTEN_TOPICS - handled == {"webhook.department"}
    assert handled <= set(STAFF_TEMPLATES) | set(CITIZEN_TEMPLATES) | {
        "notification.complaint_submitted",
        "notification.promise_broken",
        "notification.information_request",
        "notification.confirmation_reminder",
        "notification.reply_reminder",
        "notification.staff_reply",
    }


@pytest.mark.asyncio
async def test_unhandled_topic_raises_instead_of_succeeding() -> None:
    row = Outbox(id="01X", topic="webhook.department", payload={})
    with pytest.raises(UnhandledTopicError):
        await handle_outbox_topic(None, row)  # type: ignore[arg-type]
    unknown = Outbox(id="01Y", topic="totally.unknown", payload={})
    with pytest.raises(UnhandledTopicError):
        await handle_outbox_topic(None, unknown)  # type: ignore[arg-type]
    unknown_admin = Outbox(id="01Z", topic="admin_alert.something_new", payload={})
    with pytest.raises(UnhandledTopicError):
        await handle_outbox_topic(None, unknown_admin)  # type: ignore[arg-type]


# Backoff -----------------------------------------------------------------------------


@pytest.mark.parametrize(("attempts", "base"), [(1, 10.0), (2, 20.0), (3, 40.0), (5, 160.0)])
def test_backoff_is_exponential_with_jitter(attempts: int, base: float) -> None:
    for _ in range(20):
        delay = backoff_seconds(attempts)
        assert base * 0.5 <= delay <= base


def test_backoff_is_capped_at_one_hour() -> None:
    for _ in range(20):
        assert 1800.0 <= backoff_seconds(30) <= 3600.0


# Celery configuration ----------------------------------------------------------------


def test_celery_app_configuration() -> None:
    app = fresh_app()
    conf = app.conf
    settings = get_settings()
    assert conf.broker_url == settings.redis_broker_url.get_secret_value()
    assert conf.result_backend is None
    assert conf.task_serializer == "json"
    assert conf.accept_content == ["json"]
    assert conf.task_acks_late is True
    assert conf.task_reject_on_worker_lost is True
    assert conf.worker_prefetch_multiplier == 1
    assert conf.broker_transport_options["visibility_timeout"] > conf.task_time_limit
    assert conf.task_time_limit > conf.task_soft_time_limit > 0
    assert [q.name for q in conf.task_queues] == [
        "critical",
        "default",
        "indexing",
        "notifications",
        "low",
    ]
    assert conf.beat_scheduler == "app.workers.beat_lock:LockedScheduler"


def test_beat_schedule_matches_spec() -> None:
    app = fresh_app()
    schedule = app.conf.beat_schedule
    assert set(schedule) == {
        "outbox-sweeper",
        "promise-watchtower",
        "escalation-checker",
        "retention-purge",
        "risk-sla-hourly",
        "risk-recurrence-nightly",
        "autonomy-dial-nightly",
        "promise-ledger-export-daily",
        "confirmation-reminders-hourly",
        "reply-reminders",
        "hotspot-detection-nightly",
    }
    assert schedule["outbox-sweeper"]["task"] == "workers.sweep_outbox"
    assert schedule["outbox-sweeper"]["schedule"] == 10.0
    assert schedule["promise-watchtower"]["task"] == "workers.check_promises"
    assert schedule["promise-watchtower"]["schedule"] == 300.0
    nightly = schedule["retention-purge"]
    assert nightly["task"] == "workers.purge_retention"
    assert nightly["options"]["queue"] == "low"
    assert nightly["schedule"].hour == {2} and nightly["schedule"].minute == {0}


def test_worker_tasks_are_registered_with_retries() -> None:
    from app.workers import tasks
    from app.workers.celery_app import celery_app

    registered = {
        "workers.sweep_outbox",
        "workers.deliver_outbox",
        "workers.check_promises",
        "workers.purge_retention",
        "workers.compute_sla_risk",
        "workers.compute_recurrence_risk",
        "workers.evaluate_autonomy",
        "workers.export_promise_ledger",
        "workers.send_confirmation_reminders",
        "workers.check_reminders",
        "workers.detect_hotspots",
        "workers.run_eval",
    }
    assert registered <= set(celery_app.tasks)
    for name in registered:
        task = celery_app.tasks[name]
        assert task.max_retries == 5
        assert task.acks_late is True
    assert tasks.sweep_outbox_task.name == "workers.sweep_outbox"


# Beat lock (real Redis) --------------------------------------------------------------


@pytest.fixture
def redis_client(auth_redis_url: str) -> Iterator[Redis]:
    client: Redis = Redis.from_url(auth_redis_url)
    client.delete(LOCK_KEY)
    yield client
    client.delete(LOCK_KEY)
    client.close()


def new_lock(client: Redis, owner: str, ttl: float = 5.0) -> BeatLock:
    return BeatLock(client, owner, ttl_seconds=ttl)


def test_only_one_owner_can_hold_the_lock(redis_client: Redis) -> None:
    first = new_lock(redis_client, "beat-a")
    second = new_lock(redis_client, "beat-b")
    assert first.acquire() is True
    assert first.acquire() is False
    assert second.acquire() is False
    assert second.renew() is False  # cannot extend a key it does not own
    assert second.release() is False  # cannot delete a key it does not own
    assert redis_client.get(LOCK_KEY) == b"beat-a"
    assert first.renew() is True
    assert first.release() is True
    assert redis_client.get(LOCK_KEY) is None
    assert second.acquire() is True


def test_lock_has_a_ttl_so_a_crashed_owner_expires(redis_client: Redis) -> None:
    crashed = new_lock(redis_client, "crashed", ttl=0.2)
    assert crashed.acquire() is True
    ttl_ms = cast(int, redis_client.pttl(LOCK_KEY))
    assert 0 < ttl_ms <= 200
    next_beat = new_lock(redis_client, "next", ttl=5.0)
    assert next_beat.acquire() is False  # still held
    time.sleep(0.35)
    assert next_beat.acquire() is True  # TTL ran out without renewal


def test_renewal_keeps_the_lock_past_its_ttl(redis_client: Redis) -> None:
    lock = new_lock(redis_client, "alive", ttl=0.5)
    assert lock.acquire() is True
    renewer = LockRenewer(lock, interval_seconds=0.05)
    renewer.start()
    try:
        time.sleep(1.0)  # two full TTLs
        assert renewer.lost is False
        rival = new_lock(redis_client, "rival", ttl=1.0)
        assert rival.acquire() is False
        assert redis_client.get(LOCK_KEY) == b"alive"
    finally:
        renewer.stop()
    assert lock.release() is True
    assert redis_client.get(LOCK_KEY) is None


def test_renewal_marks_the_lock_lost_when_the_key_is_taken_away(redis_client: Redis) -> None:
    lock = new_lock(redis_client, "old", ttl=0.3)
    assert lock.acquire() is True
    lost_calls: list[bool] = []
    renewer = LockRenewer(lock, interval_seconds=0.05, on_lost=lambda: lost_calls.append(True))
    renewer.start()
    try:
        redis_client.delete(LOCK_KEY)  # simulate expiry after a long pause
        deadline = time.monotonic() + 2.0
        while not renewer.lost and time.monotonic() < deadline:
            time.sleep(0.02)
        assert renewer.lost is True
        assert lost_calls == [True]
        assert lock.renew() is False
    finally:
        renewer.stop()


def test_scheduler_refuses_to_start_when_another_beat_holds_the_lock() -> None:
    app = fresh_app()
    first = LockedScheduler(app, lazy=False)
    try:
        with pytest.raises(BeatLockError, match="another beat"):
            LockedScheduler(app, lazy=False)
        assert isinstance(first.tick(), float)
    finally:
        first.close()
    # Released on close, so the next beat can take over immediately.
    second = LockedScheduler(app, lazy=False)
    second.close()


def test_scheduler_stops_scheduling_when_the_lock_is_lost() -> None:
    app = fresh_app()
    scheduler = LockedScheduler(app, lazy=False)
    try:
        client: Redis = Redis.from_url(app.conf.broker_url)
        client.delete(LOCK_KEY)  # another beat took over after a pause
        client.close()
        assert scheduler._renewer is not None
        assert scheduler._renewer.renew_once() is False
        with pytest.raises(BeatLockLost):
            scheduler.tick()
    finally:
        scheduler.close()
