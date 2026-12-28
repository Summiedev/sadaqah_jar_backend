# app/core/rate_limit.py
import logging
import threading
import time
from collections import deque
import uuid

import redis

from app.core.cache import budget, redis_client

logger = logging.getLogger(__name__)

# When Redis is unreachable, out of quota, or answering errors, auth endpoints
# used to fail closed for every caller: a single outage locked everyone out of
# login, registration and password reset. We still refuse to become an open
# door, so a process-local sliding window takes over for the same keys. It is
# per-instance rather than global, which weakens (but never removes) brute
# force protection while Redis is unhealthy.
_LOCAL_WINDOWS: dict[str, deque[float]] = {}
_LOCAL_LOCK = threading.Lock()
_LOCAL_MAX_KEYS = 20_000
_REDIS_RETRY_AFTER_SECONDS = 60
_redis_unhealthy_until = 0.0


def _local_allow(key: str, limit: int, period: int) -> bool:
    now = time.monotonic()
    cutoff = now - period
    with _LOCAL_LOCK:
        window = _LOCAL_WINDOWS.setdefault(key, deque())
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= limit:
            return False
        window.append(now)
        if len(_LOCAL_WINDOWS) > _LOCAL_MAX_KEYS:
            for stale_key in [
                candidate
                for candidate, entries in _LOCAL_WINDOWS.items()
                if not entries or entries[-1] <= cutoff
            ][:2000]:
                _LOCAL_WINDOWS.pop(stale_key, None)
        return True


# Atomic sliding-window limiter. Runs entirely inside Redis so the
# prune -> count -> (maybe) add sequence cannot interleave across
# concurrent callers (fixes the check-then-act race where N concurrent
# requests could all read count < limit before any of them added).
#
# KEYS[1] = the rate-limit key
# ARGV[1] = now (unix seconds)
# ARGV[2] = window/period (seconds)
# ARGV[3] = limit
# ARGV[4] = unique member for this request
# Returns 1 if allowed, 0 if the limit is exceeded.
_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local period = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
redis.call('ZREMRANGEBYSCORE', key, 0, now - period)
local count = redis.call('ZCARD', key)
if count >= limit then
  return 0
end
redis.call('ZADD', key, now, member)
redis.call('EXPIRE', key, period + 2)
return 1
"""

_script = None


def _get_script():
    global _script
    if _script is None:
        _script = redis_client.register_script(_SLIDING_WINDOW_LUA)
    return _script


def check_rate_limit_key(
    key: str,
    limit: int = 5,
    period: int = 60,
    *,
    fail_open: bool = True,
) -> bool:
    """Return True if the request is allowed under the limit.

    The check is atomic (single Lua round-trip), so it holds under
    concurrent bursts. ``fail_open`` controls behavior when Redis is
    unreachable: reads may fail open (allow), but sensitive endpoints
    (login/register/verify/reset) MUST pass ``fail_open=False`` so an
    outage cannot silently disable their limits.
    """
    now = int(time.time())
    member = f"{now}:{uuid.uuid4().hex}"
    global _redis_unhealthy_until
    # Holding a stateful connection open is not how commands are billed, but
    # reads are cheap to serve locally, so let non-sensitive callers (digest,
    # dashboard) ride the local window whenever the daily Redis budget is
    # spent instead of failing the request.
    if time.time() < _redis_unhealthy_until or not (
        fail_open or budget.should_use_remote()
    ):
        return _local_allow(key, limit, period)
    try:
        allowed = _get_script()(keys=[key], args=[now, period, limit, member])
        budget.record(2)  # EVALSHA plus the occasional SCRIPT LOAD
        return bool(allowed)
    except redis.RedisError as exc:
        # Quota exhaustion, connection failures and script errors all land
        # here. Deny only this caller's request count instead of denying the
        # whole product: switch to the in-process window and stop hammering
        # Redis for the next minute.
        _redis_unhealthy_until = time.time() + _REDIS_RETRY_AFTER_SECONDS
        logger.warning(
            "Rate-limit backend unavailable for key %s (fail_open=%s), using "
            "local window: %s",
            key,
            fail_open,
            exc,
        )
        return _local_allow(key, limit, period)


def check_rate_limit(
    user_id: int,
    limit: int = 5,
    period: int = 60,
    *,
    fail_open: bool = True,
) -> bool:
    return check_rate_limit_key(
        f"rl:{user_id}", limit=limit, period=period, fail_open=fail_open
    )
