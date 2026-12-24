"""Operational maintenance tasks.

Currently: nightly PostgreSQL backups uploaded to R2 object storage.
The Celery beat schedule (or the Cloudflare Worker cron trigger in the
container deployment) dispatches :func:`backup_database` once a day.
"""

import logging
import os
import re
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

from app.core.celery_app import celery_app
from app.core.config import settings
from app.services import storage

logger = logging.getLogger(__name__)

BACKUP_PREFIX = "backups/postgres"
DEFAULT_RETENTION_DAYS = 30


def _retention_days() -> int:
    raw = os.getenv("BACKUP_RETENTION_DAYS", str(DEFAULT_RETENTION_DAYS))
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_RETENTION_DAYS
    return max(value, 1)


def _libpq_url(database_url: str) -> str:
    """Return a URL that libpq/pg_dump understands.

    SQLAlchemy URLs may carry a driver suffix (``postgresql+psycopg2://``),
    which pg_dump rejects; strip it down to plain ``postgresql://``.
    """
    return re.sub(r"^postgres(?:ql)?\+[a-z0-9_]+://", "postgresql://", database_url)


def _prune_old_backups(cutoff: datetime) -> list[str]:
    bucket = storage._get_bucket()
    removed: list[str] = []
    for item in storage.list_objects(BACKUP_PREFIX):
        if item["last_modified"] < cutoff:
            storage.delete_file(bucket, item["key"])
            removed.append(item["key"])
    return removed


@celery_app.task(
    name="app.tasks.maintenance_tasks.backup_database",
    time_limit=1800,
    soft_time_limit=1500,
)
def backup_database() -> dict:
    """Dump PostgreSQL with pg_dump and upload the archive to R2.

    Keeps the last ``BACKUP_RETENTION_DAYS`` (default 30) days of backups.
    Returns a summary without any connection details or credentials.
    """
    database_url = settings.DATABASE_URL
    if urlparse(database_url).scheme.split("+", 1)[0] not in {"postgres", "postgresql"}:
        logger.info("Skipping database backup: DATABASE_URL is not PostgreSQL")
        return {"status": "skipped", "reason": "not_postgres"}

    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    key = f"{BACKUP_PREFIX}/mizan-{timestamp}.dump"

    with tempfile.TemporaryDirectory() as tmpdir:
        dump_path = Path(tmpdir) / "mizan.dump"
        with dump_path.open("wb") as handle:
            result = subprocess.run(
                [
                    "pg_dump",
                    "--format=custom",
                    "--no-owner",
                    "--no-privileges",
                    f"--dbname={_libpq_url(database_url)}",
                ],
                stdout=handle,
                stderr=subprocess.PIPE,
                check=False,
            )
        if result.returncode != 0:
            tail = result.stderr.decode(errors="replace").strip()[-500:]
            logger.error("pg_dump failed (exit %s): %s", result.returncode, tail)
            raise RuntimeError(f"pg_dump failed with exit code {result.returncode}")

        size = dump_path.stat().st_size
        if size == 0:
            raise RuntimeError("pg_dump produced an empty archive")

        storage.upload_file_from_path(key, str(dump_path))

    cutoff = datetime.now(UTC) - timedelta(days=_retention_days())
    pruned = _prune_old_backups(cutoff)
    logger.info(
        "Database backup uploaded key=%s size=%s pruned=%s", key, size, len(pruned)
    )
    return {"status": "ok", "key": key, "size": size, "pruned": len(pruned)}
