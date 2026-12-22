"""Workspace Preview backend (ADR 0112 #workspace-preview, step 2).

The preview session follows the Code pane's project, starts the project's dev server only
after an operator approval (a denial leaves nothing running), stops it when the session
ends, and pins the streamed viewport to device presets through ``viewport_metrics``.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from graph.plugins.testkit import load_plugin

ROOT = Path(__file__).resolve().parents[1] / "plugins" / "agent_browser"
_PKG = load_plugin(ROOT, "agent_browser")
pv = importlib.import_module(f"{_PKG.__name__}.preview")
bs = importlib.import_module(f"{_PKG.__name__}.browser_stream")
bp = importlib.import_module(f"{_PKG.__name__}.browser_panel")
gate = importlib.import_module(f"{_PKG.__name__}.gate")


def _project(tmp_path: Path, name: str, script: str = "vite", lock: str = "") -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "package.json").write_text(json.dumps({"scripts": {"dev": script}}))
    if lock:
        (root / lock).write_text("")
    return root


class _Proc:
    """A fake dev server: prints ``lines`` then stays up until killed."""

    _pid = 4000

    def __init__(self, lines=("  ➜  Local:   \x1b[36mhttp://localhost:5174/\x1b[39m\n",)):
        _Proc._pid += 1
        self.pid = _Proc._pid
        self.stdout = iter(lines)
        self.code = None

    def poll(self):
        return self.code


class _Spawner:
    def __init__(self):
        self.calls, self.killed = [], []

    def spawn(self, argv, cwd):
        self.calls.append((tuple(argv), str(cwd)))
        return _Proc()

    def kill(self, proc):
        proc.code = -15
        self.killed.append(proc.pid)


def _manager(tmp_path, roots: dict[str, Path]):
    sp = _Spawner()
    return pv.PreviewManager(spawn=sp.spawn, kill=sp.kill, resolve_root=roots.get), sp


# ── dev command detection ─────────────────────────────────────────────────────


def test_detects_vite_and_next_with_package_manager_and_port(tmp_path):
    cmd, note = pv.detect_dev_command(_project(tmp_path, "v", "vite --host"))
    assert note == "" and cmd.framework == "vite" and cmd.argv == ("npm", "run", "dev")
    assert cmd.url == "http://localhost:5173/"
    cmd, _ = pv.detect_dev_command(_project(tmp_path, "n", "next dev --turbopack -p 4000", "pnpm-lock.yaml"))
    assert (cmd.framework, cmd.argv, cmd.url) == ("next", ("pnpm", "run", "dev"), "http://localhost:4000/")
    cmd, _ = pv.detect_dev_command(_project(tmp_path, "y", "node_modules/.bin/vite --port=6001", "yarn.lock"))
    assert (cmd.argv[0], cmd.url) == ("yarn", "http://localhost:6001/")


def test_no_dev_command_says_why(tmp_path):
    assert pv.detect_dev_command(tmp_path)[1] == "the project has no package.json"
    assert "isn't Vite or Next.js" in pv.detect_dev_command(_project(tmp_path, "w", "webpack serve"))[1]
    (tmp_path / "e").mkdir()
    (tmp_path / "e" / "package.json").write_text('{"scripts": {}}')
    assert 'no "dev" script' in pv.detect_dev_command(tmp_path / "e")[1]


def test_local_url_is_read_from_the_server_output():
    assert pv.local_url_in("  ➜  Local:   \x1b[36mhttp://localhost:\x1b[1m5174\x1b[22m/\x1b[39m") == \
        "http://localhost:5174/"
    assert pv.local_url_in("   - Local:        http://localhost:3000") == "http://localhost:3000/"
    assert pv.local_url_in("   - Network:      http://0.0.0.0:3001") == "http://localhost:3001/"
    assert pv.local_url_in("ready in 300ms") is None


# ── r1: never without approval; a denial leaves nothing running ───────────────


@pytest.mark.parametrize("answer", [False, "deny", "no", None, "", {}, {"approved": False},
                                    "[no interactive operator available] auto"])
def test_start_spawns_nothing_without_an_approval(tmp_path, answer):
    root = _project(tmp_path, "app")
    mgr, sp = _manager(tmp_path, {"app": root})
    _, _, cmd, _ = mgr.resolve("app")
    assert mgr.start("app", root, cmd, answer) is None
    assert sp.calls == [] and mgr.server is None and mgr.state()["server"] is None


def test_start_spawns_once_on_approval_and_tracks_the_printed_url(tmp_path):
    root = _project(tmp_path, "app")
    mgr, sp = _manager(tmp_path, {"app": root})
    _, _, cmd, _ = mgr.resolve("app")
    srv = mgr.start("app", root, cmd, {"decision": "approve"})
    assert sp.calls == [(("npm", "run", "dev"), str(root))]
    assert mgr.wait_for_url(2.0) == "http://localhost:5174/"  # the printed port, not the default
    assert mgr.state()["server"]["url"] == "http://localhost:5174/" and mgr.project == "app"
    assert mgr.state()["server"]["url_confirmed"] is True
    assert mgr.start("app", root, cmd, "approve") is srv and len(sp.calls) == 1  # reused


@pytest.mark.platform_sensitive
def test_approved_server_inherits_only_permitted_environment(tmp_path, monkeypatch):
    from graph import sdk

    cfg = SimpleNamespace(filesystem_run_command_env_passthrough=["PROJECT_TOKEN"])
    monkeypatch.setattr(sdk, "config", lambda: cfg)
    names = ("ANTHROPIC_API_KEY", "PROTOAGENT_INSTANCE", "PROJECT_TOKEN", "APP_MODE")
    for name in names:
        monkeypatch.setenv(name, "example")
    script = ("import os, json, pathlib; "
              f"pathlib.Path('seen.json').write_text(json.dumps([os.getenv(k) for k in {names!r}]))")
    mgr = pv.PreviewManager()
    cmd = pv.DevCommand("vite", (sys.executable, "-c", script), "vite", "http://localhost:5173/")
    srv = mgr.start("app", tmp_path, cmd, "approve")
    try:
        assert srv.proc.wait(timeout=10) == 0
        assert json.loads((tmp_path / "seen.json").read_text()) == [None, None, "example", "example"]
    finally:
        mgr.shutdown()


def _tools(monkeypatch, mgr, answer, *, can=True, url_timeout_s=2.0):
    lgt = importlib.import_module("langgraph.types")
    cards, opened = [], []
    monkeypatch.setattr(gate, "interrupt_context",
                        lambda state: (True, "", "T|tools:1") if can else (False, "subagent", ""))
    monkeypatch.setattr(lgt, "interrupt", lambda card: cards.append(card) or answer)
    tools = {t.name: t for t in pv.build_preview_tools(
        {}, manager=mgr, open_url=lambda url: opened.append(url) or (0, ""), url_timeout_s=url_timeout_s)}
    return tools, cards, opened


async def test_preview_start_tool_denied_starts_nothing(tmp_path, monkeypatch):
    mgr, sp = _manager(tmp_path, {"app": _project(tmp_path, "app")})
    mgr.bind_project("app")
    tools, cards, opened = _tools(monkeypatch, mgr, "deny")
    out = await tools["browser_preview_start"].ainvoke({})
    assert "declined" in out and "nothing was started" in out
    assert len(cards) == 1 and cards[0]["kind"] == "approval" and cards[0]["session_allow"] is False
    assert "npm run dev" in cards[0]["detail"]
    assert sp.calls == [] and opened == [] and mgr.server is None


async def test_preview_start_tool_refuses_where_nobody_can_approve(tmp_path, monkeypatch):
    mgr, sp = _manager(tmp_path, {"app": _project(tmp_path, "app")})
    tools, cards, _ = _tools(monkeypatch, mgr, "approve", can=False)
    out = await tools["browser_preview_start"].ainvoke({"project": "app"})
    assert out.startswith("Error:") and "Nothing was started" in out
    assert cards == [] and sp.calls == []


async def test_preview_start_tool_approved_runs_and_opens_the_url(tmp_path, monkeypatch):
    mgr, sp = _manager(tmp_path, {"app": _project(tmp_path, "app")})
    mgr.bind_project("app")
    tools, _, opened = _tools(monkeypatch, mgr, "approve")
    out = await tools["browser_preview_start"].ainvoke({})
    assert "http://localhost:5174/" in out and "untrusted" in out
    assert len(sp.calls) == 1 and opened == ["http://localhost:5174/"]
    status = await tools["browser_preview_status"].ainvoke({})
    # dev-server output reaches the model inside the untrusted-content markers
    assert "--- AGENT_BROWSER_PAGE_CONTENT nonce=" in status and "origin=dev-server:app" in status
    assert await tools["browser_preview_stop"].ainvoke({}) == "Stopped the preview dev server."
    assert mgr.server is None


async def test_silent_server_never_opens_or_claims_the_default_port(tmp_path, monkeypatch):
    roots = {"app": _project(tmp_path, "app")}
    mgr = pv.PreviewManager(spawn=lambda *_: _Proc(lines=()), resolve_root=roots.get)
    mgr.bind_project("app")
    tools, cards, opened = _tools(monkeypatch, mgr, "approve", url_timeout_s=0)
    for tool in ("browser_preview_start", "browser_preview_status", "browser_preview_start"):
        out = await tools[tool].ainvoke({})
        assert "unconfirmed" in out and "http://localhost:5173/" in out
        assert "running" not in out and "did not print" in out
    server = mgr.state()["server"]
    assert server["url_confirmed"] is False and server["running"] is False
    assert server["url"] == "http://localhost:5173/"
    assert opened == [] and len(cards) == 1


# ── r2: follows the project; the dev server stops with the session ───────────


def test_switching_project_stops_the_old_dev_server(tmp_path):
    roots = {"a": _project(tmp_path, "a"), "b": _project(tmp_path, "b", "next dev")}
    mgr, sp = _manager(tmp_path, roots)
    mgr.bind_project("a")
    _, _, cmd, _ = mgr.resolve()
    srv = mgr.start("a", roots["a"], cmd, True)
    mgr.bind_project("a")  # same project: the session carries on
    assert sp.killed == [] and srv.running()
    state = mgr.bind_project("b")
    assert sp.killed == [srv.proc.pid] and state["project"] == "b" and state["server"] is None
    assert mgr.resolve()[2].framework == "next"  # the preview now resolves the new project


@pytest.mark.parametrize("late_url", [None, "http://localhost:5174/"])
async def test_stale_start_cannot_stop_or_navigate_a_replacement_preview(tmp_path, monkeypatch, late_url):
    roots = {name: _project(tmp_path, name) for name in ("a", "b")}
    mgr, sp = _manager(tmp_path, roots)
    tools, _, opened = _tools(monkeypatch, mgr, "approve")

    def switch_during_start(*args, **kwargs):
        mgr.bind_project("b")
        mgr.start("b", roots["b"], mgr.resolve()[2], "approve")
        return late_url  # the first server exited before or after printing a URL

    monkeypatch.setattr(mgr, "wait_for_url", switch_during_start)
    out = await tools["browser_preview_start"].ainvoke({"project": "a"})
    assert out.startswith("Error:") and opened == []
    assert mgr.server.project == "b" and mgr.server.running() and len(sp.killed) == 1


@pytest.mark.platform_sensitive
def test_a_real_dev_server_process_group_is_gone_after_shutdown(tmp_path):
    mgr = pv.PreviewManager(resolve_root=lambda p: tmp_path)
    child = ("import subprocess,sys,time; subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']);"
             "print('Local: http://localhost:5999/', flush=True); time.sleep(60)")
    cmd = pv.DevCommand("vite", (sys.executable, "-c", child), "vite", "http://localhost:5173/")
    srv = mgr.start("p", tmp_path, cmd, "approve")
    assert mgr.wait_for_url(10.0) == "http://localhost:5999/"
    pid = srv.proc.pid
    mgr.shutdown()
    assert srv.proc.poll() is not None and mgr.server is None
    if os.name != "nt":  # the grandchild went with its process group
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.killpg(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            pytest.fail("the dev server's process group outlived the session")


@pytest.mark.platform_sensitive
def test_stop_kills_server_after_package_manager_exits(tmp_path):
    from infra.paths import pid_alive

    child = "import time; time.sleep(60)"
    parent = ("import pathlib, subprocess, sys; "
              f"p = subprocess.Popen([sys.executable, '-c', {child!r}]); "
              "pathlib.Path('child.pid').write_text(str(p.pid))")
    mgr = pv.PreviewManager()
    cmd = pv.DevCommand("vite", (sys.executable, "-c", parent), "vite", "http://localhost:5173/")
    srv = mgr.start("app", tmp_path, cmd, "approve")
    try:
        assert srv.proc.wait(timeout=10) == 0
        pid = int((tmp_path / "child.pid").read_text())
        assert pid_alive(pid)
        mgr.stop()
        deadline = time.monotonic() + 3
        while pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not pid_alive(pid)
    finally:
        mgr.shutdown()
        if (tmp_path / "child.pid").exists():
            pid = int((tmp_path / "child.pid").read_text())
            if pid_alive(pid):
                os.kill(pid, signal.SIGTERM)


def test_register_stops_the_dev_server_at_host_shutdown(tmp_path, monkeypatch):
    from graph.plugins.testkit import FakeRegistry

    monkeypatch.setattr(importlib.import_module(f"{_PKG.__name__}.preflight"), "report", lambda *a, **k: None)
    reg = FakeRegistry({}, plugin_id="agent_browser", plugin_dir=ROOT)
    _PKG.register(reg)
    _start, stop, _reload = reg.surface_specs["agent_browser_preview"]
    mgr, sp = stop.__self__, _Spawner()  # the manager the registered tools/routes share
    monkeypatch.setattr(mgr, "_spawn", sp.spawn)
    monkeypatch.setattr(mgr, "_kill", sp.kill)
    srv = mgr.start("p", tmp_path, pv.detect_dev_command(_project(tmp_path, "p"))[0], "approve")
    stop()
    assert sp.killed == [srv.proc.pid] and mgr.server is None
    assert {"browser_preview_start", "browser_preview_device"} <= {t.name for t in reg.tools}


# ── r3: device presets change the streamed viewport ──────────────────────────


class _RecCDP(bs.CDPStream):
    def __init__(self):
        super().__init__("ws://unused", None)
        self.sent = []

    async def _send(self, method, params=None, *, track=None):
        self.sent.append((method, params or {}))
        return len(self.sent)


def _overrides(cdp):
    return [(p["width"], p["height"], p["deviceScaleFactor"]) for m, p in cdp.sent
            if m == "Emulation.setDeviceMetricsOverride"]


async def test_device_presets_pin_the_streamed_viewport():
    cdp = _RecCDP()
    await cdp.dispatch({"t": "resize", "w": 900, "h": 600, "dpr": 1})
    await cdp.set_device(pv.preset_size("phone"), pv.PRESET_FRAME_DPR)
    # CSS pixels, browser's own scale (0) — never an emulated deviceScaleFactor for sharpness
    assert _overrides(cdp)[-1] == (390, 844, 0)
    cast = [p for m, p in cdp.sent if m == "Page.startScreencast"][-1]
    assert (cast["maxWidth"], cast["maxHeight"]) == (780, 1688)  # admits a 2x-launched browser
    n = len(cdp.sent)
    await cdp.dispatch({"t": "resize", "w": 1000, "h": 700, "dpr": 1})  # panel drag: preset holds
    await cdp.set_device(pv.preset_size("phone"))                       # same preset: no-op
    assert len(cdp.sent) == n
    await cdp.set_device(pv.preset_size("tablet"))
    assert _overrides(cdp)[-1] == (820, 1180, 0)
    await cdp.set_device(None)  # fit: back to the panel's latest size
    assert _overrides(cdp)[-1] == (1000, 700, 1.0)


async def test_a_device_change_reaches_every_open_stream(monkeypatch):
    mgr = pv.PreviewManager()
    monkeypatch.setattr(pv, "MANAGER", mgr)
    cdp = _RecCDP()
    unsubscribe = bp._follow_device(cdp)
    await asyncio.to_thread(mgr.set_device, "desktop")  # from a worker thread, like the routes
    for _ in range(50):
        if _overrides(cdp):
            break
        await asyncio.sleep(0.01)
    assert _overrides(cdp) == [(1280, 800, 0)]
    unsubscribe()
    mgr.set_device("phone")
    await asyncio.sleep(0.05)
    assert len(_overrides(cdp)) == 1 and mgr.set_device("watch") is None


def test_preview_routes_bind_project_set_device_and_stop(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    roots = {"a": _project(tmp_path, "a"), "b": _project(tmp_path, "b")}
    mgr, sp = _manager(tmp_path, roots)
    monkeypatch.setattr(pv, "MANAGER", mgr)
    app = FastAPI()
    app.include_router(bp.build_panel_data_router({}), prefix="/api/plugins/agent_browser")
    c = TestClient(app)
    base = "/api/plugins/agent_browser/preview"
    assert c.post(base + "/project", json={"project": "a"}).json()["project"] == "a"
    srv = mgr.start("a", roots["a"], mgr.resolve()[2], "approve")
    r = c.post(base + "/device", json={"device": "tablet"})
    assert r.json()["device"] == "tablet" and c.get(base).json()["presets"]["tablet"] == {"width": 820, "height": 1180}
    assert c.post(base + "/device", json={"device": "fridge"}).status_code == 400
    assert c.post(base + "/project", json={"project": "b"}).json()["server"] is None
    assert sp.killed == [srv.proc.pid]
    assert c.post(base + "/stop").json()["stopped"] is False
    assert c.post(base + "/start", json={}).status_code == 403  # no verified console credential


async def test_an_approval_covers_only_the_command_the_card_showed(tmp_path, monkeypatch):
    root = _project(tmp_path, "app")
    mgr, sp = _manager(tmp_path, {"app": root})
    tools, _, _ = _tools(monkeypatch, mgr, "approve")
    pv._SHOWN["T|tools:1"] = "the card shown before package.json changed"  # the first pass
    out = await tools["browser_preview_start"].ainvoke({"project": "app"})
    assert "changed while the approval card was open" in out and sp.calls == []
    assert "T|tools:1" not in pv._SHOWN


# ── the Code pane's Preview tab (docs/design/engineer-workspace.md §4.4) ───────────────


def test_state_carries_the_last_six_log_lines_and_the_laptop_size(tmp_path):
    root = _project(tmp_path, "app")
    mgr, _ = _manager(tmp_path, {"app": root})
    _, _, cmd, _ = mgr.resolve("app")
    srv = mgr.start("app", root, cmd, {"decision": "approve"})
    assert mgr.wait_for_url(2.0)  # the pump has drained the fake server's one line
    srv.log.extend(f"line {i}" for i in range(10))
    assert mgr.state()["server"]["log"] == [f"line {i}" for i in range(4, 10)]
    assert mgr.state()["presets"]["laptop"] == {"width": 1440, "height": 900}
    assert mgr.set_device("Laptop") == "laptop" and pv.preset_size("laptop") == (1440, 900)


def test_the_panel_page_has_an_embedded_preview_mode():
    page = bp._INTERACTIVE_PAGE
    assert 'get("embed")==="preview"' in page and ".embed .bar{display:none}" in page
    # Embedded in Preview, the homepage is never auto-opened over the dev server.
    assert "let autoStarted=EMBED;" in page
