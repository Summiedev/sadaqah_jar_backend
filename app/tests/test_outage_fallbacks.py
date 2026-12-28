"""Regression guards for broker/Redis outages.

A hosted Redis that is unreachable or over quota must not lock every user out
of login, or silently stop reminder scheduling.
"""

import redis

from app.core import broker_fallback, rate_limit


def _raise_redis_error(*_args, **_kwargs):
    raise redis.ConnectionError("redis unavailable")


def test_rate_limit_falls_back_to_local_window(monkeypatch):
    rate_limit._LOCAL_WINDOWS.clear()
    monkeypatch.setattr(rate_limit, "_redis_unhealthy_until", 0.0)
    monkeypatch.setattr(
        rate_limit, "_get_script", lambda: _raise_redis_error
    )

    key = "auth:test:fallback"
    allowed = [
        rate_limit.check_rate_limit_key(key, limit=3, period=60, fail_open=False)
        for _ in range(4)
    ]

    assert allowed == [True, True, True, False]
    # The breaker stops us paying a Redis round-trip for every auth request
    # while the backend is unhealthy.
    assert rate_limit._redis_unhealthy_until > 0


def test_rate_limit_local_window_expires(monkeypatch):
    rate_limit._LOCAL_WINDOWS.clear()
    monkeypatch.setattr(rate_limit, "_redis_unhealthy_until", 0.0)
    monkeypatch.setattr(
        rate_limit, "_get_script", lambda: _raise_redis_error
    )

    key = "auth:test:expiry"
    assert rate_limit.check_rate_limit_key(key, limit=1, period=60)
    assert not rate_limit.check_rate_limit_key(key, limit=1, period=60)

    # Age the recorded hit past the window instead of sleeping.
    window = rate_limit._LOCAL_WINDOWS[key]
    window[0] -= 61
    assert rate_limit.check_rate_limit_key(key, limit=1, period=60)


def test_run_or_enqueue_runs_inline_when_broker_fails(monkeypatch):
    calls = {}

    class FakeTask:
        name = "fake.task"

        def apply_async(self, **kwargs):
            raise ConnectionError("broker down")

        def run(self, value):
            calls["value"] = value

    mode = broker_fallback.run_or_enqueue(
        FakeTask(), 42, queue="reminders", background=False
    )

    assert mode == "ran"
    assert calls["value"] == 42
