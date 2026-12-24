import subprocess
from datetime import UTC, datetime, timedelta

from app.core.config import settings
from app.services import storage
from app.tasks import maintenance_tasks


class _FakeSubprocess:
    """Minimal subprocess stand-in so tests never invoke pg_dump."""

    PIPE = subprocess.PIPE
    calls: list[list[str]] = []

    @classmethod
    def run(cls, cmd, stdout=None, stderr=None, check=False):  # noqa: ARG003
        cls.calls.append(cmd)
        stdout.write(b"PGDMP fake custom-format dump")
        return subprocess.CompletedProcess(cmd, 0, stderr=b"")


def test_libpq_url_strips_sqlalchemy_driver_suffix():
    assert (
        maintenance_tasks._libpq_url(
            "postgresql+psycopg2://u:p@host:5432/db?sslmode=require"
        )
        == "postgresql://u:p@host:5432/db?sslmode=require"
    )
    assert (
        maintenance_tasks._libpq_url("postgresql://u:p@host:5432/db")
        == "postgresql://u:p@host:5432/db"
    )


def test_backup_database_skips_non_postgres(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite:///./test.db")

    assert maintenance_tasks.backup_database() == {
        "status": "skipped",
        "reason": "not_postgres",
    }


def test_backup_database_dumps_uploads_and_prunes(monkeypatch):
    monkeypatch.setattr(
        settings,
        "DATABASE_URL",
        "postgresql+psycopg2://user:pass@db.example.com:5432/mizan?sslmode=require",
    )
    fake = _FakeSubprocess
    fake.calls = []
    monkeypatch.setattr(maintenance_tasks, "subprocess", fake)

    uploaded: dict[str, str] = {}

    def fake_upload(key: str, path: str) -> str:
        with open(path, "rb") as handle:
            uploaded["content"] = handle.read().decode()
        uploaded["key"] = key
        return key

    monkeypatch.setattr(storage, "upload_file_from_path", fake_upload)
    monkeypatch.setattr(storage, "_get_bucket", lambda: "mizan-books")

    now = datetime.now(UTC)
    objects = [
        {"key": "backups/postgres/old.dump", "last_modified": now - timedelta(days=60), "size": 1},
        {"key": "backups/postgres/recent.dump", "last_modified": now - timedelta(days=2), "size": 1},
    ]
    monkeypatch.setattr(storage, "list_objects", lambda prefix: objects)
    deleted: list[str] = []
    monkeypatch.setattr(
        storage, "delete_file", lambda bucket, key: deleted.append(f"{bucket}/{key}")
    )

    result = maintenance_tasks.backup_database()

    assert result["status"] == "ok"
    assert result["pruned"] == 1
    assert uploaded["content"] == "PGDMP fake custom-format dump"
    assert uploaded["key"].startswith("backups/postgres/mizan-")
    assert uploaded["key"].endswith(".dump")
    assert deleted == ["mizan-books/backups/postgres/old.dump"]
    assert fake.calls and fake.calls[0][0] == "pg_dump"
    assert any(
        arg.startswith("--dbname=postgresql://user:pass@db.example.com")
        for arg in fake.calls[0]
    )
