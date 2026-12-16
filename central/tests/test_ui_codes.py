"""``web/src/i18n/codes.json`` is the output of ``tests/ui_codes.py`` (P18): regenerate it with
``./dev ui-codes`` after a change of the codes the central or the agent sends."""

import json

import pytest

from tests import ui_codes


@pytest.mark.skipif(not ui_codes.OUTPUT.exists(), reason="the web folder is not checked out")
def test_codes_json_is_fresh() -> None:
    assert ui_codes.OUTPUT.read_text() == ui_codes.render(), "run ./dev ui-codes"


def test_codes_are_read_from_the_source() -> None:
    codes = ui_codes.collect()
    # One code of each kind of rule (enum, constant, AST walk, agent source), as controls.
    assert "waiting" in codes["operation_states"]
    assert "destination.change" in codes["operation_types"]
    assert "restart_unhealthy" in codes["operation_reasons"]  # protocol enum
    assert "inventory_incomplete" in codes["operation_reasons"]  # after OperationStatus
    assert "central_checks" in codes["step_messages"]  # after StepState
    assert "data_refused" in codes["restore_failures"]  # local ``reason``
    assert "central_off" in codes["schedule_reasons"]
    assert "http_{}" in codes["delivery_errors"]
    assert "own_container_not_found" in codes["node_warnings"]  # Go constant
    assert "compose_version_differs" in codes["stack_warnings"]
    assert "plain_ftp" in codes["destination_warnings"]
    for name, found in codes.items():
        assert found == sorted(set(found)), name
        assert "none" not in found or name in ("ping_statuses",), name
    json.dumps(codes)
