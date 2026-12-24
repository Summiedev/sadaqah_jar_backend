from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app


def _client() -> TestClient:
    return TestClient(app)


def test_internal_cron_rejects_when_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_CRON_SECRET", "")
    response = _client().post("/internal/cron/monitor-celery-queues")
    assert response.status_code == 503


def test_internal_cron_rejects_wrong_secret(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_CRON_SECRET", "expected-secret")
    response = _client().post(
        "/internal/cron/monitor-celery-queues",
        headers={"X-Internal-Cron-Secret": "wrong-secret"},
    )
    assert response.status_code == 401


def test_internal_cron_returns_404_for_unknown_job(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_CRON_SECRET", "expected-secret")
    response = _client().post(
        "/internal/cron/not-a-job",
        headers={"X-Internal-Cron-Secret": "expected-secret"},
    )
    assert response.status_code == 404


def test_internal_cron_enqueues_known_jobs(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_CRON_SECRET", "expected-secret")

    from app.tasks import monitoring_tasks, scheduled_tasks

    calls: list[str] = []
    monkeypatch.setattr(
        scheduled_tasks.schedule_daily_prayer_reminders,
        "delay",
        lambda: calls.append("schedule-daily-prayer-reminders"),
    )
    monkeypatch.setattr(
        scheduled_tasks.aggregate_weekly_stats,
        "delay",
        lambda: calls.append("aggregate-weekly-stats"),
    )
    monkeypatch.setattr(
        monitoring_tasks.monitor_celery_queues,
        "delay",
        lambda: calls.append("monitor-celery-queues"),
    )
    from app.tasks import maintenance_tasks

    monkeypatch.setattr(
        maintenance_tasks.backup_database,
        "delay",
        lambda: calls.append("backup-database"),
    )

    client = _client()
    for job in (
        "schedule-daily-prayer-reminders",
        "aggregate-weekly-stats",
        "monitor-celery-queues",
        "backup-database",
    ):
        response = client.post(
            f"/internal/cron/{job}",
            headers={"X-Internal-Cron-Secret": "expected-secret"},
        )
        assert response.status_code == 200
        assert response.json() == {"queued": job}

    assert calls == [
        "schedule-daily-prayer-reminders",
        "aggregate-weekly-stats",
        "monitor-celery-queues",
        "backup-database",
    ]
