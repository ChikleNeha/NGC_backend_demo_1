"""Celery settings and beat schedule (spec 15.2). Loaded lazily by the Celery app.

Importing this module validates settings, so it is only imported when the Celery app
first reads its configuration (worker, beat, or a test that touches `conf`).
"""

from celery.schedules import crontab
from kombu import Queue

from app.config import get_settings

OUTBOX_SWEEP_SECONDS = 10.0
WATCHTOWER_SECONDS = 300.0
ESCALATION_SECONDS = 300.0
RISK_SLA_SECONDS = 3600.0
CONFIRMATION_REMINDER_SECONDS = 3600.0
REPLY_REMINDER_SECONDS = 300.0

broker_url = get_settings().redis_broker_url.get_secret_value()
result_backend = None
task_ignore_result = True

# JSON only; tasks take ids, never complaint text.
task_serializer = "json"
accept_content = ["json"]
result_accept_content = ["json"]
timezone = "UTC"
enable_utc = True

# At least once: ack after the task finishes, requeue if a worker dies mid-task.
# The broker visibility timeout is longer than the longest task.
task_acks_late = True
task_reject_on_worker_lost = True
worker_prefetch_multiplier = 1
broker_transport_options = {"visibility_timeout": 3600}
broker_connection_retry_on_startup = True

# Hard limits: a hung task is killed and the row stays leased until it expires.
task_soft_time_limit = 120
task_time_limit = 180
task_default_queue = "default"
task_queues = (
    Queue("critical"),  # admin alerts and other urgent work
    Queue("default"),  # sweeper, watchtower
    Queue("indexing"),
    Queue("notifications"),  # citizen and staff messages, webhooks
    Queue("low"),  # cleanup and reports
)

# Task modules to load on worker start.
imports = ("app.workers.tasks",)

# One scheduler holds this lock (TTL + renewal); others refuse to start.
beat_scheduler = "app.workers.beat_lock:LockedScheduler"
beat_schedule = {
    "outbox-sweeper": {
        "task": "workers.sweep_outbox",
        "schedule": OUTBOX_SWEEP_SECONDS,
        "options": {"queue": "default"},
    },
    "promise-watchtower": {
        "task": "workers.check_promises",
        "schedule": WATCHTOWER_SECONDS,
        "options": {"queue": "default"},
    },
    "escalation-checker": {
        "task": "workers.check_escalations",
        "schedule": ESCALATION_SECONDS,
        "options": {"queue": "default"},
    },
    "retention-purge": {
        "task": "workers.purge_retention",
        "schedule": crontab(hour=2, minute=0),
        "options": {"queue": "low"},
    },
    "risk-sla-hourly": {
        "task": "workers.compute_sla_risk",
        "schedule": RISK_SLA_SECONDS,
        "options": {"queue": "default"},
    },
    "risk-recurrence-nightly": {
        "task": "workers.compute_recurrence_risk",
        "schedule": crontab(hour=3, minute=0),
        "options": {"queue": "default"},
    },
    "autonomy-dial-nightly": {
        "task": "workers.evaluate_autonomy",
        "schedule": crontab(hour=3, minute=15),
        "options": {"queue": "default"},
    },
    "confirmation-reminders-hourly": {
        "task": "workers.send_confirmation_reminders",
        "schedule": CONFIRMATION_REMINDER_SECONDS,
        "options": {"queue": "default"},
    },
    "reply-reminders": {
        "task": "workers.check_reminders",
        "schedule": REPLY_REMINDER_SECONDS,
        "options": {"queue": "default"},
    },
    "hotspot-detection-nightly": {
        "task": "workers.detect_hotspots",
        "schedule": crontab(hour=4, minute=0),
        "options": {"queue": "default"},
    },
    "promise-ledger-export-daily": {
        "task": "workers.export_promise_ledger",
        "schedule": crontab(hour=3, minute=30),
        "options": {"queue": "low"},
    },
}
