from fastapi.testclient import TestClient

from ferryway_central.app import create_app
from ferryway_central.web.headers import CONTENT_SECURITY_POLICY


def test_security_headers_everywhere() -> None:
    client = TestClient(create_app())
    for path in ("/healthz", "/api/v1/version", "/missing"):
        resp = client.get(path)
        assert resp.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["referrer-policy"] == "no-referrer"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["cross-origin-opener-policy"] == "same-origin"
        assert resp.headers["permissions-policy"] == "camera=(), microphone=(), geolocation=()"


def test_no_store_only_on_api() -> None:
    client = TestClient(create_app())
    assert client.get("/api/v1/version").headers["cache-control"] == "no-store"
    assert "cache-control" not in client.get("/healthz").headers
