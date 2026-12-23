"""Preview checks through the registered tool, agent writers, and private undo journal."""

import asyncio
import base64
import os
import time
import stat
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage
from PIL import Image

from events.bus import EventBus
from graph import plugin_services
from graph.config import LangGraphConfig
from graph.multimodal import parse_multimodal_result
from graph.plugins.host import HOST
from graph.plugins.testkit import FakeRegistry, load_plugin
from infra.paths import instance_paths
from tools import turn_undo
from tools.fs_tools import build_fs_tools, live_project_registry

pytestmark = pytest.mark.platform_sensitive
ROOT = Path(__file__).resolve().parents[1] / "plugins" / "agent_browser"
pkg = load_plugin(ROOT, "preview_self_check")
URL = "http://localhost:5173/"


def _jpeg(color):
    data = BytesIO()
    Image.new("RGB", (8, 8), color).save(data, "JPEG")
    return base64.b64encode(data.getvalue()).decode()


class Page:
    """A shared tab. The old loader survives a reload request until the next poll."""

    def __init__(self, file):
        self.file = file
        self.url = URL
        self.loader = 0
        self.loading = False
        self.captures = []
        self.redirect = None
        self.hang = False
        self.calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def call(self, method, **params):
        self.calls += 1
        if method == "Page.getFrameTree":
            frame = {"url": self.url, "loaderId": str(self.loader)}
            if self.loading:
                self.loading = False
                self.loader += 1
                self.url = self.redirect or self.url
            return {"frameTree": {"frame": frame}}
        if method == "Page.reload":
            self.loading = True
            return {}
        if method == "Runtime.evaluate":
            return {"result": {"value": True}}
        if method == "Page.captureScreenshot":
            if self.hang:  # e.g. the Mac's display is asleep: Chrome never answers.
                await asyncio.Event().wait()
            self.captures.append(self.loader)
            return {"data": _jpeg(self.file.read_text())}
        raise AssertionError(method)


@pytest.fixture
def app(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "project"
    root.mkdir()
    page = Page(root / "color")
    page.file.write_text("red")
    config = LangGraphConfig(filesystem_enabled=True, filesystem_code_pane=True,
                             filesystem_projects=[{"name": "app", "path": str(root), "write": True}])
    monkeypatch.setattr(HOST, "config", lambda: config)
    probe = pkg.preflight.Probe("agent-browser", cli_path="agent-browser", chrome="ok")
    monkeypatch.setattr(pkg.preflight, "report", lambda *a: probe)
    reg = FakeRegistry({}, plugin_id="agent_browser", plugin_dir=ROOT)
    pkg.register(reg)
    monkeypatch.setattr(plugin_services, "_SERVICES", reg.services)
    bus = EventBus()
    for handler in reg.handlers["fs.changed"]:
        bus.subscribe_handler("fs.changed", handler)
    monkeypatch.setattr(HOST, "publish", bus.publish)
    # The tool, event handler and pre-write service share the registered manager.
    manager = pkg.preview.MANAGER
    monkeypatch.setattr(manager, "_spawn", lambda *a: SimpleNamespace(poll=lambda: None))
    monkeypatch.setattr(manager, "_kill", lambda p: None)
    server = manager.start("app", root, pkg.preview.DevCommand("vite", ("vite",), "vite", URL), "approve")
    server.url_seen.set()
    monkeypatch.setattr(pkg.browser_stream, "resolve_page_target", lambda *a, **kw: ("ws://tab", ""))
    monkeypatch.setattr(pkg.browser_stream, "CDPStream", lambda *a: page)
    tools = {t.name: t for t in [*reg.tools, *build_fs_tools(config)]}
    state = {"session_id": "chat", "messages": [HumanMessage("change color", id="one")]}

    async def write(color="blue", path="color"):
        result = await tools["write_file"].ainvoke(
            {"project": "app", "path": path, "content": color, "state": state})
        assert not result.startswith("Error")

    async def check():
        return await tools["browser_preview_check"].ainvoke({"state": state})

    try:
        yield SimpleNamespace(page=page, state=state, bus=bus, write=write, check=check, tools=tools,
                              manager=manager, root=root, reg=reg)
    finally:
        manager.bind_project("")


def _pair():
    return turn_undo.preview_for_turn(("chat", "one"), "app", live_project_registry())


async def test_check_after_edits_keeps_original_and_waits_for_reload(app):
    await app.write()
    app.state["messages"].append(HumanMessage("again", id="steer", additional_kwargs={"steered": True}))
    await app.write("green")
    result = parse_multimodal_result(await app.check())
    assert [img["b64"] for img in result["images"]] == [_jpeg("red"), _jpeg("green")]
    assert app.page.captures == [0, 1]
    assert (_pair()["before"], _pair()["after"]) == (_jpeg("red"), _jpeg("green"))
    await app.write("yellow")
    assert _pair()["after"] is None
    assert parse_multimodal_result(await app.check())
    assert (_pair()["before"], _pair()["after"]) == (_jpeg("red"), _jpeg("yellow"))
    assert turn_undo.load_turn("chat", "one")["files"]["color"]["prior"] == b"red"
    app.state["session_id"] = "other"
    assert (await app.check()).startswith("Error")
    assert app.page.captures == [0, 1, 2]


@pytest.mark.parametrize("limit", ["turns", "bytes"])
async def test_pair_private_and_pruned_with_journal(app, monkeypatch, limit):
    await app.write()
    assert parse_multimodal_result(await app.check())
    pair, = (instance_paths().instance_root / "turn-undo").glob("*/*/preview-*.json")
    if os.name != "nt":
        assert stat.S_IMODE(pair.stat().st_mode) == 0o600
        assert stat.S_IMODE(pair.parent.stat().st_mode) == 0o700
    if limit == "turns":
        monkeypatch.setattr(turn_undo, "_MAX_TURNS", 1)
    else:
        monkeypatch.setattr(turn_undo, "_MAX_BYTES", sum(p.stat().st_size for p in pair.parent.iterdir()))
    app.state["messages"].append(HumanMessage("next", id="two"))
    await app.write("green")
    assert not pair.parent.exists()
    with pytest.raises(FileNotFoundError):
        _pair()


@pytest.mark.parametrize("url,path", [(URL + "%2eenv", "color"), (URL + "?path=.ssh%2Fconfig", "color"),
                                     ("https://other.invalid/", "color"), (URL, "credentials.json")])
async def test_never_captures_protected_or_foreign_views(app, url, path):
    app.page.url = url
    await app.write(path=path)
    assert (await app.check()).startswith("Error")
    assert app.page.captures == []


async def test_redirect_to_secret_during_reload_does_not_complete_pair(app):
    await app.write()
    app.page.redirect = URL + "secrets.yaml"
    assert (await app.check()).startswith("Error")
    assert app.page.captures == [0]
    assert _pair()["after"] is None


class _Deadline:
    """The check module's asyncio, with a fake clock: its poll sleep takes no real time
    and the check's deadline elapses during the poll after `polls` reach `after`."""

    def __init__(self, polls, after):
        self._polls, self._after = polls, after

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, _delay):
        await asyncio.sleep(0)
        if len(self._polls) >= self._after:
            raise TimeoutError


class _Ticks:
    """The time module as the edit journal and the fs.changed handler see it, with a
    monotonic_ns that advances on every read. The test orders a reload stamp before a
    write stamp; the platform clock need not. CPython 3.12 on Windows reads
    GetTickCount64 (~15.6 ms ticks), so the blue reload and the green write could stamp
    the same tick and `changed_since`'s `>=` would take the old reload for the new write."""

    def __init__(self):
        self._now = 0

    def __getattr__(self, name):
        return getattr(time, name)

    def monotonic_ns(self):
        self._now += 1
        return self._now


async def test_missing_latest_event_cannot_reuse_a_previous_reload(app, monkeypatch):
    # No wall clock anywhere: the pre-write baseline cannot time out on a slow runner
    # (which would mark the display asleep), and the check's deadline is driven below.
    monkeypatch.setattr(pkg.preview_check, "_BEFORE_TIMEOUT", None)
    # Nor a platform clock coarse enough to stamp the blue reload and green write alike.
    ticks = _Ticks()
    monkeypatch.setattr(turn_undo, "time", ticks)
    monkeypatch.setattr(pkg.preview, "time", ticks)
    await app.write()
    assert app.page.captures == [0] and not app.manager.server.capture_unavailable
    monkeypatch.setattr(HOST, "publish", None)
    await app.write("green")
    app.bus.publish("fs.changed", {"project": "other", "paths": ["color"], "source": "agent"})
    polls, changed_since = [], app.manager.changed_since

    def spy(*args):
        polls.append(changed_since(*args))
        return polls[-1]

    monkeypatch.setattr(app.manager, "changed_since", spy)
    monkeypatch.setattr(pkg.preview_check, "asyncio", _Deadline(polls, after=3))
    assert "timed out" in await app.check()
    # Every poll saw the blue write's reload as too old for the green write.
    assert polls == [False, False, False]
    assert app.page.captures == [0]
    assert _pair()["after"] is None


async def test_late_capture_cannot_overwrite_a_newer_edit(app, monkeypatch):
    await app.write()
    call = app.page.call

    async def racing_capture(method, **params):
        result = await call(method, **params)
        if method == "Page.captureScreenshot":
            await app.write("yellow")
        return result

    monkeypatch.setattr(app.page, "call", racing_capture)
    assert (await app.check()).startswith("Error")
    assert _pair()["after"] is None
    monkeypatch.setattr(app.page, "call", call)
    assert parse_multimodal_result(await app.check())
    assert _pair()["after"] == _jpeg("yellow")


async def test_missing_baseline_never_becomes_an_after_or_breaks_undo(app):
    app.tools["edit_file"].invoke({"project": "app", "path": "color", "old": "red", "new": "blue",
                                    "state": app.state})
    assert app.page.captures == [0]
    pair, = (instance_paths().instance_root / "turn-undo").glob("*/*/preview-*.json")
    pair.unlink()
    assert (await app.check()).startswith("Error")
    assert app.page.captures == [0]
    assert turn_undo.load_turn("chat", "one")["files"]["color"]["prior"] == b"red"


def _before(app):
    return app.reg.services["agent_browser.preview_before"]


@pytest.fixture
def asleep(app, monkeypatch):
    monkeypatch.setattr(pkg.preview_check, "_BEFORE_TIMEOUT", 0.2)
    app.page.hang = True
    return app


async def test_capture_timeout_marks_server_and_later_edits_skip_the_browser(asleep):
    app = asleep
    server = app.manager.server
    await app.write()
    assert server.capture_unavailable and app.page.captures == []
    calls = app.page.calls
    started = time.monotonic()
    assert await asyncio.to_thread(_before(app), "app", app.root) is None
    assert time.monotonic() - started < 0.1
    assert app.page.calls == calls
    # No before picture this turn: the check explains why instead of "no eligible pair".
    assert await app.check() == pkg.preview_check._ASLEEP


async def test_check_capture_timeout_says_display_may_be_asleep(app, monkeypatch):
    await app.write()
    app.page.hang = True
    monkeypatch.setattr(pkg.preview_check, "_CHECK_TIMEOUT", 0.3)
    assert await app.check() == pkg.preview_check._ASLEEP
    assert not app.manager.server.capture_unavailable
    # Other failures keep their messages when no capture is involved.
    app.page.hang = False
    app.page.url = "https://other.invalid/"
    assert (await app.check()).startswith("Error: could not verify")


async def test_successful_check_capture_clears_the_mark(app):
    server = app.manager.server
    await app.write()
    server.capture_unavailable = True
    await app.write("green")
    assert parse_multimodal_result(await app.check())
    assert not server.capture_unavailable
    assert await asyncio.to_thread(_before(app), "app", app.root) is not None


async def test_cleared_mark_after_pick_resumes_before_capture(asleep):
    app = asleep
    await app.write()
    server = app.manager.server
    assert server.capture_unavailable
    app.page.hang = False
    captures = list(app.page.captures)
    server.capture_unavailable = False  # what a successful pick screenshot does (test_agent_browser_pick)
    assert await asyncio.to_thread(_before(app), "app", app.root) is not None
    assert app.page.captures == [*captures, 0]


async def test_new_dev_server_instance_ignores_an_older_servers_mark(asleep):
    app = asleep
    await app.write()
    old = app.manager.server
    assert old.capture_unavailable
    app.manager.stop()
    new = app.manager.start("app", app.root, pkg.preview.DevCommand("vite", ("vite",), "vite", URL), "approve")
    new.started_at = old.started_at + 1
    new.url_seen.set()
    assert new is not old and not new.capture_unavailable
    app.page.hang = False
    assert await asyncio.to_thread(_before(app), "app", app.root) is not None
    assert old.capture_unavailable
