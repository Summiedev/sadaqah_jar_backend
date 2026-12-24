import atexit
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

os.environ.setdefault("APP_NAME", "Mizan Test API")
os.environ.setdefault("ENV", "test")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/15")
os.environ.setdefault("JWT_SECRET", "test-secret-must-have-at-least-32-characters")
os.environ.setdefault("ACCESS_TOKEN_EXPIRE_MINUTES", "15")
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-google-client-id")

# Never let a test run mutate a real database: .env may point at a hosted
# Postgres in day-to-day use. Allow only local/Docker hosts unless the caller
# explicitly opts in.
from urllib.parse import urlparse  # noqa: E402

from app.core.config import settings  # noqa: E402

_local_hosts = {"localhost", "127.0.0.1", "::1", "db", ""}
_test_db_host = urlparse(settings.DATABASE_URL).hostname or ""
if _test_db_host not in _local_hosts and os.environ.get("ALLOW_REMOTE_TEST_DB") != "1":
    raise RuntimeError(
        f"Refusing to run tests against non-local DATABASE_URL host {_test_db_host!r}. "
        "Point DATABASE_URL at a local test database or set ALLOW_REMOTE_TEST_DB=1."
    )

from app.db.base import Base  # noqa: E402
from app.db.session import engine  # noqa: E402
from app.core.celery_app import celery_app  # noqa: E402

Base.metadata.create_all(bind=engine)


atexit.register(engine.dispose)

# Tests must exercise notification task execution without requiring a live
# Redis worker. Production remains broker-backed; eager mode is isolated to
# this test process and prevents event handlers from hanging on a dead broker.
celery_app.conf.update(task_always_eager=True, task_eager_propagates=True)
