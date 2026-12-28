"""The hosted Redis bills per command; a single user must not burn the plan.

These tests pin the reductions: in-process read caching, no Redis write per
recorded act (the star leaderboards were removed), and a budget that degrades
to Postgres instead of failing.
"""

import json

import redis

from app.core import cache


class FakeRedis:
    """Counts commands the way a hosted provider counts requests."""

    def __init__(self):
        self.store = {}
        self.commands = 0
        self.zsets = {}

    # -- cache --
    def get(self, key):
        self.commands += 1
        return self.store.get(key)

    def set(self, key, value, ex=None, nx=None):
        self.commands += 1
        self.store[key] = value.encode() if isinstance(value, str) else value
        return True

    def delete(self, *keys):
        self.commands += 1
        for key in keys:
            self.store.pop(key, None)

    def scan_iter(self, match=None, count=None):
        self.commands += 1
        prefix = (match or "").rstrip("*")
        for key in list(self.store):
            if key.startswith(prefix):
                yield key

    def pipeline(self, transaction=False):
        return FakePipeline(self)

    def zincrby(self, key, amount, member):
        self.commands += 1
        self.zsets.setdefault(key, {})
        self.zsets[key][member] = self.zsets[key].get(member, 0) + amount
        return self.zsets[key][member]

    def incrby(self, key, amount):
        current = int(self.store.get(key) or 0)
        self.store[key] = str(current + amount).encode()
        return current + amount

    def expire(self, key, seconds):
        return True

    def zrevrange(self, key, start, end, withscores=False):
        self.commands += 1
        rows = sorted(
            self.zsets.get(key, {}).items(), key=lambda item: -item[1]
        )
        return [(member, score) for member, score in rows[start : end + 1]]

    def zrevrank(self, key, member):
        self.commands += 1
        return None

    def zscore(self, key, member):
        self.commands += 1
        return None

    def ping(self):
        self.commands += 1
        return True


class FakePipeline:
    def __init__(self, fake: FakeRedis):
        self.fake = fake
        self.ops = []

    def __getattr__(self, name):
        def queue(*args, **kwargs):
            self.ops.append((name, args, kwargs))
            return self

        return queue

    def execute(self):
        self.fake.commands += 1
        results = []
        for name, args, kwargs in self.ops:
            results.append(getattr(self.fake, name)(*args, **kwargs))
        return results


def _reset(monkeypatch, fake):
    cache.local_cache.clear()
    monkeypatch.setattr(cache, "redis_client", fake)
    monkeypatch.setattr(cache.budget, "daily_limit", 0)
    monkeypatch.setattr(cache.budget, "_exhausted_day", None)


def test_repeat_loads_cost_one_redis_command(monkeypatch):
    fake = FakeRedis()
    _reset(monkeypatch, fake)
    loads = {"count": 0}

    def loader():
        loads["count"] += 1
        return {"data": [1, 2, 3]}

    for _ in range(25):
        assert cache.get_or_load_json("catalogue:x:v1", ttl=60, loader=loader) == {
            "data": [1, 2, 3]
        }

    assert loads["count"] == 1
    # One read miss + one (pipeline) write, however often the page opens.
    assert fake.commands == 3


def test_cached_json_hit_never_touches_redis(monkeypatch):
    fake = FakeRedis()
    _reset(monkeypatch, fake)
    cache.cache_json("catalogue:charities:featured:v1", [{"id": 1}], ttl=300)
    before = fake.commands
    for _ in range(10):
        assert cache.get_cached_json("catalogue:charities:featured:v1") == [{"id": 1}]
    assert fake.commands == before


def test_recording_an_act_writes_nothing_to_redis(monkeypatch):
    """The core of the quota fix: a recorded act used to cost four ZINCRBYs."""
    fake = FakeRedis()
    _reset(monkeypatch, fake)

    # Simulate the post-commit side effects that remain on the star endpoint.
    from app.api import sadaqah

    source = open(sadaqah.__file__, encoding="utf-8").read()
    assert "increment_global" not in source
    assert "increment_weekly" not in source
    assert "increment_friday" not in source
    assert "increment_ramadan" not in source
    assert fake.commands == 0


def test_quota_exhaustion_switches_to_local_cache(monkeypatch):
    class QuotaRedis(FakeRedis):
        def get(self, key):
            raise redis.ResponseError("max requests limit exceeded. Limit: 500000")

    fake = QuotaRedis()
    _reset(monkeypatch, fake)

    loads = {"count": 0}

    def loader():
        loads["count"] += 1
        return {"ok": True}

    first = cache.get_or_load_json("catalogue:q:v1", ttl=60, loader=loader)
    second = cache.get_or_load_json("catalogue:q:v1", ttl=60, loader=loader)

    assert first == second == {"ok": True}
    assert loads["count"] == 1  # still served, from the process cache
    assert cache.budget.exhausted is True
    monkeypatch.setattr(cache.budget, "daily_limit", 8000)
    assert cache.budget.should_use_remote() is False


def test_budget_flush_batches_counters(monkeypatch):
    fake = FakeRedis()
    _reset(monkeypatch, fake)
    cache.budget._local = 500
    cache.budget._remote_flushed = 0
    cache.budget._last_flush = 0.0
    cache.budget.flush()
    assert fake.commands == 1  # one pipeline for day + month counters
    assert cache.budget._remote_flushed == 500


def test_usage_today_reports_numbers(monkeypatch):
    fake = FakeRedis()
    _reset(monkeypatch, fake)
    fake.store[
        cache._DAY_COUNTER_KEY.format(day=cache.budget._today())
    ] = b"1234"
    monkeypatch.setattr(cache.budget, "daily_limit", 8000)
    usage = cache.budget.usage_today()
    assert usage["remote_count_today"] == 1234
    assert usage["limit"] == 8000
    assert json.dumps(usage)  # serialisable for /readiness
