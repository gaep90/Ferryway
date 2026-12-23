"""The leak checks of the end-to-end tests (``tests/e2e/sweep.py``) find what they look for:
planted values, without containers."""

import base64
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

E2E = Path(__file__).resolve().parents[2] / "tests/e2e"
TOKEN = "invented-enrolment-token-1"  # noqa: S105 - fake test value
MASTER = "INVE-NTED-MAST-ERKE-Y001"


@pytest.fixture
def e2e(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """The e2e modules, imported by their own names and removed again."""
    monkeypatch.syspath_prepend(str(E2E))
    before = set(sys.modules)
    import backup  # type: ignore[import-not-found]
    import fwe2e  # type: ignore[import-not-found]
    import sweep  # type: ignore[import-not-found]

    yield SimpleNamespace(backup=backup, fwe2e=fwe2e, sweep=sweep)
    for name in set(sys.modules) - before:
        if str(E2E) in str(getattr(sys.modules[name], "__file__", None)):
            del sys.modules[name]


class FakeApi:
    """Answers the crawl's requests from ``bodies`` (path -> JSON), else an empty list."""

    def __init__(self, bodies: dict[str, Any]) -> None:
        self.base = "http://central.example.test"
        self.answers: list[tuple[str, str]] = []
        self.bodies = bodies
        self.last_status = 200

    def call(self, method: str, path: str, *_args: Any, **_kwargs: Any) -> Any:
        text = json.dumps(self.bodies.get(path, []))
        self.answers.append((f"{method} {path}", text))
        return text


def _crawl(
    e2e: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    admin: dict[str, Any],
    observer: dict[str, Any] | None = None,
) -> None:
    paths = [
        "/api/v1/nodes",
        "/api/v1/stacks",
        "/api/v1/stacks/{stack_id}/definitions",
        "/api/v1/stacks/{stack_id}/definitions/{version}",
    ]
    schema = {"paths": {p: {"get": {}} for p in paths}}
    monkeypatch.setattr(e2e.sweep, "openapi", lambda _api: schema)
    monkeypatch.setattr(e2e.sweep, "observer", lambda _ctx: FakeApi(observer or {}))
    base = {"/stacks": [{"id": "s1"}], "/stacks/s1/definitions": [{"version": 1}]}
    api = FakeApi({**base, **admin})
    api.answers.append(("POST /nodes/enrollment", json.dumps({"token": TOKEN})))  # by design
    ctx = SimpleNamespace(
        api=api, hidden=["invented-node-key-1"], secrets=[TOKEN], master_key=MASTER, repos={}
    )
    e2e.sweep.crawl_both(ctx, False)


def test_a_clean_crawl_passes(e2e: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    note = {"parts": [e2e.backup.DEFINITION_NOTE]}  # where masking leaves it visible
    _crawl(e2e, monkeypatch, {"/stacks/s1/definitions/1": note})


@pytest.mark.parametrize(
    "planted",
    [
        TOKEN,
        "invented-node-key-1",
        MASTER,
        MASTER.replace("-", ""),
        base64.b64encode(b"x:" + TOKEN.encode()).decode(),
        TOKEN.encode().hex(),
    ],
)
@pytest.mark.parametrize("who", ["admin", "observer"])
def test_a_secret_in_a_crawled_answer_is_found(
    e2e: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, planted: str, who: str
) -> None:
    """The one-time secrets too: ``check_leaks`` leaves them out of the answers it scans."""
    leak = {"/nodes": [{"id": "n1", "detail": planted}]}
    with pytest.raises(e2e.fwe2e.E2EError, match="GET /nodes") as err:
        _crawl(e2e, monkeypatch, leak if who == "admin" else {}, leak)
    assert planted not in str(err.value)


def test_the_definition_note_outside_a_definition_view_is_found(
    e2e: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(e2e.fwe2e.E2EError, match="GET /nodes"):
        _crawl(e2e, monkeypatch, {"/nodes": [{"detail": e2e.backup.DEFINITION_NOTE}]})


def _inspect(restore: bool) -> str:
    labels = {"io.ferryway.component": "service"}
    if restore:
        labels["io.ferryway.restore"] = "true"
    return json.dumps([{"Config": {"Labels": labels}}])


def test_the_service_container_collector_checks_itself(e2e: SimpleNamespace) -> None:
    error = e2e.fwe2e.E2EError
    inspector = e2e.sweep.ServiceInspector(SimpleNamespace(nodes={}))
    with pytest.raises(error, match="0 service containers"):
        inspector.check(full_run=False)
    inspector.seen["a"] = _inspect(restore=False)
    inspector.check(full_run=False)
    with pytest.raises(error, match="of a restore: False"):
        inspector.check(full_run=True)
    inspector.seen["b"] = _inspect(restore=True)
    inspector.check(full_run=True)


def test_an_error_of_the_collector_thread_is_not_silent(e2e: SimpleNamespace) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no process left")

    engine = SimpleNamespace(label="n1", docker=broken)
    ctx = SimpleNamespace(nodes={"n1": SimpleNamespace(engine=engine)})
    inspector = e2e.sweep.ServiceInspector(ctx, every=0.01)
    inspector.seen["a"] = _inspect(restore=False)
    inspector.start()
    while not inspector.errors:
        pass
    inspector.stop()
    with pytest.raises(e2e.fwe2e.E2EError, match="OSError: no process left"):
        inspector.check(full_run=False)
