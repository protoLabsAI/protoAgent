"""Preview on a plain HTML folder: the built-in static server (agent_browser static_server)."""

import http.client
import importlib
import ipaddress
import json
import re
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from a2a_impl import auth
from graph.plugins.host import HOST
from graph.plugins.testkit import load_plugin

pytestmark = pytest.mark.platform_sensitive
pkg = load_plugin(Path(__file__).resolve().parents[1] / "plugins" / "agent_browser", "agent_browser_static_preview")
panel = importlib.import_module(f"{pkg.__name__}.browser_panel")
preview = panel.preview
static_server = importlib.import_module(f"{pkg.__name__}.static_server")
BASE = "/api/plugins/agent_browser/preview"
INDEX = "<!doctype html><html><body><h1>Hello folder</h1></body></html>"
SECRET = "TOPSECRET-DO-NOT-SERVE"


def _get(port, path, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest("GET", path, skip_host=True)
        conn.putheader("Host", host or f"127.0.0.1:{port}")
        conn.endheaders()
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8", "replace")
    finally:
        conn.close()


@pytest.fixture
def served(tmp_path):
    started = []

    def start(root, **kw):
        srv = static_server.serve(root, **kw)
        started.append(srv)
        return srv

    yield start
    for srv in started:
        srv.stop()


# ── detection ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("package", "framework"), [
    (None, "static"),                                            # no package.json
    ({"scripts": {"build": "tsc"}}, "static"),                   # no dev script
    ({"scripts": {"dev": "python -m http.server"}}, "static"),   # a dev script Preview can't run
    ("{", "static"),                                             # unreadable package.json
    ({"scripts": {"dev": "vite"}}, "vite"),                      # a usable dev script still wins
])
def test_an_index_html_without_a_usable_dev_script_is_served_as_a_folder(tmp_path, package, framework):
    (tmp_path / "index.html").write_text(INDEX)
    if package is not None:
        (tmp_path / "package.json").write_text(package if isinstance(package, str) else json.dumps(package))
    cmd, note = preview.detect_dev_command(tmp_path)
    assert (cmd.framework, note) == (framework, "")


def test_no_index_html_keeps_todays_note(tmp_path):
    assert preview.detect_dev_command(tmp_path) == (None, "the project has no package.json")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "index.html").write_text(INDEX)  # only the ROOT's index.html counts
    assert preview.detect_dev_command(tmp_path)[0] is None


# ── the console's Start card and approval ───────────────────────────────────


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("PROTOAGENT_HOME", str(tmp_path))
    root = tmp_path / "site"
    root.mkdir()
    (root / "index.html").write_text(INDEX)
    projects = [{"name": "site", "path": str(root), "write": True}]
    monkeypatch.setattr(HOST, "config", lambda: SimpleNamespace(filesystem_enabled=True, filesystem_projects=projects))
    spawned = []
    mgr = preview.PreviewManager(spawn=lambda argv, cwd: spawned.append(argv), kill=lambda proc: None)
    mgr.bind_project("site")
    monkeypatch.setattr(preview, "MANAGER", mgr)
    app = FastAPI()
    app.include_router(panel.build_panel_data_router({}), prefix="/api/plugins/agent_browser")
    auth.install(app, bearer_token="console", federation_token="peer", fleet_token="fleet",
                 api_key="", allowed_origins_raw="")
    with TestClient(app, headers={"Authorization": "Bearer console"}) as client:
        yield client, root, mgr, spawned
    mgr.shutdown()


def _shown(client):
    response = client.get(BASE + "/command")
    assert response.status_code == 200, response.text
    return response.json()


def test_start_serves_the_folder_without_spawning_and_stop_frees_the_port(rig):
    client, root, mgr, spawned = rig
    shown = _shown(client)
    assert shown["framework"] == "static" and shown["scripts"] == {} and shown["cwd"] == str(root)
    body = {"command": shown["command"], "package_json_revision": shown["package_json_revision"]}
    server = client.post(BASE + "/start", json=body).json()["server"]
    assert spawned == []
    assert server["running"] is True and server["url_confirmed"] is True and server["framework"] == "static"
    port = int(re.fullmatch(r"http://127\.0\.0\.1:(\d+)/", server["url"]).group(1))
    status, page = _get(port, "/")
    assert status == 200 and "Hello folder" in page and static_server.EVENTS_PATH in page

    assert client.post(BASE + "/stop").json()["stopped"] is True
    assert client.get(BASE).json()["server"] is None
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
    # A second start works.
    again = client.post(BASE + "/start", json=body).json()["server"]
    assert again["running"] is True and _get(int(again["url"].rsplit(":", 1)[1].strip("/")), "/")[0] == 200


@pytest.mark.parametrize("change", ["dev script added", "index removed"])
def test_a_folder_changed_since_the_ok_is_refused(rig, change):
    client, root, mgr, spawned = rig
    shown = _shown(client)
    if change == "dev script added":
        (root / "package.json").write_text('{"scripts":{"dev":"vite"}}')
    else:
        (root / "index.html").unlink()
    response = client.post(BASE + "/start", json={"command": shown["command"],
                                                   "package_json_revision": shown["package_json_revision"]})
    assert response.status_code == 409
    assert mgr.server is None and spawned == []


def test_a_vite_project_with_an_index_html_still_runs_its_dev_script(rig):
    client, root, mgr, spawned = rig
    (root / "package.json").write_text('{"scripts":{"dev":"vite"}}')
    shown = _shown(client)
    assert (shown["framework"], shown["command"]) == ("vite", "npm run dev")


def test_neither_a_dev_script_nor_an_index_html_is_a_coded_404(rig):
    # The Start card shows "No dev script or index.html" + Ask Engineer on this code; other
    # 404s (an unknown project) keep a plain message.
    client, root, mgr, spawned = rig
    (root / "index.html").unlink()
    response = client.get(BASE + "/command")
    assert response.status_code == 404
    assert response.json()["detail"] == {"code": "no_preview_command", "reason": "the project has no package.json"}
    (root / "package.json").write_text('{"scripts":{"build":"tsc"}}')
    assert client.get(BASE + "/command").json()["detail"]["code"] == "no_preview_command"
    mgr.bind_project("gone")
    assert client.get(BASE + "/command").json()["detail"] == "unknown or missing project 'gone'"


# ── security ─────────────────────────────────────────────────────────────────


@pytest.fixture
def site(tmp_path, served):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text(SECRET)
    root = tmp_path / "site"
    root.mkdir()
    (root / "index.html").write_text(INDEX)
    (root / "sub").mkdir()
    (root / "sub" / "page.html").write_text("<p>sub page</p>")
    (root / ".env").write_text(SECRET)
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text(SECRET)
    (root / "secrets.yaml").write_text(SECRET)
    (root / "server.pem").write_text(SECRET)
    try:
        (root / "link.txt").symlink_to(outside / "secret.txt")
        (root / "linkdir").symlink_to(outside, target_is_directory=True)
        (root / "notes.txt").symlink_to(root / ".env")
    except OSError:
        pytest.skip("symlinks unavailable")
    return root, served(root)


@pytest.mark.parametrize("path", [
    "/../outside/secret.txt", "/sub/../../outside/secret.txt",          # plain traversal
    "/%2e%2e/outside/secret.txt", "/%2E%2E%2Foutside%2Fsecret.txt",     # URL-encoded
    "/sub/..%2f..%2foutside%2fsecret.txt",
    "/..\\outside\\secret.txt", "/%5c..%5coutside%5csecret.txt",        # backslashes
    "//etc/passwd", "/C:/Windows/win.ini",                              # absolute
    "/link.txt", "/linkdir/secret.txt",                                 # symlinks out of the root
    "/.env", "/.git/config", "/sub/../.env", "/notes.txt",              # dotfiles (also via a link)
    "/secrets.yaml", "/server.pem",                                     # secret-like names
    "/nope.html", "/sub", "/sub/",                                      # missing; no listings
])
def test_refusals_are_404_with_no_content(site, path):
    root, srv = site
    status, body = _get(srv.address[1], path)
    assert status == 404 and SECRET not in body and "sub page" not in body


def test_serves_files_and_refuses_a_foreign_host(site):
    root, srv = site
    port = srv.address[1]
    status, page = _get(port, "/sub/page.html")
    assert status == 200 and page.startswith("<p>sub page</p><script data-protoagent-preview-reload>")
    (root / "app.js").write_text("console.log(1)")
    assert _get(port, "/app.js") == (200, "console.log(1)")  # only HTML gets the reload script
    assert _get(port, "/index.html")[0] == 200
    (root / "docs").mkdir()
    (root / "docs" / "index.html").write_text("<p>docs</p>")
    assert _get(port, "/docs")[0] == 301  # so the page's relative links resolve
    assert "<p>docs</p>" in _get(port, "/docs/")[1]
    assert _get(port, "/", host=f"localhost:{port}")[0] == 200
    # A DNS-rebound name pointing at 127.0.0.1 can't read the folder.
    assert _get(port, "/", host=f"evil.example:{port}")[0] == 404


def test_binds_loopback_only(tmp_path, served):
    (tmp_path / "index.html").write_text(INDEX)
    srv = served(tmp_path)
    host, port = srv.address
    bound = ipaddress.ip_address(srv._httpd.socket.getsockname()[0])
    assert host == "127.0.0.1" and str(bound) == "127.0.0.1"
    assert bound.is_loopback and not bound.is_unspecified and port > 0
    assert srv.url == f"http://127.0.0.1:{port}/"


# ── live reload ──────────────────────────────────────────────────────────────


def test_a_change_reloads_once_and_no_change_never_reloads(tmp_path, served):
    (tmp_path / "index.html").write_text(INDEX)
    srv = served(tmp_path, poll_s=0.02)
    port = srv.address[1]
    status, page = _get(port, "/")
    since = re.search(re.escape(static_server.EVENTS_PATH) + r"\?since=(\d+)", page).group(1)

    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(f"GET {static_server.EVENTS_PATH}?since={since} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    received = b""
    while b"retry:" not in received:
        received += sock.recv(4096)
    # With no change, the stream stays quiet (several watcher polls).
    sock.settimeout(0.3)
    with pytest.raises(TimeoutError):
        received += sock.recv(4096)
    assert srv.version == int(since) and b"event: reload" not in received

    (tmp_path / "style.css").write_text("h1 { color: red }")
    sock.settimeout(5)
    while chunk := sock.recv(4096):  # the server closes the stream after the one event
        received += chunk
    sock.close()
    assert received.count(b"event: reload") == 1


def test_the_page_served_after_a_change_does_not_reload_again(tmp_path, served):
    (tmp_path / "index.html").write_text(INDEX)
    srv = served(tmp_path, poll_s=0.02)
    (tmp_path / "index.html").write_text(INDEX + " ")
    with srv._watcher.changed:
        assert srv._watcher.changed.wait_for(lambda: srv.version >= 1, 5)
    page = _get(srv.address[1], "/")[1]
    assert f"since={srv.version}" in page


@pytest.mark.parametrize("decision", ["approve", "deny"])
def test_the_agents_approval_card_serves_the_folder_only_when_approved(tmp_path, decision):
    (tmp_path / "index.html").write_text(INDEX)
    mgr = preview.PreviewManager(spawn=lambda *a: pytest.fail("a folder spawns nothing"),
                                 resolve_root=lambda name: tmp_path)
    name, root, cmd, note = mgr.resolve("site")
    card = preview.approval_card(name, root, cmd)
    assert card["options"][0]["label"] == "Serve this folder" and card["session_allow"] is False
    assert card["description"] == "Serves site as plain files, on this computer only"
    srv = mgr.start(name, root, cmd, decision)
    try:
        if decision == "deny":
            assert srv is None and mgr.server is None
        else:
            assert mgr.wait_for_url(1, server=srv) == srv.proc.url
    finally:
        mgr.shutdown()
