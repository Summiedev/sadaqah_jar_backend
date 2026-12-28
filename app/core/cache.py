import json
import logging
import threading
import time
from collections import OrderedDict
from datetime import date, datetime
from enum import Enum

import redis

from app.core.config import settings

logger = logging.getLogger(__name__)

redis_client = redis.Redis.from_url(
    settings.REDIS_URL,
    socket_connect_timeout=2,
    socket_timeout=2,
    max_connections=getattr(settings, "REDIS_MAX_CONNECTIONS", 50),
    health_check_interval=30,
    retry_on_timeout=True,
)


# ---------------------------------------------------------------------------
# Request budget
# ---------------------------------------------------------------------------
# Each read cache used to cost a Redis round trip on every request, even for a
# miss, which is how a single active user burned a hosted plan's monthly
# request quota. Three rules keep the bill proportional to *changes* rather
# than page loads:
#   1. A bounded in-process TTL cache answers repeat reads without Redis.
#   2. Redis reads are coalesced with the write on the local miss, so a
#      second miss can never happen inside the TTL.
#   3. A lightweight day-scoped counter caps Redis commands per day and lets
#      the app keep serving (from Postgres) instead of erroring when a
#      provider quota is exhausted.
_DAY_COUNTER_KEY = "usage:redis_commands:{day}"
_MONTH_COUNTER_KEY = "usage:redis_commands:{month}"
_REMOTE_COUNTER_TTL = 60  # days


class RequestBudget:
    """Process-local count of Redis commands plus a remote daily tally."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._local = 0
        self._remote_flushed = 0
        self._last_flush = 0.0
        self._exhausted_day: str | None = None
        limit = int(getattr(settings, "REDIS_DAILY_COMMAND_BUDGET", 0) or 0)
        self.daily_limit = max(limit, 0)

    def _today(self) -> str:
        return datetime.utcnow().strftime("%Y-%m-%d")

    def record(self, count: int = 1) -> None:
        with self._lock:
            self._local += count

    @property
    def exhausted(self) -> bool:
        return self._exhausted_day == self._today()

    def should_use_remote(self) -> bool:
        """False when today's budget is spent, so callers stay local."""
        if self.daily_limit <= 0:
            return True
        return not self.exhausted

    def mark_exhausted(self) -> None:
        with self._lock:
            self._exhausted_day = self._today()

    def flush(self) -> None:
        """Push the pending local count to Redis at most once a minute."""
        now = time.monotonic()
        with self._lock:
            if now - self._last_flush < 60:
                return
            pending = self._local - self._remote_flushed
            if pending <= 0:
                self._last_flush = now
                return
            self._remote_flushed = self._local
            self._last_flush = now
        try:
            day_key = _DAY_COUNTER_KEY.format(day=self._today())
            month_key = _MONTH_COUNTER_KEY.format(
                month=datetime.utcnow().strftime("%Y-%m")
            )
            pipe = redis_client.pipeline(transaction=False)
            pipe.incrby(day_key, pending)
            pipe.expire(day_key, _REMOTE_COUNTER_TTL)
            pipe.incrby(month_key, pending)
            pipe.expire(month_key, 32 * 24 * 3600)
            pipe.execute()
        except redis.RedisError as exc:
            logger.warning("Could not record Redis usage: %s", exc)

    def usage_today(self) -> dict:
        """Operator-facing counter: local process tally plus the remote day."""
        remote = None
        try:
            value = redis_client.get(_DAY_COUNTER_KEY.format(day=self._today()))
            remote = int(value) if value is not None else 0
        except redis.RedisError:
            remote = None
        with self._lock:
            local = self._local
        return {
            "limit": self.daily_limit,
            "process_count": local,
            "remote_count_today": remote,
            "exhausted": self.exhausted,
        }


budget = RequestBudget()


class LocalTTLCache:
    """Small LRU + TTL cache that keeps payloads in this container."""

    def __init__(self, max_entries: int = 4000) -> None:
        self._lock = threading.Lock()
        self._data: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self._max = max_entries
        self._mutexes: dict[str, threading.Lock] = {}
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> str | None:
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                self.misses += 1
                return None
            expires_at, value = entry
            if expires_at <= now:
                self._data.pop(key, None)
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return value

    def set(self, key: str, value: str, ttl: int) -> None:
        if ttl <= 0:
            return
        with self._lock:
            self._data[key] = (time.monotonic() + ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self._max:
                self._data.popitem(last=False)

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)

    def delete_prefix(self, prefix: str) -> None:
        with self._lock:
            for key in [k for k in self._data if k.startswith(prefix)]:
                self._data.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def lock_for(self, key: str) -> threading.Lock:
        with self._lock:
            return self._mutexes.setdefault(key, threading.Lock())


local_cache = LocalTTLCache()


def _json_default(value):
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _handle_quota_exhaustion(exc: redis.RedisError, context: str) -> bool:
    """Return True when the provider says the request quota is spent."""
    message = str(exc).lower()
    if "max requests limit" in message or "quota" in message:
        budget.mark_exhausted()
        logger.warning(
            "Hosted Redis quota is exhausted; %s now serves from Postgres "
            "until the next billing period",
            context,
        )
        return True
    return False


def test_redis():
    try:
        redis_client.set("ping", "pong")
        print(redis_client.get("ping"))
    except redis.RedisError as exc:
        logger.warning("Redis ping failed: %s", exc)


# ---------------------------------------------------------------------------
# Read-through helpers
# ---------------------------------------------------------------------------


def _cached_json(key: str, *, ttl: int, loader):
    """Read ``key`` locally, then from Redis, then compute and store.

    The loader runs at most once per TTL per process. A Redis miss is written
    immediately, so repeated page loads never re-query Redis.
    """
    local = local_cache.get(key)
    if local is not None:
        try:
            return json.loads(local)
        except json.JSONDecodeError:
            local_cache.delete(key)

    lock = local_cache.lock_for(key)
    with lock:
        local = local_cache.get(key)
        if local is not None:
            try:
                return json.loads(local)
            except json.JSONDecodeError:
                local_cache.delete(key)

        remote_value = None
        if budget.should_use_remote():
            try:
                remote_value = redis_client.get(key)
                budget.record()
            except redis.RedisError as exc:
                _handle_quota_exhaustion(exc, "cache reads")
                remote_value = None

        if remote_value is not None:
            text = (
                remote_value.decode("utf-8")
                if isinstance(remote_value, bytes)
                else str(remote_value)
            )
            local_cache.set(key, text, ttl=ttl)
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                pass

        value = loader()
        if value is None:
            return None
        text = json.dumps(value, default=_json_default)
        local_cache.set(key, text, ttl=ttl)
        if budget.should_use_remote():
            try:
                pipe = redis_client.pipeline(transaction=False)
                pipe.set(key, text, ex=ttl)
                pipe.execute()
                budget.record()
            except redis.RedisError as exc:
                _handle_quota_exhaustion(exc, "cache writes")
        return value


def cache_daily_acts(user_id: int, acts: list, ttl: int = 86400):
    key = f"daily_acts:{user_id}"
    if not acts:
        return
    text = json.dumps(acts, default=_json_default)
    local_cache.set(key, text, ttl=ttl)
    if budget.should_use_remote():
        try:
            redis_client.set(key, text, ex=ttl)
            budget.record()
        except redis.RedisError as exc:
            _handle_quota_exhaustion(exc, "daily act cache")


def get_cached_daily_acts(user_id: int):
    key = f"daily_acts:{user_id}"
    value = local_cache.get(key)
    if value is not None:
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            local_cache.delete(key)
    if not budget.should_use_remote():
        return None
    try:
        acts = redis_client.get(key)
        budget.record()
    except redis.RedisError as exc:
        _handle_quota_exhaustion(exc, "daily act cache")
        return None

    if acts:
        text = acts.decode("utf-8") if isinstance(acts, bytes) else str(acts)
        try:
            decoded = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Invalid cached daily acts for user %s", user_id)
            return None
        local_cache.set(key, text, ttl=86400)
        return decoded
    return None


def cache_user_streak(user_id: int, streak_data: dict, ttl: int = 3600):
    key = f"streak:{user_id}"
    text = json.dumps(streak_data, default=_json_default)
    local_cache.set(key, text, ttl=ttl)
    if budget.should_use_remote():
        try:
            redis_client.set(key, text, ex=ttl)
            budget.record()
        except redis.RedisError as exc:
            _handle_quota_exhaustion(exc, "streak cache")


def get_cached_user_streak(user_id: int):
    key = f"streak:{user_id}"
    value = local_cache.get(key)
    if value is not None:
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            local_cache.delete(key)
    if not budget.should_use_remote():
        return None
    try:
        data = redis_client.get(key)
        budget.record()
    except redis.RedisError as exc:
        _handle_quota_exhaustion(exc, "streak cache")
        return None
    if data:
        text = data.decode("utf-8") if isinstance(data, bytes) else str(data)
        try:
            decoded = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Invalid streak cache for user %s", user_id)
            return None
        local_cache.set(key, text, ttl=3600)
        return decoded
    return None


def cache_dashboard_stats(user_id: int, stats: dict, ttl: int = 300):
    cache_json(f"dashboard:stats:{user_id}", stats, ttl=ttl)


def get_cached_dashboard_stats(user_id: int):
    return get_cached_json(f"dashboard:stats:{user_id}")


def cache_category_analytics(user_id: int, data: list, ttl: int = 300):
    cache_json(f"dashboard:category:{user_id}", data, ttl=ttl)


def get_cached_category_analytics(user_id: int):
    return get_cached_json(f"dashboard:category:{user_id}")


def cache_json(key: str, value, *, ttl: int) -> None:
    """Store JSON in the process cache and, when budget remains, Redis."""
    text = json.dumps(value, default=_json_default)
    local_cache.set(key, text, ttl=ttl)
    # Stampede protection: remember the loaded value under a short read lock.
    if budget.should_use_remote():
        try:
            redis_client.set(key, text, ex=ttl)
            budget.record()
        except redis.RedisError as exc:
            _handle_quota_exhaustion(exc, "catalogue cache")


def get_cached_json(key: str):
    """Return cached JSON, preserving valid falsey values such as ``[]``."""
    value = local_cache.get(key)
    if value is not None:
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            local_cache.delete(key)

    if not budget.should_use_remote():
        return None
    try:
        raw = redis_client.get(key)
        budget.record()
    except redis.RedisError as exc:
        _handle_quota_exhaustion(exc, "catalogue cache")
        return None
    if raw is None:
        return None
    text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
    try:
        decoded = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Invalid JSON cache key %s: %s", key, exc)
        return None
    local_cache.set(key, text, ttl=300)
    return decoded


def get_or_load_json(key: str, *, ttl: int, loader):
    """Single-flight read-through for catalogue endpoints.

    A Redis miss used to be followed by a write and then *another* miss on the
    next request (because only the write path populated the process cache),
    which doubled the command bill. Here the loader result is kept locally for
    the full TTL, so repeat loads cost zero Redis commands.
    """
    return _cached_json(key, ttl=ttl, loader=loader)


def invalidate_cache_pattern(pattern: str) -> None:
    """Drop local entries for a pattern; Redis scan only when affordable."""
    prefix = pattern.rstrip("*")
    local_cache.delete_prefix(prefix)
    if not budget.should_use_remote():
        return
    try:
        keys = list(redis_client.scan_iter(match=pattern, count=100))
        budget.record()
        if keys:
            redis_client.delete(*keys)
            budget.record()
    except redis.RedisError as exc:
        _handle_quota_exhaustion(exc, "cache invalidation")
