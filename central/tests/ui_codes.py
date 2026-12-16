"""Codes the central (and the agent) send that the web interface turns into text (stage 12, P18).

``./dev ui-codes`` writes the result to ``web/src/i18n/codes.json`` (committed, like the alert
catalog of stage 7): ``{namespace: [codes]}``, sorted. ``test_ui_codes.py`` fails when the file
is stale; the web test ``codes.test.ts`` fails when a code has no message in a catalog.

Nothing here is a copied list: every code is read from the source, by one of these rules.

- Enum members (``StrEnum`` of the database models, the protocol's ``BackupFailure``), through
  the same functions the API uses where it changes them (``display_state``).
- Module constants: ``TYPE_*`` (operation types), the reason codes of ``schedule/model.py``,
  the step tuples of the backup, the destination change and the restore.
- An AST walk of the central's source (``protocol/gen`` left out), for codes written where they
  are used:
  - a failure reason: the argument right after an ``OperationStatus.<member>`` argument of any
    call, a ``reason=`` or ``failure_reason=`` keyword of such a call, and an assignment to an
    attribute ``failure_reason``;
  - a step message: the argument right after a ``StepState.<member>`` argument of any call
    (``code`` or ``code:<value>``: the code before the colon);
  - a restore failure: the reason of ``_fail_path`` and ``_finish_db`` and the values assigned
    to a local ``reason`` in ``restores/service.py``;
  - the warnings of ``_warnings`` functions (``out.append("...")``, ``WarningOut(code="...")``)
    and the warnings the drift table returns;
  - the alert delivery and heartbeat ping error codes: what ``error_code`` and the senders
    return (an f-string such as ``http_{status}`` is kept as ``http_{}``).
  A value is a string literal, either branch of a conditional expression of literals, or a
  name or attribute naming a module-level string constant of the package. Anything else (a
  code computed at run time, passed through a variable) is not seen: the rules above name the
  places where the central writes these codes.
- The agent's warning constants (Go source, ``Warn<Name> = "<code>"``): the inventory warnings
  of a node (``internal/inventory``) and the definition warnings of a stack
  (``internal/definition``).
"""

import ast
import json
import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "ferryway_central"
AGENT = Path(__file__).resolve().parents[2] / "agent" / "internal"
OUTPUT = Path(__file__).resolve().parents[2] / "web" / "src" / "i18n" / "codes.json"

CODE = re.compile(r"^[a-z][a-z0-9_.]*(\{\})?[a-z0-9_]*$")


def _sources() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(PACKAGE.rglob("*.py")):
        rel = path.relative_to(PACKAGE).as_posix()
        if rel.startswith("protocol/gen/"):
            continue
        yield rel, ast.parse(path.read_text(), filename=rel)


def _constants(modules: list[tuple[str, ast.Module]]) -> dict[str, set[str]]:
    """Module-level ``NAME = "value"`` of the package, by name (a name may have several)."""
    found: dict[str, set[str]] = defaultdict(set)
    for _rel, tree in modules:
        for node in tree.body:
            target, value = None, None
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign):
                target, value = node.target, node.value
            if (
                isinstance(target, ast.Name)
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
            ):
                found[target.id].add(value.value)
    return found


class _Values:
    def __init__(self, constants: dict[str, set[str]]) -> None:
        self.constants = constants

    def __call__(self, node: ast.expr | None) -> list[str]:
        """The codes an expression can give (see the module docstring)."""
        if node is None:
            return []
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, ast.IfExp):
            return self(node.body) + self(node.orelse)
        if isinstance(node, ast.JoinedStr):
            text = "".join(
                v.value if isinstance(v, ast.Constant) else "{}"  # type: ignore[misc]
                for v in node.values
            )
            return [text]
        name = None
        if isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, ast.Attribute):
            name = node.attr
        if name and name.isupper() and len(self.constants.get(name, ())) == 1:
            return list(self.constants[name])
        return []


def _enum_member(node: ast.expr, enum: str) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == enum
        and node.attr.isupper()
    )


def _func_name(call: ast.Call) -> str:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""


def _after_enum(
    tree: ast.AST, enum: str, values: _Values, keywords: Iterable[str] = ()
) -> list[str]:
    out: list[str] = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        args = call.args
        hit = False
        for i, arg in enumerate(args):
            if _enum_member(arg, enum):
                hit = True
                if i + 1 < len(args):
                    out += values(args[i + 1])
        if hit:
            out += [v for k in call.keywords if k.arg in keywords for v in values(k.value)]
    return out


def _assigned_attr(tree: ast.AST, attr: str, values: _Values) -> list[str]:
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and target.attr == attr:
                    out += values(node.value)
        elif isinstance(node, ast.Call):
            out += [v for k in node.keywords if k.arg == attr for v in values(k.value)]
    return out


def _assigned_name(tree: ast.AST, name: str, values: _Values) -> list[str]:
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    out += values(node.value)
                elif isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                    for t, v in zip(target.elts, node.value.elts, strict=False):
                        if (
                            isinstance(t, ast.Attribute | ast.Name)
                            and getattr(t, "attr", getattr(t, "id", "")) == name
                        ):
                            out += values(v)
    return out


def _call_arg(tree: ast.AST, func: str, index: int, values: _Values) -> list[str]:
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _func_name(node) == func and len(node.args) > index:
            out += values(node.args[index])
    return out


def _functions(tree: ast.AST, name: str) -> list[ast.AST]:
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == name
    ]


def _appended(tree: ast.AST, values: _Values) -> list[str]:
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _func_name(node) == "append" and node.args:
            out += values(node.args[0])
        if isinstance(node, ast.Call) and _func_name(node) == "WarningOut":
            out += [v for k in node.keywords if k.arg == "code" for v in values(k.value)]
    return out


def _returned(tree: ast.AST, values: _Values) -> list[str]:
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Return) and node.value is not None:
            out += values(node.value)
            if isinstance(node.value, ast.Tuple):
                for elt in node.value.elts:
                    if isinstance(elt, ast.List):
                        for item in elt.elts:
                            out += values(item)
        if isinstance(node, ast.Call) and _func_name(node) in ("Result", "PingResult"):
            for arg in node.args:
                out += values(arg)
    return out


def _go_constants(folder: Path, prefix: str) -> list[str]:
    pattern = re.compile(rf'\b{prefix}[A-Za-z0-9]*\s*=\s*"([a-z][a-z0-9_]*)"')
    out: list[str] = []
    for path in sorted(folder.rglob("*.go")):
        if path.name.endswith("_test.go"):
            continue
        out += pattern.findall(path.read_text())
    return out


def _section_constants(rel: str, tree: ast.Module, marker: str) -> list[str]:
    """The string constants of a module that follow the comment line holding ``marker``, up
    to the first statement that is neither such a constant nor its docstring."""
    lines = (PACKAGE / rel).read_text().splitlines()
    start = next(i for i, line in enumerate(lines, 1) if marker in line)
    out: list[str] = []
    for node in tree.body:
        if node.lineno <= start:
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue  # the docstring of the constant above
        if not (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            break
        out.append(node.value.value)
    return out


def collect() -> dict[str, list[str]]:
    from ferryway_central.backup import model as backup_model
    from ferryway_central.db import (
        models,
        models_alerts,
        models_destinations,
        models_maintenance,
        models_operations,
        models_restore,
        models_schedules,
    )
    from ferryway_central.maintenance import service as maintenance
    from ferryway_central.moves import service as moves
    from ferryway_central.notify.events import EventId, Severity
    from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
    from ferryway_central.restores import model as restore_model

    modules = list(_sources())
    by_rel = dict(modules)
    values = _Values(_constants(modules))
    codes: dict[str, list[str]] = defaultdict(list)

    # Operations (Activity).
    for name, found in _constants(modules).items():
        if re.fullmatch(r"TYPE_[A-Z_]+", name):
            codes["operation_types"] += found
    codes["operation_states"] += [
        backup_model.display_state(s.value) for s in models.OperationStatus
    ]
    codes["step_names"] += [
        *backup_model.STEPS,
        *(name for name, _ in moves.STEPS),
        *(name for name, _ in maintenance.CHILD_STEPS),
    ]
    codes["step_states"] += [s.value for s in models_operations.StepState]
    # A backup result's NONE (and UNSPECIFIED) becomes ``failed`` or ``timed_out``.
    codes["operation_reasons"] += [
        backup_model.failure_code(v)
        for v in pb.BackupFailure.values()
        if v not in (pb.BACKUP_FAILURE_UNSPECIFIED, pb.BACKUP_FAILURE_NONE)
    ]
    for _rel, tree in modules:
        codes["operation_reasons"] += _after_enum(
            tree, "OperationStatus", values, ("reason", "failure_reason")
        )
        codes["operation_reasons"] += _assigned_attr(tree, "failure_reason", values)
        codes["step_messages"] += [
            v.split(":", 1)[0] for v in _after_enum(tree, "StepState", values)
        ]
    codes["copy_kinds"] += [k.value for k in models_operations.CopyKind]

    # Restores.
    restores = by_rel["restores/service.py"]
    codes["restore_failures"] += _call_arg(restores, "_fail_path", 1, values)
    codes["restore_failures"] += _assigned_name(restores, "reason", values)
    for call in ast.walk(restores):
        if isinstance(call, ast.Call) and _func_name(call) == "_finish_db":
            codes["restore_failures"] += _after_enum(call, "OperationStatus", values)
    codes["restore_steps"] += [s for steps in restore_model.STEPS.values() for s in steps]
    codes["restore_modes"] += [m.value for m in models_restore.RestoreMode]

    # Rounds (stage 8).
    codes["schedule_reasons"] += _section_constants(
        "schedule/model.py", by_rel["schedule/model.py"], "--- reason codes"
    )
    codes["run_statuses"] += [s.value for s in models_schedules.RunStatus]
    codes["item_states"] += [s.value for s in models_schedules.ItemState]
    codes["lane_states"] += [s.value for s in models_schedules.LaneState]
    codes["ping_statuses"] += [s.value for s in models_schedules.PingStatus]
    # A ping's error is what ``notify/ping.py`` returns, or the senders' ``error_code``.
    senders_codes = _returned(_functions(by_rel["notify/senders.py"], "error_code")[0], values)
    codes["ping_errors"] += _returned(by_rel["notify/ping.py"], values) + senders_codes
    codes["delivery_errors"] += _returned(by_rel["notify/senders.py"], values)
    for fn in _functions(by_rel["api/schedules.py"], "_warnings"):
        codes["schedule_warnings"] += _appended(fn, values)

    # Alerts (stage 7).
    codes["alert_events"] += [e.value for e in EventId]
    codes["severities"] += [s.value for s in Severity]
    codes["delivery_statuses"] += [s.value for s in models_alerts.DeliveryStatus]
    codes["channel_kinds"] += [k.value for k in models_alerts.ChannelKind]

    # Nodes and stacks (agent warnings, stage 3 and 4).
    codes["node_warnings"] += _go_constants(AGENT / "inventory", "Warn")
    codes["stack_warnings"] += _go_constants(AGENT / "definition", "Warn")
    codes["stack_warnings"] += _returned(by_rel["definitions/drift.py"], values)
    codes["stack_warnings"] += _appended(by_rel["definitions/process.py"], values)

    # Destinations (stage 5).
    codes["destination_kinds"] += [k.value for k in models_destinations.DestinationKind]
    codes["destination_statuses"] += [s.value for s in models_destinations.DestinationStatus]
    codes["repository_statuses"] += [s.value for s in models_destinations.RepositoryStatus]
    for fn in _functions(by_rel["api/destinations.py"], "_warnings"):
        codes["destination_warnings"] += _appended(fn, values)

    # Maintenance (stage 9).
    codes["check_outcomes"] += [o.value for o in models_maintenance.CheckOutcome]
    codes["prune_outcomes"] += [o.value for o in models_maintenance.PruneOutcome]
    codes["pass_triggers"] += [t.value for t in models_maintenance.PassTrigger]
    codes["pass_states"] += [s.value for s in models_maintenance.PassState]

    # Users and audit.
    codes["roles"] += [r.value for r in models.Role]
    codes["audit_outcomes"] += [o.value for o in models.Outcome]

    return {ns: sorted({c for c in found if CODE.match(c)}) for ns, found in sorted(codes.items())}


def render() -> str:
    return json.dumps(collect(), indent=2) + "\n"


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else OUTPUT
    target.write_text(render())
    print(f"wrote {target}")
