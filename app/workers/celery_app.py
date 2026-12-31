"""The Celery application. Run with `celery -A app.workers.celery_app:celery_app`."""

from celery import Celery

from app.workers.outbox import TASK_DELIVER, queue_for_topic

celery_app = Celery("constellation_civic")
celery_app.config_from_object("app.workers.celery_config")


def publish_outbox_row(outbox_id: str, topic: str) -> None:
    """Publish one claimed outbox row to the queue that suits its topic."""
    celery_app.send_task(TASK_DELIVER, args=[outbox_id], queue=queue_for_topic(topic))
