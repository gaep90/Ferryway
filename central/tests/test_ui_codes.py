"""``web/src/i18n/codes.json`` is the output of ``tests/ui_codes.py`` (P18): regenerate it with
``./dev ui-codes`` after a change of the codes the central or the agent sends."""

import ast
import json

import pytest

from tests import ui_codes


@pytest.mark.skipif(not ui_codes.OUTPUT.exists(), reason="the web folder is not checked out")
def test_codes_json_is_fresh() -> None:
    assert ui_codes.OUTPUT.read_text() == ui_codes.render(), "run ./dev ui-codes"


def test_an_api_error_code_the_walk_cannot_read_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    source = """
def refuse(err, late):
    code = "too_late" if late else err.code
    raise StackError("no", code=code)
"""
    modules = [*ui_codes._sources(), ("stacks/errors.py", ast.parse(source))]
    values = ui_codes._Values(ui_codes._constants(modules))
    monkeypatch.setitem(ui_codes.API_AREAS, "stacks/", "stacks")
    with pytest.raises(ValueError, match=r"cannot read.*stacks/errors.py:4 in refuse"):
        ui_codes.api_errors(modules, values)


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
    assert "name_taken" in codes["api_errors_nodes"]  # ``code=`` of a domain error
    assert "test_failed" in codes["api_errors_destinations"]  # written in an answer
    assert "setup_code_wrong" in codes["api_errors_access"]  # class attribute
    assert "url_invalid" in codes["api_errors_portainer"]  # fixed by a subclass
    assert "challenge_gone" in codes["api_errors_access"]  # passed on (PASSED_ON)
    assert "hold_not_found" in codes["stack_operation_reasons"]  # protocol enum
    assert "used_outside_stack" in codes["restore_operation_reasons"]
    assert {"claim_closed", "origin_moved", "outcome_lost"} <= set(codes["child_problems"])
    assert "copy_pinned" in codes["api_errors_maintenance"]  # returned by another function
    assert "repository_missing" in codes["operation_reasons"]  # a StorageError's
    assert "stack_moved" in codes["operation_reasons"]  # returned by _recheck
    assert {"snapshot_reused", "copy_incomplete"} <= set(codes["backup_warnings"])  # both sides
    for name, found in codes.items():
        assert found == sorted(set(found)), name
        assert "none" not in found or name in ("ping_statuses",), name
    json.dumps(codes)
