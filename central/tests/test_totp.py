from datetime import UTC, datetime, timedelta

import pyotp

from ferryway_central.security import totp

T0 = datetime(2026, 12, 10, 12, 0, 1, tzinfo=UTC)  # 1 s into a step


def test_secret_and_uri() -> None:
    secret = totp.new_secret()
    assert len(secret) == 32 and secret != totp.new_secret()
    uri = totp.provisioning_uri(secret, "user-example")
    assert uri.startswith("otpauth://totp/Ferryway:user-example?")
    assert f"secret={secret}" in uri and "issuer=Ferryway" in uri


def test_codes_match_rfc6238_reference() -> None:
    secret = totp.new_secret()
    assert totp.code_at(secret, T0) == pyotp.TOTP(secret).at(T0)


def test_window_and_replay() -> None:
    secret = totp.new_secret()
    step = totp.step_at(T0)
    code = totp.code_at(secret, T0)
    assert totp.match_step(secret, code, T0, None) == step
    assert totp.match_step(secret, f" {code[:3]} {code[3:]} ", T0, None) == step
    # One step later or earlier is still accepted; two steps are not.
    assert totp.match_step(secret, code, T0 + timedelta(seconds=30), None) == step
    assert totp.match_step(secret, code, T0 - timedelta(seconds=30), None) == step
    assert totp.match_step(secret, code, T0 + timedelta(seconds=60), None) is None
    # Replay: the step must be newer than the last one used.
    assert totp.match_step(secret, code, T0, step) is None
    assert totp.match_step(secret, code, T0, step - 1) == step
    later = totp.code_at(secret, T0 + timedelta(seconds=30))
    assert totp.match_step(secret, later, T0, step) == step + 1


def test_rejects_malformed_codes() -> None:
    secret = totp.new_secret()
    for bad in ("", "12345", "1234567", "abcdef", "12 34 5x"):
        assert totp.match_step(secret, bad, T0, None) is None
        assert totp.normalize_code(bad) is None


def test_recovery_codes() -> None:
    codes = totp.new_recovery_codes()
    assert len(codes) == totp.RECOVERY_CODE_COUNT == 10
    assert len(set(codes)) == 10
    for code in codes:
        assert len(code) == 19 and code.count("-") == 3
        compact = totp.normalize_recovery_code(code)
        assert compact == code.replace("-", "")
        assert totp.normalize_recovery_code(code.lower().replace("-", " ")) == compact
    assert totp.normalize_recovery_code("123456") is None
    assert totp.normalize_recovery_code("ABCD-EFGH") is None
