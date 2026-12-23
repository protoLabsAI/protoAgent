"""The desktop console needs a readable 401 to request the shell's token (#6048)."""

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from a2a_impl import auth, hosts

_STATUS = "/api/runtime/status"
_DESKTOP = "tauri://localhost"
_PREFLIGHT = {
    "Origin": _DESKTOP,
    "Access-Control-Request-Method": "GET",
    "Access-Control-Request-Headers": "authorization",
}


@pytest.fixture(autouse=True)
def _isolate_guard(monkeypatch):
    monkeypatch.setattr(hosts, "_LOGGED_HOSTS", set())
    monkeypatch.setattr(auth, "_ALLOWED_ORIGINS", [None])


def _client(bearer: str) -> TestClient:
    app = FastAPI()

    @app.get(_STATUS)
    async def status():
        return {"ok": True}

    auth.install(app, bearer_token=bearer, api_key="", allowed_origins_raw="")
    return TestClient(app)


@pytest.mark.parametrize("origin, allowed", [(_DESKTOP, True), ("https://evil.example", False)])
@pytest.mark.parametrize(
    "bearer, host, status, detail",
    [
        ("secret", "localhost", 401, "Unauthorized: expected 'Authorization: Bearer <token>'"),
        ("", "untrusted.example", 403, "Forbidden: untrusted Host header"),
    ],
)
def test_only_console_origins_can_read_refusals(origin, allowed, bearer, host, status, detail):
    response = _client(bearer).get(_STATUS, headers={"Origin": origin, "Host": host})
    assert response.status_code == status
    assert response.json() == {"detail": detail}
    if allowed:
        assert response.headers["access-control-allow-origin"] == origin
        assert response.headers["access-control-allow-credentials"] == "true"
    else:
        assert "access-control-allow-origin" not in response.headers


def test_desktop_can_preflight_and_retry_with_bearer():
    client = _client("secret")
    preflight = client.options(_STATUS, headers=_PREFLIGHT)
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == _DESKTOP
    assert "authorization" in preflight.headers["access-control-allow-headers"].lower()

    response = client.get(_STATUS, headers={"Origin": _DESKTOP, "Authorization": "Bearer secret"})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == _DESKTOP


def test_preflight_cannot_bypass_host_guard():
    response = _client("").options(_STATUS, headers={**_PREFLIGHT, "Host": "untrusted.example"})
    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden: untrusted Host header"}
    assert response.headers["access-control-allow-origin"] == _DESKTOP
