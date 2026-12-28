"""Internal endpoints invoked by Cloudflare Worker Cron Triggers.

Cloudflare replaces Celery beat: scheduled triggers POST here with a shared
secret, and the API process enqueues the same Celery tasks beat used to
dispatch. These endpoints are additionally blocked at the Worker edge so they
are never reachable from the public Internet.

If the Celery broker (Redis) is unavailable or out of quota, enqueueing would
silently drop the run. Every job therefore falls back to executing its task
body in this container, which keeps reminder scheduling and delivery alive
during a broker outage.
"""

import secrets

from fastapi import APIRouter, Header, HTTPException, status

from app.core import broker_fallback
from app.core.config import settings

router = APIRouter(prefix="/internal", include_in_schema=False)


def _require_cron_secret(provided: str | None) -> None:
    expected = settings.INTERNAL_CRON_SECRET
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Internal cron is not configured",
        )
    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid internal cron secret",
        )


@router.post("/cron/{job}")
def run_cron_job(
    job: str,
    x_internal_cron_secret: str | None = Header(default=None),
) -> dict[str, str]:
    _require_cron_secret(x_internal_cron_secret)

    if job == "schedule-daily-prayer-reminders":
        from app.tasks.scheduled_tasks import schedule_daily_prayer_reminders

        mode = broker_fallback.run_or_enqueue(schedule_daily_prayer_reminders)
    elif job == "aggregate-weekly-stats":
        from app.tasks.scheduled_tasks import aggregate_weekly_stats

        mode = broker_fallback.run_or_enqueue(aggregate_weekly_stats)
    elif job == "monitor-celery-queues":
        from app.tasks.monitoring_tasks import monitor_celery_queues

        mode = broker_fallback.run_or_enqueue(monitor_celery_queues)
    elif job == "backup-database":
        from app.tasks.maintenance_tasks import backup_database

        mode = broker_fallback.run_or_enqueue(backup_database, background=False)
    elif job == "deliver-due-reminders":
        from app.tasks.scheduled_tasks import deliver_due_scheduled_notifications

        mode = broker_fallback.run_or_enqueue(
            deliver_due_scheduled_notifications, background=False
        )
    elif job == "reconcile-reminders":
        from app.tasks.scheduled_tasks import reconcile_missing_prayer_reminders

        mode = broker_fallback.run_or_enqueue(
            reconcile_missing_prayer_reminders, background=False
        )
    else:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown cron job"
        )

    return {mode: job}
