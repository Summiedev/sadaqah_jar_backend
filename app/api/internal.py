"""Internal endpoints invoked by Cloudflare Worker Cron Triggers.

Cloudflare replaces Celery beat: scheduled triggers POST here with a shared
secret, and the API process enqueues the same Celery tasks beat used to
dispatch. These endpoints are additionally blocked at the Worker edge so they
are never reachable from the public Internet.
"""

import secrets

from fastapi import APIRouter, Header, HTTPException, status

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

        schedule_daily_prayer_reminders.delay()
    elif job == "aggregate-weekly-stats":
        from app.tasks.scheduled_tasks import aggregate_weekly_stats

        aggregate_weekly_stats.delay()
    elif job == "monitor-celery-queues":
        from app.tasks.monitoring_tasks import monitor_celery_queues

        monitor_celery_queues.delay()
    elif job == "backup-database":
        from app.tasks.maintenance_tasks import backup_database

        backup_database.delay()
    elif job == "deliver-due-reminders":
        from app.tasks.scheduled_tasks import deliver_due_scheduled_notifications

        deliver_due_scheduled_notifications.delay()
    elif job == "reconcile-reminders":
        from app.tasks.scheduled_tasks import reconcile_missing_prayer_reminders

        reconcile_missing_prayer_reminders.delay()
    else:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown cron job")

    return {"queued": job}
