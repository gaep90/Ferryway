from fastapi.testclient import TestClient

from ferryway_central import __version__
from ferryway_central.app import create_app


def test_healthz() -> None:
    client = TestClient(create_app())
    assert client.get("/healthz").json() == {"status": "ok"}


def test_version() -> None:
    client = TestClient(create_app())
    assert client.get("/api/v1/version").json() == {"version": __version__}
