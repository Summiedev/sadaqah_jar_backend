from urllib.parse import urlparse

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.core.config import settings

_scheme = urlparse(settings.DATABASE_URL).scheme
_engine_kwargs = {"pool_pre_ping": True}

if _scheme.startswith("sqlite"):
    _engine_kwargs["connect_args"] = {"check_same_thread": False}
else:
    # Bound the pool so a burst of concurrent requests can't open unlimited
    # connections, and reclaim a connection that can't be checked out within
    # 30s instead of blocking the request forever. ``pool_recycle`` drops
    # stale server-side connections.
    _engine_kwargs.update(
        pool_size=getattr(settings, "DB_POOL_SIZE", 10),
        max_overflow=getattr(settings, "DB_MAX_OVERFLOW", 20),
        pool_timeout=getattr(settings, "DB_POOL_TIMEOUT", 30),
        pool_recycle=getattr(settings, "DB_POOL_RECYCLE", 1800),
        # With a remote database (PlanetScale etc.) each cold connection pays
        # a TCP + TLS + pg handshake of 1-2s. Reusing the most recently
        # returned connection keeps the warm ones in rotation.
        pool_use_lifo=getattr(settings, "DB_POOL_USE_LIFO", True),
    )
    # Postgres statement-timeout backstop: any single query that runs longer
    # than this is aborted by the server, so a slow/blocked query (e.g. under
    # the add-star FOR UPDATE path) can't hold a pool connection indefinitely
    # and starve every other request.
    if _scheme.startswith("postgres"):
        statement_timeout_ms = getattr(settings, "DB_STATEMENT_TIMEOUT_MS", 15000)
        _engine_kwargs["connect_args"] = {
            "options": f"-c statement_timeout={statement_timeout_ms}"
        }

engine = create_engine(
    settings.DATABASE_URL, **_engine_kwargs
)  # avoids dead DB connections

"""
A session is:

A temporary pass to talk to the database

Every request gets: one session,does work,then throws it away

"""
SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,  # don't automatically save things
    bind=engine,
)


def warm_database_pool() -> int:
    """Open ``DB_POOL_WARMUP_CONNECTIONS`` connections up front.

    Remote Postgres providers charge a full TCP/TLS/pg handshake (~1-2s) per
    new connection. Opening a few before serving traffic keeps the first
    requests fast and avoids a cold pool under a burst. Returns how many
    connections are now idle in the pool; never raises.
    """
    if engine.dialect.name == "sqlite":
        return 0
    target = max(0, int(getattr(settings, "DB_POOL_WARMUP_CONNECTIONS", 0)))
    opened: list = []
    try:
        for _ in range(target):
            opened.append(engine.connect())
    except Exception:
        # Startup must not fail because of pool warm-up (e.g. a transient DB
        # network blip); the pool will fill on demand.
        pass
    finally:
        for connection in opened:
            connection.close()
    return engine.pool.checkedin()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
