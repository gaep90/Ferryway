"""Optional telemetry: off means no call at all, and the message is what the preview shows."""

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from ferryway_central.config import Settings
from ferryway_central.telemetry.service import TelemetryService
from tests.helpers import (
    ADMIN_NAME,
    ADMIN_PASSWORD,
    CSRF,
    Admin,
    Clock,
    complete_setup,
    install_clock,
    login,
    running,
    step_up,
)

URL = "/api/v1/settings/telemetry"
RECEIVER = "https://telemetry.example.test/v1"


class Receiver:
    def __init__(self) -> None:
        self.got: list[httpx.Request] = []
        self.status = 204

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.got.append(request)
        return httpx.Response(self.status, headers={"Location": "https://other.example.test"})


@pytest.fixture
def c(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return install_clock(monkeypatch)


@pytest.fixture
def url() -> str:
    return RECEIVER


@pytest.fixture
def env(
    tmp_path: Path, database_url: str, caplog: pytest.LogCaptureFixture, c: Clock, url: str
) -> Iterator[tuple[TestClient, Admin]]:
    settings = Settings(data_dir=tmp_path / "data", database_url=database_url, telemetry_url=url)
    with running(settings, caplog) as (client, code):
        admin = complete_setup(client, code, c)
        login(client, c, ADMIN_NAME, ADMIN_PASSWORD, admin.secret)
        yield client, admin


def switch(client: TestClient, c: Clock, admin: Admin, on: bool) -> dict[str, Any]:
    answer = client.put(URL, json={"enabled": on}, headers=step_up(c, admin.secret))
    assert answer.status_code == 200, answer.text
    found: dict[str, Any] = answer.json()
    return found


def test_sends_only_when_on_and_only_what_is_shown(env: tuple[TestClient, Admin], c: Clock) -> None:
    client, admin = env
    outside = Receiver()
    runtime = client.app.state.runtime  # type: ignore[attr-defined]
    service = TelemetryService(runtime, transport=httpx.MockTransport(outside))

    def sweep(after: timedelta = timedelta()) -> bool:
        assert client.portal is not None
        return bool(client.portal.call(service.sweep, c.now + after))

    off = client.get(URL).json()
    assert off["enabled"] is False and off["message"]["installation"] is None
    assert not sweep() and not sweep(timedelta(days=400))
    assert outside.got == []

    r = client.put(URL, json={"enabled": True}, headers=CSRF)  # no code needed
    assert r.status_code == 200, r.text
    shown = r.json()
    assert set(shown["message"]) == {
        "format",
        "installation",
        "version",
        "nodes",
        "stacks",
        "destination_kinds",
    }
    assert sweep()
    request = outside.got[0]
    assert str(request.url) == RECEIVER and json.loads(request.content) == shown["message"]
    assert client.get(URL).json()["last_sent_at"]
    assert not sweep(timedelta(days=6)) and len(outside.got) == 1

    # A receiver that fails or sends elsewhere: tried again the next day, never followed.
    outside.status = 302
    assert not sweep(timedelta(days=7)) and len(outside.got) == 2
    assert not sweep(timedelta(days=7, hours=23)) and len(outside.got) == 2
    outside.status = 204
    assert sweep(timedelta(days=8)) and len(outside.got) == 3

    # Off deletes the identifier; on again draws another.
    assert switch(client, c, admin, False)["message"]["installation"] is None
    assert not sweep(timedelta(days=400)) and len(outside.got) == 3
    again = switch(client, c, admin, True)["message"]["installation"]
    assert again and again != shown["message"]["installation"]


@pytest.mark.parametrize("url", ["", "http://telemetry.example.test"])
def test_without_a_receiver_it_cannot_be_switched_on(
    env: tuple[TestClient, Admin], c: Clock
) -> None:
    client, admin = env
    assert client.get(URL).json()["receiver"] is None
    answer = client.put(URL, json={"enabled": True}, headers=step_up(c, admin.secret))
    assert answer.status_code == 409
    assert client.get(URL).json()["enabled"] is False
