from datetime import UTC, datetime, timedelta

import pytest

from ferryway_central.auth.ratelimit import FailureLimiter, client_key


class _Now:
    def __init__(self) -> None:
        self.value = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value


def test_limit_and_window() -> None:
    now = _Now()
    limiter = FailureLimiter(3, timedelta(minutes=15), now=now)
    for _ in range(3):
        assert not limiter.blocked("192.0.2.1")
        limiter.add("192.0.2.1")
    assert limiter.blocked("192.0.2.1")
    assert not limiter.blocked("192.0.2.2")
    now.value += timedelta(minutes=15, seconds=1)
    assert not limiter.blocked("192.0.2.1")
    assert len(limiter) == 0  # expired entries are dropped


def test_memory_is_bounded() -> None:
    now = _Now()
    limiter = FailureLimiter(5, timedelta(minutes=15), max_clients=100, now=now)
    for i in range(1000):
        limiter.add(f"10.{i // 250}.{i % 250}.1")
    assert 90 <= len(limiter) <= 100
    # The most recent failures are kept.
    assert "10.3.249.1" in limiter._failures
    for _ in range(10):
        limiter.add("203.0.113.1")
    assert len(limiter._failures["203.0.113.1"]) == 5  # never more than the limit per address
    now.value += timedelta(hours=1)
    for i in range(10, 20):
        limiter.add(f"203.0.113.{i}")
    # Past the bound, expired entries are pruned first.
    assert set(limiter._failures) <= {f"203.0.113.{i}" for i in range(10, 20)}


def test_blocked_clients_are_never_forgotten() -> None:
    now = _Now()
    limiter = FailureLimiter(2, timedelta(minutes=15), max_clients=10, now=now)
    for _ in range(2):
        limiter.add("192.0.2.1")
    assert limiter.blocked("192.0.2.1")
    # Flooding the table with new addresses does not unblock the first one.
    for i in range(500):
        limiter.add(f"198.51.100.{i % 250}" if i < 250 else f"203.0.113.{i % 250}")
    assert limiter.blocked("192.0.2.1")
    assert len(limiter) <= 10
    # A table full of blocked clients: new clients only count towards the total.
    for i in range(20):
        limiter.add(f"10.0.0.{i}")
        limiter.add(f"10.0.0.{i}")
    assert len(limiter) <= 10
    assert limiter.blocked("192.0.2.1")


def test_ipv6_clients_grouped_by_64() -> None:
    now = _Now()
    limiter = FailureLimiter(3, timedelta(minutes=15), now=now)
    for host in ("2001:db8:1:2::1", "2001:db8:1:2::2", "2001:db8:1:2:ffff::9"):
        limiter.add(host)
    assert limiter.blocked("2001:db8:1:2::abcd")
    assert not limiter.blocked("2001:db8:1:3::1")
    assert client_key("2001:db8:1:2::1") == "2001:db8:1:2::/64"
    assert client_key("::ffff:192.0.2.7") == "192.0.2.7"
    assert client_key("192.0.2.7") == "192.0.2.7"
    assert client_key(None) == "unknown"
    assert client_key("testclient") == "testclient"


def test_global_limit(caplog: pytest.LogCaptureFixture) -> None:
    now = _Now()
    limiter = FailureLimiter(5, timedelta(minutes=15), global_max=10, name="test failures", now=now)
    for i in range(9):
        limiter.add(f"198.51.100.{i}")
    assert not limiter.globally_blocked()
    assert not limiter.blocked("192.0.2.1")
    limiter.add("198.51.100.200")
    assert limiter.globally_blocked()
    assert limiter.blocked("192.0.2.1")  # every client, even one without failures
    assert any("10 test failures" in r.getMessage() for r in caplog.records)
    now.value += timedelta(minutes=15, seconds=1)
    assert not limiter.blocked("192.0.2.1")
