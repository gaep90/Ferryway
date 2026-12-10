import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from ferryway_central import ids


def test_version_and_variant() -> None:
    value = ids.uuid7()
    assert value.version == 7
    assert value.variant == uuid.RFC_4122


def test_strictly_increasing() -> None:
    values = [ids.uuid7() for _ in range(20000)]
    assert values == sorted(values)
    assert len(set(values)) == len(values)


def test_embedded_time() -> None:
    before = datetime.now(UTC) - timedelta(milliseconds=2)
    value = ids.uuid7()
    assert before <= ids.uuid7_time(value) <= datetime.now(UTC) + timedelta(milliseconds=2)


def test_time_rejects_other_versions() -> None:
    with pytest.raises(ValueError):
        ids.uuid7_time(uuid.uuid4())


def test_frozen_and_backwards_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    now = time.time_ns()
    monkeypatch.setattr(ids.time, "time_ns", lambda: now)
    first = [ids.uuid7() for _ in range(100)]
    monkeypatch.setattr(ids.time, "time_ns", lambda: now - 10_000_000_000)
    later = [ids.uuid7() for _ in range(100)]
    assert first + later == sorted(first + later)


def test_counter_overflow_moves_to_next_millisecond(monkeypatch: pytest.MonkeyPatch) -> None:
    now = time.time_ns() + 50_000_000_000
    monkeypatch.setattr(ids.time, "time_ns", lambda: now)
    a = ids.uuid7()
    monkeypatch.setattr(ids, "_counter", ids._COUNTER_MAX)
    b = ids.uuid7()
    assert b > a
    assert (b.int >> 80) == (a.int >> 80) + 1
