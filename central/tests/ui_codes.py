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
  - an API error code: the ``code=`` of every construction of a domain error (the exceptions
    ``api/errors.py`` answers with a code, and their subclasses), the ``code`` of an error class
    that sets it itself, and a ``"code": "..."`` written in an answer of ``api/``. They are
    grouped by area (``API_AREAS``: the module that raises them, which decides the helper the
    screens use). A code that is neither a literal nor resolved by the rules below fails the
    walk unless its place is listed in ``PASSED_ON`` with where the value comes from;
  - the codes a backup that could not be prepared ends with (``PrepareFailedError``,
    ``StorageError`` and the reasons ``_recheck`` returns): they are failure reasons;
  - the warnings of a backup result: the string literals of the lists stored in ``warnings``
    (``backup/service.py``) and, in the agent's Go source, those appended to a ``warnings``
    list (``dependency_cycle:<names>``: the code before the colon).
  A value is a string literal, either branch of a conditional expression of literals, or a
  name or attribute naming a module-level string constant of the package. Anything else (a
  code computed at run time, passed through a variable) is not seen: the rules above name the
  places where the central writes these codes.
  - maintenance reasons, restore checks (message keys ``restore.checks.<id>``), route reasons,
    catalog copy errors and catalog differences: see the function named after each.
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


def _enum_value(node: ast.expr) -> str:
    """The member an attribute names (``CheckOutcome.ERRORS`` -> ``ERRORS``)."""
    return node.attr if isinstance(node, ast.Attribute) else ""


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


# Module of the central (longest prefix wins) -> area of the API errors it raises. The web test
# names the helper that turns each area's codes into text.
API_AREAS = {
    "api/auth.py": "access",
    "api/users.py": "access",
    "api/oidc.py": "access",
    "api/setup.py": "access",
    "api/deps.py": "access",
    "auth/": "access",
    "security/": "access",
    "setup/": "access",
    "api/recovery.py": "recovery",
    "recovery/": "recovery",
    "api/nodes.py": "nodes",
    "api/node_settings.py": "nodes",
    "nodes/": "nodes",
    "api/portainer.py": "portainer",
    "api/portainer_backups.py": "portainer",
    "portainer/": "portainer",
    "api/stacks.py": "stacks",
    "definitions/": "stacks",
    "operations/": "stacks",
    "api/alerts.py": "alerts",
    "notify/": "alerts",
    "api/destinations.py": "destinations",
    "destinations/": "destinations",
    "moves/": "destinations",
    "api/backups.py": "backup",
    "api/operations.py": "backup",
    "backup/": "backup",
    "api/schedules.py": "schedules",
    "schedule/": "schedules",
    "api/maintenance.py": "maintenance",
    "maintenance/": "maintenance",
    "api/restores.py": "restores",
    "restores/": "restores",
    "api/restore_tests.py": "restore_tests",
    "restoretest/": "restore_tests",
    "agentupdate/": "agent_update",
    "api/browse.py": "browse",
    "browse/": "browse",
    "api/seconds.py": "second_destination",
    "seconds/": "second_destination",
    "api/migrations.py": "migration",
    "migration/": "migration",
}
# (module, function) that builds a domain error with a code computed elsewhere: where the code
# comes from (``_passed_codes`` reads it). A place that no longer passes a code on fails the walk.
PASSED_ON: dict[tuple[str, str], str] = {
    ("api/maintenance.py", "_refused"): "the constructions of MaintenanceError",
    ("api/maintenance.py", "delete_copy"): "what maintenance/plan.py protected_reason returns",
    ("api/maintenance.py", "delete_old_copies"): (
        "what maintenance/service.py old_copies_destination_problem returns"
    ),
    ("auth/flow.py", "_refuse"): "the fifth argument of its calls",
    ("migration/service.py", "_check_gate"): "what migration/checks.py verdict returns",
    ("restoretest/service.py", "request"): "what _candidate returns",
    ("recovery/restore.py", "_error_from"): "the constructions of LocationError and CatalogError",
}


def _passed_codes(by_rel: dict[str, ast.Module], values: "_Values") -> dict[str, list[str]]:
    """The codes of the places in ``PASSED_ON``, by area."""
    found: dict[str, list[str]] = defaultdict(list)
    found["maintenance"] += _codes_of(by_rel["maintenance/service.py"], "MaintenanceError", values)
    for area, rel, name in (
        ("maintenance", "maintenance/plan.py", "protected_reason"),
        ("old_copies", "maintenance/service.py", "old_copies_destination_problem"),
        ("migration", "migration/checks.py", "verdict"),
        ("restore_tests", "restoretest/service.py", "_candidate"),
    ):
        for fn in _functions(by_rel[rel], name):
            found[area] += _returned(fn, values)
    found["access"] += _call_arg(by_rel["auth/flow.py"], "_refuse", 4, values)
    for tree in by_rel.values():
        for error in ("LocationError", "CatalogError"):
            found["recovery"] += _codes_of(tree, error, values)
    return found


def _domain_errors() -> dict[str, type[Exception]]:
    """The exceptions the API answers with their code, by class name."""
    import ferryway_central.app  # noqa: F401 - loads every module that defines a subclass
    from ferryway_central.api.errors import DOMAIN_ERRORS

    found: dict[str, type[Exception]] = {}
    queue = list(DOMAIN_ERRORS)
    while queue:
        cls = queue.pop()
        found[cls.__name__] = cls
        queue += cls.__subclasses__()
    return found


def _by_function(tree: ast.Module) -> Iterator[tuple[ast.AST | None, ast.Call]]:
    """Every call with the innermost function around it."""

    def visit(node: ast.AST, function: ast.AST | None) -> Iterator[tuple[ast.AST | None, ast.Call]]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Call):
                yield function, child
            inner = isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
            yield from visit(child, child if inner else function)

    yield from visit(tree, None)


# A route whose screen turns the codes into texts of its own.
OLD_COPIES = ("api/maintenance.py", "delete_old_copies")


def _area(rel: str, function: str = "") -> str:
    if (rel, function) == OLD_COPIES:
        return "old_copies"
    matches = [prefix for prefix in API_AREAS if rel.startswith(prefix)]
    if not matches:
        raise ValueError(f"{rel} raises an API error: give it an area in API_AREAS")
    return API_AREAS[max(matches, key=len)]


def _resolve(node: ast.expr, function: ast.AST | None, values: _Values) -> tuple[list[str], bool]:
    """The codes an expression can give and whether they are all of them: a name is every value
    the function assigns to it, a conditional both branches."""
    if isinstance(node, ast.Constant) and node.value is None:
        return [], True
    if isinstance(node, ast.IfExp):
        first, a = _resolve(node.body, function, values)
        second, b = _resolve(node.orelse, function, values)
        return first + second, a and b
    codes = values(node)
    if codes or not isinstance(node, ast.Name) or function is None:
        return codes, bool(codes)
    assigned = [
        n.value
        for n in ast.walk(function)
        if isinstance(n, ast.Assign | ast.AnnAssign | ast.NamedExpr) and n.value is not None
        for target in (n.targets if isinstance(n, ast.Assign) else [n.target])
        if isinstance(target, ast.Name) and target.id == node.id
    ]
    parts = [_resolve(value, None, values) for value in assigned]
    return [c for part, _ in parts for c in part], bool(parts) and all(w for _, w in parts)


def api_errors(modules: list[tuple[str, ast.Module]], values: _Values) -> dict[str, list[str]]:
    errors = _domain_errors()
    found: dict[str, list[str]] = defaultdict(list)
    passed_on: set[tuple[str, str]] = set()
    unresolved: list[str] = []
    for cls in errors.values():
        own = getattr(cls, "code", None)
        if isinstance(own, str):
            rel = cls.__module__.removeprefix("ferryway_central.").replace(".", "/") + ".py"
            found[_area(rel)].append(own)
    for rel, tree in modules:
        for function, call in _by_function(tree):
            if _func_name(call) not in errors:
                continue
            for keyword in call.keywords:
                if keyword.arg != "code":
                    continue
                site = (rel, getattr(function, "name", ""))
                codes, whole = _resolve(keyword.value, function, values)
                found[_area(*site)] += codes
                if whole:
                    continue
                passed_on.add(site)
                if site not in PASSED_ON:
                    unresolved.append(f"{rel}:{call.lineno} in {site[1]}")
        for node in ast.walk(tree):  # a subclass that fixes the code in its ``__init__``
            if isinstance(node, ast.ClassDef) and node.name in errors:
                own_codes = _codes_of(node, "__init__", values)
                if own_codes:
                    found[_area(rel)] += own_codes
        if rel.startswith("api/"):
            for node in ast.walk(tree):
                if isinstance(node, ast.Dict):
                    for key, value in zip(node.keys, node.values, strict=True):
                        if isinstance(key, ast.Constant) and key.value == "code":
                            found[_area(rel)] += values(value)
    for area, codes in _passed_codes(dict(modules), values).items():
        found[area] += codes
    if unresolved:
        raise ValueError(f"API error codes this walk cannot read: {unresolved}")
    stale = set(PASSED_ON) - passed_on
    if stale:
        raise ValueError(f"PASSED_ON names places that pass no code on: {sorted(stale)}")
    return found


def _codes_of(tree: ast.AST, func: str, values: _Values) -> list[str]:
    """The ``code=`` of every call of ``func``."""
    return [
        code
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _func_name(node) == func
        for k in node.keywords
        if k.arg == "code"
        for code in values(k.value)
    ]


def _first_returned(tree: ast.AST, values: _Values) -> list[str]:
    """The first element of every tuple a function returns."""
    return [
        code
        for node in ast.walk(tree)
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple)
        for code in values(node.value.elts[0])
    ]


def _backup_warnings(tree: ast.AST) -> list[str]:
    """Literals of the lists assigned to ``<result>["warnings"]``."""
    return [
        elt.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Subscript)
        and isinstance(node.targets[0].slice, ast.Constant)
        and node.targets[0].slice.value == "warnings"
        and isinstance(node.value, ast.List)
        for elt in node.value.elts
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
    ]


def _strings(tree: ast.AST, prefix: str) -> list[str]:
    """What follows ``prefix`` in every string literal that starts with it."""
    return [
        node.value.removeprefix(prefix)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith(prefix)
    ]


def _second_returned(tree: ast.AST, values: _Values) -> list[str]:
    """The second element of every tuple a function returns."""
    return [
        code
        for node in ast.walk(tree)
        if isinstance(node, ast.Return)
        and isinstance(node.value, ast.Tuple)
        and len(node.value.elts) > 1
        for code in values(node.value.elts[1])
    ]


def _stored_at(tree: ast.AST, name: str, values: _Values) -> list[str]:
    """The values stored as ``<name>[...] = value``."""
    return [
        code
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Subscript)
        and isinstance(target.value, ast.Name)
        and target.value.id == name
        for code in values(node.value)
    ]


def _maintenance_reasons(by_rel: dict[str, ast.Module], values: _Values) -> list[str]:
    """Reasons of checks, prunes, forgets and passes (``StepResult``, ``Classified`` and the
    names that feed them)."""
    out: list[str] = []
    for rel, tree in by_rel.items():
        if not rel.startswith("maintenance/"):
            continue
        for result in ("StepResult", "Classified"):
            out += _call_arg(tree, result, 1, values)
        for name in ("result_reason", "stop", "listing_problem"):
            out += _assigned_name(tree, name, values)
        out += _stored_at(tree, "refused", values)
        for fn in _functions(tree, "list_snapshots"):
            out += _second_returned(fn, values)
        for name in ("skip_reason", "protected_reason", "old_copies_destination_problem"):
            for fn in _functions(tree, name):
                out += _returned(fn, values)
    return out


def _go_appended_warnings(folder: Path) -> list[str]:
    """Literals appended to a ``warnings`` list in the agent's source."""
    pattern = re.compile(r'append\((?:\w+\.)*[wW]arnings,\s*"([a-z][a-z0-9_]*)(?::"|")')
    return [
        code
        for path in sorted(folder.rglob("*.go"))
        if not path.name.endswith("_test.go")
        for code in pattern.findall(path.read_text())
    ]


def collect() -> dict[str, list[str]]:
    from ferryway_central.agentupdate import service as agent_update
    from ferryway_central.backup import model as backup_model
    from ferryway_central.db import (
        models,
        models_alerts,
        models_destinations,
        models_maintenance,
        models_operations,
        models_restore,
        models_restoretest,
        models_schedules,
    )
    from ferryway_central.destinations import backup_storage
    from ferryway_central.maintenance import plan
    from ferryway_central.maintenance import service as maintenance
    from ferryway_central.moves import service as moves
    from ferryway_central.notify.events import EventId, Severity
    from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2 as pb
    from ferryway_central.restores import children as restore_children
    from ferryway_central.restores import model as restore_model
    from ferryway_central.restoretest import service as restore_test
    from ferryway_central.retention import policy as retention
    from ferryway_central.seconds import service as second_copies
    from ferryway_central.setup import wizard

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
        *(name for name, _ in second_copies.STEPS),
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
    # A backup that could not be prepared: its error's code is the failure reason.
    for _rel, tree in modules:
        for error in ("PrepareFailedError", "StorageError"):
            codes["operation_reasons"] += _codes_of(tree, error, values)
    for fn in _functions(by_rel["backup/service.py"], "_recheck"):
        codes["operation_reasons"] += _first_returned(fn, values)
    codes["operation_reasons"] += [
        *backup_storage._CODES.values(),
        *(code for code, _message in backup_storage._ENSURE_FAILURES.values()),
    ]
    codes["backup_warnings"] += _backup_warnings(by_rel["backup/service.py"])
    codes["backup_warnings"] += _go_appended_warnings(AGENT / "backup")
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

    codes["restore_states"] += [s.value for s in models_restore.RestoreState]
    codes["restore_states"] += codes["operation_states"]
    codes["restore_routes"] += [r.value for r in models_restore.RecreateRoute]
    for fn in _functions(by_rel["restores/plan.py"], "portainer_route"):
        codes["restore_route_reasons"] += _second_returned(fn, values)
    for fn in _functions(restores, "_choose_route"):
        codes["restore_route_reasons"] += _second_returned(fn, values)
    codes["restore_route_reasons"] += _call_arg(restores, "_to_agent_route", 1, values)
    codes["restore_portainer_errors"] += _assigned_attr(restores, "portainer_error", values)
    for rel, tree in modules:
        if rel.startswith("restores/"):
            codes["restore_checks"] += _strings(tree, "restore.checks.")

    # What ``failure_code`` makes of the agent's typed failure, in the text of a failed check.
    codes["restore_refusals"] += ["unknown", "unspecified"] + [
        name.removeprefix("RESTORE_FAILURE_").lower()
        for name in pb.RestoreFailure.DESCRIPTOR.values_by_name
        if name != "RESTORE_FAILURE_NONE"
    ]

    # The reason of a child operation on its own page: the agent's typed failure (NONE and
    # UNSPECIFIED become ``failed`` or ``timed_out``), or why the central did not send it.
    codes["restore_operation_reasons"] += [
        restore_children.failure_code({"failure": name})
        for name, value in pb.RestoreFailure.items()
        if value not in (pb.RESTORE_FAILURE_UNSPECIFIED, pb.RESTORE_FAILURE_NONE)
    ]
    codes["stack_operation_reasons"] += [
        restore_children.failure_code({"failure": name})
        for name, value in pb.StackFailure.items()
        if value not in (pb.STACK_FAILURE_UNSPECIFIED, pb.STACK_FAILURE_NONE)
    ]
    for rel in ("restores/children.py", "restores/service.py"):
        for fn in _functions(by_rel[rel], "_child_problem"):
            codes["child_problems"] += _first_returned(fn, values)
    codes["child_problems"] += [restore_model.OUTCOME_LOST]
    # Restore test (phase 3): its reasons, why nothing can be tested, its outcomes.
    codes["restore_test_reasons"] += restore_test.REASONS
    codes["second_copy_reasons"] += second_copies.REASONS
    # Agent updates (phase 3).
    codes["agent_update_reasons"] += agent_update.REASONS
    codes["agent_update_states"] += [
        agent_update.BY_HAND,
        agent_update.WAITING,
        agent_update.UPDATING,
        agent_update.FAILED,
    ]
    codes["restore_test_blocked"] += [
        restore_test.NO_STACK,
        restore_test.NO_COPY,
        restore_test.NODE_AWAY,
        restore_test.OUTDATED,
    ]
    codes["restore_test_outcomes"] += [o.value for o in models_restoretest.RestoreTestOutcome]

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
    mail = by_rel["notify/mail.py"]
    codes["delivery_errors"] += _returned(_functions(mail, "error_code")[0], values)
    codes["delivery_errors"].append("smtp_no_tls")  # returned by ``_deliver``
    for fn in _functions(by_rel["api/schedules.py"], "_warnings"):
        codes["schedule_warnings"] += _appended(fn, values)

    # Alerts (stage 7).
    codes["alert_events"] += [e.value for e in EventId]
    codes["severities"] += [s.value for s in Severity]
    codes["delivery_statuses"] += [s.value for s in models_alerts.DeliveryStatus]
    codes["channel_kinds"] += [k.value for k in models_alerts.ChannelKind]

    codes["delivery_kinds"] += [k.value for k in models_alerts.DeliveryKind]
    # Reasons an alert explains: a catalog copy's error, a check's result, a restore's start.
    codes["alert_restore_reasons"] += _call_arg(restores, "stack_not_restarted", 2, values)
    for rel in ("maintenance/check.py", "maintenance/forget.py"):
        for call in ast.walk(by_rel[rel]):
            if isinstance(call, ast.Call) and _func_name(call) == "integrity_check_failed":
                codes["alert_check_reasons"] += [
                    v for k in call.keywords if k.arg == "reason" for v in values(k.value)
                ]
            if (
                isinstance(call, ast.Call)
                and _func_name(call) == "Classified"
                and _enum_value(call.args[0]) == "ERRORS"
            ):
                codes["alert_check_reasons"] += values(call.args[1])

    # Nodes and stacks (agent warnings, stage 3 and 4).
    codes["node_warnings"] += _go_constants(AGENT / "inventory", "Warn")
    codes["stack_warnings"] += _go_constants(AGENT / "definition", "Warn")
    codes["stack_warnings"] += _returned(by_rel["definitions/drift.py"], values)
    codes["stack_warnings"] += _appended(by_rel["definitions/process.py"], values)

    codes["stack_kinds"] += [k.value for k in models.StackKind]
    codes["definition_sources"] += [k.value for k in models.DefinitionSource]
    codes["locked_reasons"] += [k.value for k in models.LockedReason]

    # Destinations (stage 5).
    codes["destination_test_steps"] += _call_arg(by_rel["destinations/probe.py"], "Step", 0, values)
    for fn in _functions(by_rel["destinations/supervisor.py"], "state"):
        codes["destination_processes"] += _returned(fn, values)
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

    codes["maintenance_reasons"] += _maintenance_reasons(by_rel, values)
    codes["maintenance_reasons"] += [
        s.value
        for s in models_destinations.RepositoryStatus
        if s is not models_destinations.RepositoryStatus.READY  # why a prune is skipped
    ]
    codes["retention_rules"] += [*(r.value for r in retention.Rule), plan.IN_USE]
    for fn in _functions(by_rel["api/maintenance.py"], "_unknown_state"):
        codes["unknown_snapshot_states"] += _returned(fn, values)

    # Catalog copies and recovery (stage 11).
    copier = by_rel["recovery/copier.py"]
    for fn in _functions(copier, "_error_code"):
        for node in ast.walk(fn):
            if isinstance(node, ast.Dict):
                codes["catalog_copy_errors"] += [v for x in node.values for v in values(x)]
            elif isinstance(node, ast.Call):
                codes["catalog_copy_errors"] += [v for a in node.args[-1:] for v in values(a)]
    codes["catalog_copy_errors"] += _assigned_name(copier, "code", values)
    codes["catalog_copy_errors"] += _codes_of(copier, "TargetResult", values)
    for tree in by_rel.values():
        for error in ("LocationError", "CatalogError"):
            codes["catalog_copy_errors"] += _codes_of(tree, error, values)
    codes["recovery_differences"] += _call_arg(
        by_rel["recovery/compare.py"], "Difference", 0, values
    )
    codes["setup_steps"] += [s.value for s in wizard.Step]

    # Users and audit.
    codes["roles"] += [r.value for r in models.Role]
    codes["audit_outcomes"] += [o.value for o in models.Outcome]

    # API errors, by area.
    for area, found in api_errors(modules, values).items():
        codes[f"api_errors_{area}"] += found

    return {ns: sorted({c for c in found if CODE.match(c)}) for ns, found in sorted(codes.items())}


def render() -> str:
    return json.dumps(collect(), indent=2) + "\n"


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else OUTPUT
    target.write_text(render())
    print(f"wrote {target}")
