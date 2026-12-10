from datetime import UTC, datetime, timedelta

import pytest

from ferryway_central.setup.code import (
    FAILURE_WINDOW,
    GLOBAL_MAX_FAILURES,
    MAX_FAILURES,
    SetupCodeGate,
    SetupCodeRateLimitedError,
    WrongSetupCodeError,
)


class _Now:
    def __init__(self) -> None:
        self.value = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value


def test_generate_format_and_check() -> None:
    gate, code = SetupCodeGate.generate()
    groups = code.split("-")
    assert len(groups) == 7 and all(len(g) == 4 for g in groups[:-1]) and len(groups[-1]) == 2
    gate.check("192.0.2.1", code)
    gate.check("192.0.2.1", code.lower().replace("-", " "))
    assert SetupCodeGate.generate()[1] != code
    assert "Gate" in repr(gate) and code not in repr(gate)


def test_wrong_codes_limited_per_address() -> None:
    now = _Now()
    gate, code = SetupCodeGate.generate()
    gate = SetupCodeGate(code, now=now)
    wrong = "AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AA"
    for supplied in (None, "", "not-a-code", wrong, code[:-1]):
        with pytest.raises(WrongSetupCodeError):
            gate.check("192.0.2.1", supplied)
    assert MAX_FAILURES == 5
    with pytest.raises(SetupCodeRateLimitedError) as err:
        gate.check("192.0.2.1", wrong)
    assert err.value.status == 429
    # The right code is accepted even from a blocked address.
    gate.check("192.0.2.1", code)
    with pytest.raises(WrongSetupCodeError):
        gate.check("192.0.2.2", wrong)  # another address is not affected
    now.value += FAILURE_WINDOW + timedelta(seconds=1)
    with pytest.raises(WrongSetupCodeError):
        gate.check("192.0.2.1", wrong)


def test_wrong_codes_limited_in_total() -> None:
    now = _Now()
    _gate, code = SetupCodeGate.generate()
    gate = SetupCodeGate(code, now=now)
    wrong = "AAAA-AAAA-AAAA-AAAA-AAAA-AAAA-AA"
    for i in range(GLOBAL_MAX_FAILURES):
        with pytest.raises(WrongSetupCodeError):
            gate.check(f"10.0.{i // 200}.{i % 200}", wrong)
    with pytest.raises(SetupCodeRateLimitedError):
        gate.check("192.0.2.99", wrong)
    gate.check("192.0.2.99", code)


def test_invalidate() -> None:
    gate, code = SetupCodeGate.generate()
    assert gate.active
    gate.invalidate()
    assert not gate.active
    with pytest.raises(WrongSetupCodeError):
        gate.check("192.0.2.1", code)


def test_rejects_invalid_initial_code() -> None:
    with pytest.raises(ValueError, match="invalid"):
        SetupCodeGate("nope")
