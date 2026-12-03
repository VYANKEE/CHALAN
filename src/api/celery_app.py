"""
Celery app -- Redis serves as both broker and result backend (one service,
the simplest setup; separate broker/backend services are unnecessary at this
scale). The worker runs in a separate process (`celery -A src.api.celery_app
worker`) so model inference never blocks the API request thread: upload
returns a job_id immediately and processing happens in the background.
"""
from celery import Celery

from src.api.config import settings

celery_app = Celery(
    "invoice_tasks",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["src.api.tasks"],
)
celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_track_started=True,
)
