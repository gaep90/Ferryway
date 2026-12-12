"""The stage 6 -> stage 7 alert adapter: values a node can write are filtered."""

from ferryway_central.notify.backup_hooks import safe_code, safe_snapshot, safe_state


def test_codes_states_and_snapshots_are_filtered() -> None:
    assert safe_code("restart_unhealthy") == "restart_unhealthy"
    assert safe_code("Restart failed: see log") == "other"
    assert safe_state("exited") == "exited"
    assert safe_state("exited\\nPASSWORD=x") is None
    good = "a" * 64
    assert safe_snapshot(good) == good
    odd = safe_snapshot("not-a-snapshot password=hunter2")
    assert odd.startswith("invalid-") and len(odd) == len("invalid-") + 16
    assert "hunter2" not in odd
    assert safe_snapshot("not-a-snapshot password=hunter2") == odd  # stable: one alert
