"""The Preview button approves one command in the current writable project."""

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from a2a_impl import auth
from a2a_impl.credential_scope import APPROVAL_DENIED, APPROVAL_HEADER
from graph.plugins.host import HOST
from graph.plugins.testkit import load_plugin
from security import devices

pytestmark = pytest.mark.platform_sensitive
pkg = load_plugin(Path(__file__).resolve().parents[1] / "plugins" / "agent_browser", "agent_browser_preview_routes")
panel = importlib.import_module(f"{pkg.__name__}.browser_panel")
preview = panel.preview
BASE = "/api/plugins/agent_browser/preview"
PACKAGE = '{"scripts":{"dev":"next dev -p 4100"}}'


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("PROTOAGENT_HOME", str(tmp_path))
    root = tmp_path / "app"
    root.mkdir()
    (root / "package.json").write_text(PACKAGE)
    projects = [{"name": "app", "path": str(root), "write": True}]
    cfg = SimpleNamespace(filesystem_enabled=True, filesystem_projects=projects)
    monkeypatch.setattr(HOST, "config", lambda: cfg)
    calls = []

    def spawn(argv, cwd):
        calls.append((argv, cwd))
        return SimpleNamespace(pid=123, poll=lambda: None, stdout=iter(()))

    mgr = preview.PreviewManager(spawn=spawn, kill=lambda proc: None)
    mgr.bind_project("app")
    monkeypatch.setattr(preview, "MANAGER", mgr)
    app = FastAPI()
    app.include_router(panel.build_panel_data_router({}), prefix="/api/plugins/agent_browser")
    auth.install(app, bearer_token="console", federation_token="peer", fleet_token="fleet",
                 api_key="", allowed_origins_raw="")
    with TestClient(app, headers={"Authorization": "Bearer console"}) as client:
        yield client, root, projects, calls
    mgr.shutdown()


def _approval(client):
    response = client.get(BASE + "/command")
    assert response.status_code == 200, response.text
    return {key: response.json()[key] for key in ("command", "package_json_revision")}


def test_command_is_read_only_and_start_uses_the_shared_manager(rig):
    client, root, _, calls = rig
    (root / "pnpm-lock.yaml").touch()
    shown = _approval(client)
    assert shown["package_json_revision"]
    assert client.get(BASE + "/command").json() == {
        **shown, "command": "pnpm run dev", "framework": "next", "port": 4100, "cwd": str(root),
    }
    assert calls == [] and client.get(BASE).json()["server"] is None
    response = client.post(BASE + "/start", json=shown)
    assert response.status_code == 200
    server = response.json()["server"]
    assert server == client.get(BASE).json()["server"]
    assert server["url_confirmed"] is False and server["running"] is False
    assert calls == [(("pnpm", "run", "dev"), root)]


@pytest.mark.parametrize("change", ["command", "lockfile", "script", "metadata", "invalid", "deleted", "project"])
def test_start_rejects_a_stale_or_substituted_approval(rig, change):
    client, root, projects, calls = rig
    shown = _approval(client)
    package = root / "package.json"
    if change == "command":
        shown["command"] += " --extra"
    elif change == "lockfile":
        (root / "yarn.lock").touch()
    elif change == "script":
        package.write_text('{"scripts":{"dev":"vite"}}')
    elif change == "metadata":
        package.write_text(PACKAGE + "\n")  # identical dev script, different bytes
    elif change == "invalid":
        package.write_text("{")
    elif change == "deleted":
        package.unlink()
    else:
        other = root.parent / "other"
        other.mkdir()
        (other / "package.json").write_text(PACKAGE)
        projects.append({"name": "other", "path": str(other), "write": True})
        client.post(BASE + "/project", json={"project": "other"})
    assert client.post(BASE + "/start", json=shown).status_code == 409
    assert calls == []


@pytest.mark.parametrize("caller", ["peer", "agent", "fleet", "delegation", "narrowed"])
def test_only_direct_operator_credentials_may_start(rig, caller, delegation_env, monkeypatch):
    client, _, _, calls = rig
    shown = _approval(client)
    headers = {"X-Principal-Kind": "shared-operator-bearer"}
    if caller == "agent":
        code, _ = devices.start_pairing(devices.KIND_AGENT)
        _, caller = devices.claim_pairing(code, "worker")
    elif caller == "delegation":
        monkeypatch.setenv("PROTOAGENT_FLEET_MEMBER_SLUG", "member")
        headers[delegation_env.DELEGATION_HEADER] = delegation_env.mint_delegation(
            audience="member", method="POST", context=BASE + "/start", operation="http-request",
        )
        caller = "fleet"
    elif caller == "narrowed":
        headers[APPROVAL_HEADER] = APPROVAL_DENIED
        caller = "console"
    headers["Authorization"] = f"Bearer {caller}"
    assert client.get(BASE + "/command", headers=headers).status_code == 403
    assert client.post(BASE + "/start", headers=headers, json=shown).status_code == 403
    assert calls == []


@pytest.mark.parametrize("change,status", [("readonly", 403), ("unbound", 404), ("removed", 404)])
def test_both_routes_recheck_the_live_project(rig, change, status):
    client, _, projects, calls = rig
    shown = _approval(client)
    if change == "readonly":
        projects[0]["write"] = False
    elif change == "unbound":
        client.post(BASE + "/project", json={"project": ""})
    else:
        projects.clear()
    for response in (client.get(BASE + "/command"), client.post(BASE + "/start", json=shown)):
        assert response.status_code == status
        assert "project" in response.text.lower()
    assert calls == []


def test_reading_command_never_creates_an_implicit_workspace(rig, monkeypatch, tmp_path):
    from graph.config import LangGraphConfig

    client, _, _, _ = rig
    workspace = tmp_path / "not-created"
    monkeypatch.setenv("PROTOAGENT_WORKSPACE", str(workspace))
    monkeypatch.setattr(HOST, "config", LangGraphConfig)
    client.post(BASE + "/project", json={"project": "workspace"})
    assert client.get(BASE + "/command").status_code == 404
    assert not workspace.exists()


@pytest.mark.parametrize("method,route", [("GET", "command"), ("POST", "start")])
async def test_remote_proxy_cannot_lend_its_stored_bearer(rig, monkeypatch, method, route):
    from graph.fleet import proxy

    monkeypatch.setattr(proxy, "_target_for_slug", lambda slug: ("https://remote", {"authorization": "Bearer stored"}))
    monkeypatch.setattr(proxy, "_get_client", lambda: pytest.fail("unexpected upstream request"))
    request = SimpleNamespace(method=method, headers={"host": "localhost"}, state=SimpleNamespace(trust_tier="operator"))
    response = await proxy.forward_to("remote", request, BASE.lstrip("/") + "/" + route)
    assert response.status_code == 403
