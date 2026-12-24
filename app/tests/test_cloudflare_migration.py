from app.core.config import settings
from app.services import push_notification_service, storage


def test_push_configuration_reports_not_configured(monkeypatch):
    monkeypatch.setattr(settings, "FCM_SERVICE_ACCOUNT_PATH", "")
    monkeypatch.setattr(settings, "FCM_SERVICE_ACCOUNT_JSON", "")

    assert push_notification_service.validate_push_configuration() == {
        "enabled": False,
        "reason": "not_configured",
    }


def test_push_configuration_rejects_invalid_json(monkeypatch):
    monkeypatch.setattr(settings, "FCM_SERVICE_ACCOUNT_PATH", "")
    monkeypatch.setattr(settings, "FCM_SERVICE_ACCOUNT_JSON", "not-json")

    status = push_notification_service.validate_push_configuration()

    assert status["enabled"] is False
    assert status["reason"] == "invalid_credentials"


def test_tasks_route_to_queues_the_worker_consumes():
    from app.core.celery_app import celery_app

    assert celery_app.conf.task_default_queue == "default"
    route = celery_app.conf.task_routes["app.tasks.maintenance_tasks.backup_database"]
    assert route == {"queue": "default"}


def test_celery_redis_url_adds_missing_tls_requirement():
    from app.core.celery_app import _celery_redis_url

    url = _celery_redis_url("rediss://default:token@example.upstash.io:6379")
    assert url.startswith("rediss://default:token@example.upstash.io:6379?")
    assert "ssl_cert_reqs=CERT_REQUIRED" in url

    already_set = _celery_redis_url(
        "rediss://default:token@example.upstash.io:6379?ssl_cert_reqs=CERT_NONE"
    )
    assert already_set.endswith("ssl_cert_reqs=CERT_NONE")
    assert _celery_redis_url("redis://localhost:6379/0") == "redis://localhost:6379/0"


def test_s3_client_uses_r2_sigv4_configuration(monkeypatch):
    monkeypatch.setenv("S3_ENDPOINT_URL", "https://example.r2.cloudflarestorage.com")
    monkeypatch.setenv("S3_ACCESS_KEY", "test-access-key")
    monkeypatch.setenv("S3_SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("S3_REGION", "auto")
    monkeypatch.setenv("S3_USE_SSL", "true")

    client = storage._get_s3_client()

    assert client.meta.config.signature_version == "s3v4"
    assert client.meta.region_name == "auto"


def test_presign_uses_public_endpoint_when_configured(monkeypatch):
    monkeypatch.setenv("S3_ENDPOINT_URL", "https://acct.r2.cloudflarestorage.com")
    monkeypatch.setenv("S3_ACCESS_KEY", "test-access-key")
    monkeypatch.setenv("S3_SECRET_KEY", "test-secret-key")
    monkeypatch.setenv("S3_REGION", "auto")
    monkeypatch.setenv("S3_USE_SSL", "true")

    # Default: sign the virtual-hosted API URL that R2 serves publicly and
    # keep downloads inline so images and PDFs render on mobile.
    monkeypatch.delenv("S3_PUBLIC_ENDPOINT_URL", raising=False)
    api_url = storage.get_presigned_url(bucket="mizan-books", key="books/1/cover/a.png")
    assert api_url.startswith(
        "https://mizan-books.acct.r2.cloudflarestorage.com/books/1/cover/a.png?"
    )
    assert "response-content-disposition=inline" in api_url

    # A custom public host (e.g. R2 custom domain) is signed verbatim.
    monkeypatch.setenv("S3_PUBLIC_ENDPOINT_URL", "https://files.example.com")
    public_url = storage.get_presigned_url(
        bucket="mizan-books", key="books/1/cover/a.png"
    )
    assert public_url.startswith("https://mizan-books.files.example.com/books/1/cover/a.png?")
