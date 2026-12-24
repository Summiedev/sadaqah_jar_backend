from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from celery import Celery
from celery.schedules import crontab

from app.core.config import settings


def _celery_redis_url(url: str) -> str:
    """Return a Redis URL that Celery/kombu accepts.

    Celery (unlike redis-py) refuses ``rediss://`` URLs that omit
    ``ssl_cert_reqs``. Hosted Redis providers such as Upstash hand out
    ``rediss://...`` with no query string, so add the strict option here.
    """
    parts = urlsplit(url)
    if parts.scheme != "rediss":
        return url
    query = parse_qsl(parts.query, keep_blank_values=True)
    if any(key == "ssl_cert_reqs" for key, _ in query):
        return url
    query.append(("ssl_cert_reqs", "CERT_REQUIRED"))
    return urlunsplit(parts._replace(query=urlencode(query)))


_REDIS_URL = _celery_redis_url(settings.REDIS_URL)

celery_app = Celery(
    "sadaqah_worker",
    broker=_REDIS_URL,
    backend=_REDIS_URL,
    include=[
        "app.tasks.scheduled_tasks",
        "app.tasks.notification_tasks",
        "app.tasks.monitoring_tasks",
        "app.tasks.maintenance_tasks",
    ],
)


celery_app.conf.timezone = "UTC"
celery_app.conf.enable_utc = True
# The worker consumes a queue literally named "default" (not Celery's
# historical "celery" default), so every unrouted .delay() must land there.
celery_app.conf.task_default_queue = "default"

# Worker reliability: retry with exponential backoff, acknowledge on success
celery_app.conf.task_acks_late = True
celery_app.conf.task_reject_on_worker_lost = True
celery_app.conf.worker_prefetch_multiplier = 1

# Default task retry behaviour (individual tasks can override)
celery_app.conf.task_default_retry_delay = 60
celery_app.conf.task_default_max_retries = 3
celery_app.conf.task_time_limit = 300
celery_app.conf.task_soft_time_limit = 240

# The API process must never wait indefinitely for Redis while publishing an
# event notification. A worker outage should degrade notification delivery,
# not turn an otherwise successful family/goal/prayer request into a 500 or a
# hung request.
celery_app.conf.broker_connection_timeout = 2
celery_app.conf.broker_connection_retry = False
celery_app.conf.broker_connection_retry_on_startup = False
celery_app.conf.task_publish_retry = False

# Periodic tasks dispatched by Celery beat.
celery_app.conf.beat_schedule = {
    # Rebuild each user's prayer-relative schedule every day. Individual
    # deliveries are then sent by the reminders queue at their local times.
    "schedule-daily-prayer-reminders": {
        "task": "app.tasks.scheduled_tasks.schedule_daily_prayer_reminders",
        "schedule": crontab(hour=0, minute=5),
        "options": {"queue": "reminders"},
    },
    "aggregate-weekly-stats": {
        "task": "app.tasks.scheduled_tasks.aggregate_weekly_stats",
        "schedule": crontab(hour=0, minute=0, day_of_week=0),
        "options": {"queue": "analytics"},
    },
    "monitor-celery-queues": {
        "task": "app.tasks.monitoring_tasks.monitor_celery_queues",
        "schedule": crontab(minute="*/5"),
        "options": {"queue": "analytics"},
    },
    "backup-database": {
        "task": "app.tasks.maintenance_tasks.backup_database",
        "schedule": crontab(hour=3, minute=17),
        "options": {"queue": "default"},
    },
}

celery_app.conf.task_routes = {
    "app.tasks.notification_tasks.*": {"queue": "notifications"},
    "app.tasks.scheduled_tasks.deliver_scheduled_notification": {
        "queue": "notifications"
    },
    "app.tasks.scheduled_tasks.schedule_daily_prayer_reminders": {"queue": "reminders"},
    # Preference/location changes enqueue this task explicitly today. Keep the
    # route here too so a future caller cannot accidentally send a schedule
    # refresh to the default worker queue.
    "app.tasks.scheduled_tasks.schedule_user_aware_reminders": {"queue": "reminders"},
    "app.tasks.scheduled_tasks.generate_daily_acts": {"queue": "analytics"},
    "app.tasks.scheduled_tasks.aggregate_weekly_stats": {"queue": "analytics"},
    "app.tasks.monitoring_tasks.monitor_celery_queues": {"queue": "analytics"},
    "app.tasks.maintenance_tasks.backup_database": {"queue": "default"},
}

# ``include`` above guarantees both task modules are imported by every
# worker so beat-dispatched and event-driven tasks are registered. We keep
# autodiscover as a defensive fallback for any future task packages.
celery_app.autodiscover_tasks(["app.tasks"])

# Eagerly import the task modules at Celery-app construction time.
#
# ``include`` and ``autodiscover_tasks`` are BOTH lazy: they only import the
# listed modules when the worker finalizes (or on first ``send_task``). That
# means anything inspecting ``celery_app.tasks`` before a worker starts — most
# notably our tests and any synchronous ``.delay()`` from the web process on a
# cold import — sees an empty registry and the event-driven
# ``deliver_event_notification`` task appears unregistered. Importing the
# modules here registers their ``@celery_app.task`` decorators immediately,
# so the registry is correct the instant this module is imported.
#
# Imported at the bottom to avoid a circular import: the task modules import
# ``celery_app`` from this module.
from app.tasks import notification_tasks as _notification_tasks  # noqa: E402,F401
from app.tasks import scheduled_tasks as _scheduled_tasks  # noqa: E402,F401
from app.tasks import monitoring_tasks as _monitoring_tasks  # noqa: E402,F401
from app.tasks import maintenance_tasks as _maintenance_tasks  # noqa: E402,F401

# Register signal handlers when the API process constructs the Celery app too;
# task failures from the worker and publication/runtime failures are then
# visible through the same Redis counters and container logs.
from app.core import celery_monitor as _celery_monitor  # noqa: E402,F401
