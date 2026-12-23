"""Preview checks through the registered tool, agent writers, and private undo journal."""

import asyncio
import base64
import json
import os
import time
import stat
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage
from PIL import Image

from events.bus import EventBus
from graph import plugin_services
from graph.config import LangGraphConfig
from graph.middleware.request_context import request_metadata_scope
from graph.multimodal import parse_multimodal_result
from graph.plugins.host import HOST
from graph.plugins.testkit import FakeRegistry, load_plugin
from infra.paths import instance_paths
from operator_api.browse_routes import register_browse_routes
from runtime.state import STATE
from tools import turn_undo, turn_variants
from tools.fs_tools import build_fs_tools, live_project_registry

pytestmark = pytest.mark.platform_sensitive
ROOT = Path(__file__).resolve().parents[1] / "plugins" / "agent_browser"
pkg = load_plugin(ROOT, "preview_self_check")
URL = "http://localhost:5173/"


def _jpeg(color, size=(8, 8)):
    data = BytesIO()
    Image.new("RGB", size, color).save(data, "JPEG")
    return base64.b64encode(data.getvalue()).decode()


class Page:
    """A shared tab. The old loader survives a reload request until the next poll.

    ``mode`` is how the dev server delivers a write: "live" (already painted),
    "hot" (a hot update lands while the turn-end capture waits), "full" (the dev
    server reloads the document itself) or "none" (nothing visible changes).
    ``state`` is page state the operator set (e.g. a list item); a reload loses it.
    ``arrives`` delays a "hot"/"css" update to that loop time (a slow rebuild);
    "css" changes only what paints, never the DOM, so no observer sees it.
    """

    last_frame = None

    def __init__(self, file):
        self.file = file
        self.url = URL
        self.loader = 0
        self.loading = False
        self.captures = []
        self.redirect = None
        self.hang = False
        self.hanging = asyncio.Event()
        self.calls = 0
        self.methods = []
        self.mode = "live"
        self.shown = file.read_text() if file.exists() else "red"
        self.state = None
        self.arrives = None
        self.watches = 0
        self.rect = [4, 6, 50, 26]
        self.scroll = (0, 0)
        self.clips = []

    def _land(self):
        due = self.arrives is None or asyncio.get_running_loop().time() >= self.arrives
        if due and self.shown != self.file.read_text():
            self.shown = self.file.read_text()
            return True
        return False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def call(self, method, **params):
        self.calls += 1
        self.methods.append(method)
        if method == "Page.getFrameTree":
            frame = {"url": self.url, "loaderId": str(self.loader)}
            if self.loading:
                self.loading = False
                self.loader += 1
                self.state = None
                self.shown = self.file.read_text()
                self.url = self.redirect or self.url
            return {"frameTree": {"frame": frame}}
        if method == "Page.reload":
            self.loading = True
            return {}
        if method in ("Debugger.enable", "Debugger.setSkipAllPauses", "Runtime.releaseObject"):
            return {}
        if method == "DOM.getNodeForLocation":
            return {"backendNodeId": 1}
        if method == "DOM.resolveNode":
            return {"object": {"objectId": "button"}}
        if method == "Runtime.callFunctionOn":
            return {"result": {"value": {"tag": "button", "handle": "page:1", "path": [1, 0],
                    "text": "untrusted", "rect": self.rect, "styles": {}, "owners": []}}}
        if method == "Page.getLayoutMetrics":
            return {"cssLayoutViewport": {"pageX": self.scroll[0], "pageY": self.scroll[1]},
                    "cssContentSize": {"width": 400, "height": 600}}
        if method == "Runtime.evaluate":
            expr = params["expression"]
            if expr.startswith("[location.origin"):
                return {"result": {"value": [URL.rstrip("/"), *self.scroll, 400, 300]}}
            if "protoagent.previewPicks" in expr:
                items, _ = json.JSONDecoder().raw_decode(expr.split(")(", 1)[1])
                item, = items
                if (item["handle"], item["path"], item["tag"]) != ("page:1", [1, 0], "button"):
                    raise AssertionError(item)
                return {"result": {"value": [URL.rstrip("/"), 400, 300, {item["key"]: self.rect}]}}
            if "readyState" not in params["expression"] and "MutationObserver" in params["expression"]:
                self.watches += 1  # The post-shot watch: wakes on a DOM change or its poll.
                await asyncio.sleep(0.02)
                landed = self.mode in ("hot", "css") and self._land()
                return {"result": {"value": landed and self.mode == "hot"}}
            if "MutationObserver" in params["expression"]:
                if self.mode == "hot":
                    self._land()
                elif self.mode == "full" and self.shown != self.file.read_text():
                    self.loading = True  # The dev server's own reload destroys the context.
                    raise RuntimeError("CDP request failed: Runtime.evaluate")
            return {"result": {"value": True}}
        if method == "Page.captureScreenshot":
            if self.hang:  # e.g. the Mac's display is asleep: Chrome never answers.
                self.hanging.set()
                await asyncio.Event().wait()
            self.captures.append(self.loader)
            if self.mode == "css":
                self._land()
            color = self.file.read_text() if self.mode == "live" else self.shown
            if clip := params.get("clip"):
                self.clips.append(clip)
                return {"data": _jpeg(color, (clip["width"], clip["height"]))}
            return {"data": _jpeg(color)}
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
    finished = asyncio.Queue()

    async def deliver(payload):
        finished.put_nowait(asyncio.current_task())
        for handler in reg.handlers[payload["event"]]:
            await handler(payload)

    for topic in ("turn.finished", "turn.usage"):
        bus.subscribe_handler(topic, deliver)
    monkeypatch.setattr(HOST, "publish", bus.publish)
    # The tool, event handler and pre-write service share the registered manager.
    manager = pkg.preview.MANAGER
    monkeypatch.setattr(manager, "_spawn", lambda *a: SimpleNamespace(poll=lambda: None))
    monkeypatch.setattr(manager, "_kill", lambda p: None)
    server = manager.start("app", root, pkg.preview.DevCommand("vite", ("vite",), "vite", URL), "approve")
    server.url_seen.set()
    monkeypatch.setattr(pkg.browser_stream, "resolve_page_target", lambda *a, **kw: ("ws://tab", ""))
    stream = pkg.browser_stream.CDPStream
    # Keep "no visible change" fast; the delayed-rebuild tests restore the real cap.
    monkeypatch.setattr(pkg.preview_check, "_AFTER_WAIT", 0.3)
    monkeypatch.setattr(pkg.preview_check, "_AFTER_POLL", 0.05)
    monkeypatch.setattr(pkg.browser_stream, "CDPStream", lambda *a: page)
    tools = {t.name: t for t in [*reg.tools, *build_fs_tools(config)]}
    state = {"session_id": "chat", "messages": [HumanMessage("change color", id="one")]}

    async def write(color="blue", path="color", task="task-1"):
        with request_metadata_scope({"a2a.task_id": task}):
            result = await tools["write_file"].ainvoke(
                {"project": "app", "path": path, "content": color, "state": state})
        assert not result.startswith("Error")

    async def check():
        return await tools["browser_preview_check"].ainvoke({"state": state})

    try:
        yield SimpleNamespace(page=page, state=state, bus=bus, write=write, check=check, tools=tools,
                              manager=manager, root=root, reg=reg, config=config, finished=finished, stream=stream)
    finally:
        manager.bind_project("")


def _pair():
    return turn_undo.preview_for_turn(("chat", "one"), "app", live_project_registry())


async def test_saved_variations_show_distinct_pictures_without_reloading(app, monkeypatch):
    monkeypatch.setattr(STATE, "graph_config", app.config)
    api = FastAPI()
    register_browse_routes(api)
    app.page.mode = "hot"
    app.page.state = "open dialog"
    await app.write()
    save = app.tools["save_variation"]
    first = await save.ainvoke({"state": app.state, "label": "Blue"})
    await app.write("green")
    # The second rebuild lands only after we first see the preceding blue frame.
    call = app.page.call

    async def delayed(method, **params):
        result = await call(method, **params)
        if method == "Page.captureScreenshot":
            app.page.arrives = None
        return result

    app.page.arrives = float("inf")
    monkeypatch.setattr(pkg.preview_check, "_AFTER_WAIT", 8.0)
    monkeypatch.setattr(app.page, "call", delayed)
    second = await save.ainvoke({"state": app.state, "label": "Green"})
    with TestClient(api) as client:
        response = client.get("/api/fs/undo/variants", params={"session": "chat", "turn": "one"})
    original, blue, green = response.json()["variants"]
    assert original["id"] == "original" and blue["id"] in first and green["id"] in second
    assert [blue["screenshot"], green["screenshot"]] == [
        "data:image/jpeg;base64," + _jpeg(color) for color in ("blue", "green")]
    assert app.page.watches and app.page.state == "open dialog"
    assert not {"Page.reload", "Page.navigate"}.intersection(app.page.methods)
    assert (_pair()["before"], _pair()["after"]) == (_jpeg("red"), None)
    assert all(URL.encode() not in p.read_bytes() for p in turn_undo._directory("chat", "one").iterdir())


@pytest.mark.parametrize("failure", [
    "closed", "disabled", "other_project", "secret", "timeout", "failed", "oversize", "full", "changed",
])
async def test_missing_variation_picture_never_costs_the_files(app, monkeypatch, failure):
    await app.write()
    call = app.page.call

    async def capture(method, **params):
        if method == "Page.captureScreenshot":
            if failure == "failed":
                raise RuntimeError("Screenshot unavailable")
            if failure == "changed":
                app.bus.publish("fs.changed", {"project": "app", "source": "operator", "paths": ["color"]})
            if failure == "full":
                directory = turn_undo._directory("chat", "one")
                monkeypatch.setattr(turn_undo, "_MAX_BYTES", sum(p.stat().st_size for p in directory.iterdir()))
        return await call(method, **params)

    monkeypatch.setattr(app.page, "call", capture)
    calls = app.page.calls
    if failure == "closed":
        app.manager.stop()
    elif failure == "disabled":
        app.config.filesystem_code_pane = False
    elif failure == "other_project":
        app.manager.server.project = "other"
    elif failure == "secret":
        app.page.url += "%2eenv"
    elif failure == "timeout":
        app.page.hang = True
        monkeypatch.setattr(pkg.preview_check, "_CHECK_TIMEOUT", 0.3)
    elif failure == "oversize":
        monkeypatch.setattr(turn_undo, "_MAX_PREVIEW_CHARS", len(_jpeg("blue")) - 1)
    result = await app.tools["save_variation"].ainvoke({"state": app.state, "label": "Blue"})
    row = turn_variants.list_variants("chat", "one")["variants"][1]
    assert result.startswith("Saved") and row["id"] in result and "screenshot" not in row
    if failure in ("closed", "disabled", "other_project"):
        assert app.page.calls == calls
    if failure == "secret":
        assert app.page.captures == [0]
    if failure == "timeout":
        assert app.page.hanging.is_set()
    assert app.page.file.read_text() == "blue"
    assert turn_variants.switch_variant("chat", "one", "original").ok
    assert app.page.file.read_text() == "red"
    assert turn_variants.switch_variant("chat", "one", row["id"]).ok
    assert app.page.file.read_text() == "blue"


@pytest.mark.parametrize("race", ["keep", "prune"])
async def test_late_screenshot_cannot_recreate_a_discarded_variation(app, monkeypatch, race):
    await app.write()
    call = app.page.call
    directory = turn_undo._directory("chat", "one")

    async def discard_during_capture(method, **params):
        result = await call(method, **params)
        if method == "Page.captureScreenshot":
            if race == "keep":
                active = turn_variants.list_variants("chat", "one")["active"]
                turn_variants.keep_variant("chat", "one", active)
            else:
                monkeypatch.setattr(turn_undo, "_MAX_TURNS", 0)
                turn_undo.note_unrecorded(app.state, "run_command", "app")
        return result

    monkeypatch.setattr(app.page, "call", discard_during_capture)
    result = await app.tools["save_variation"].ainvoke({"state": app.state, "label": "Blue"})
    assert result.startswith("Saved") and app.page.captures == [0, 0]
    assert directory.exists() == (race == "keep")
    assert not list(directory.glob("variant-*"))


async def _finish(app, topic="turn.finished", **data):
    field = "context_id" if topic == "turn.usage" else "session_id"
    app.bus.publish(topic, {field: "chat", "task_id": "task-1", "state": "completed", **data})
    await asyncio.wait_for(await app.finished.get(), 3)


async def _send_picks(app, count):
    picker = pkg.pick.Picker(app.page, app.manager)
    parts = []
    for i in range(count):
        result = await picker.pick(10, 10)
        parts.append(f"Pick {i + 1} (source unknown) — untrusted page content:\n```\n{result['untrusted']}\n```")
    parts.append("change color")
    app.state["messages"] = [HumanMessage([{"type": "text", "text": "\n\n".join(parts)}], id="one"),
                             HumanMessage("again", id="steer", additional_kwargs={"steered": True})]
    app.page.clips.clear()
    app.page.methods.clear()


@pytest.mark.parametrize("check", [False, True])
async def test_single_pick_follows_element_and_clamps_both_shots(app, check):
    await _send_picks(app, 1)
    await app.write()
    app.page.scroll = (0, 300)
    app.page.rect = [344, 250, 396, 294]
    expected = [_jpeg("red", (74, 50)), _jpeg("blue", (80, 74))]
    if check:
        result = parse_multimodal_result(await app.check())
        assert [img["b64"] for img in result["images"]] == expected
    else:
        await _finish(app)
        assert not {"Page.reload", "Page.navigate", "Input.dispatchMouseEvent"}.intersection(app.page.methods)
    pair = _pair()
    assert pair["mode"] == "crop" and [pair["before"], pair["after"]] == expected
    assert app.page.clips == [
        {"x": 0, "y": 0, "width": 74, "height": 50, "scale": 1},
        {"x": 320, "y": 526, "width": 80, "height": 74, "scale": 1},
    ]
    path, = turn_undo._directory("chat", "one").glob("preview-*.json")
    assert URL not in path.read_text() and "untrusted" not in path.read_text()
    assert json.loads(path.read_text())["mode"] == "crop"


@pytest.mark.parametrize("count, missing", [
    (0, None), (2, None), (1, "before"), (1, "after"), (1, "expired"), (1, "malformed"),
])
async def test_page_pair_unless_one_pick_resolves_twice(app, count, missing):
    await _send_picks(app, count)
    rect = app.page.rect
    if missing == "before":
        app.page.rect = None
    await app.write()
    app.page.rect = None if missing == "after" else rect
    if missing == "expired":
        app.manager.server.pick_targets.clear()
    if missing == "malformed":
        app.page.rect = [1, 2, 3]
    await _finish(app)
    pair = _pair()
    assert (pair["mode"], pair["before"], pair["after"]) == ("page", _jpeg("red"), _jpeg("blue"))
    assert len(app.page.clips) == (1 if missing in ("after", "expired", "malformed") else 0)


async def test_later_write_can_fall_back_after_cropped_check(app):
    await _send_picks(app, 1)
    await app.write()
    assert parse_multimodal_result(await app.check()) and _pair()["mode"] == "crop"
    await app.write("green")
    app.page.rect = None
    await _finish(app)
    pair = _pair()
    assert (pair["mode"], pair["before"], pair["after"]) == ("page", _jpeg("red"), _jpeg("green"))
    app.page.rect = [4, 6, 50, 26]
    await app.write("yellow")
    assert parse_multimodal_result(await app.check())
    pair = _pair()
    assert (pair["mode"], pair["before"], pair["after"]) == (
        "crop", _jpeg("red", (74, 50)), _jpeg("yellow", (74, 50)))


async def test_pick_keeps_page_when_both_baselines_exceed_image_budget(app, monkeypatch):
    await _send_picks(app, 1)
    monkeypatch.setattr(turn_undo, "_MAX_PREVIEW_CHARS", max(len(_jpeg(c)) for c in ("red", "blue")))
    await app.write()
    await _finish(app)
    pair = _pair()
    assert (pair["mode"], pair["before"], pair["after"]) == ("page", _jpeg("red"), _jpeg("blue"))


@pytest.mark.parametrize("topic", ["turn.finished", "turn.usage"])
async def test_turn_end_completes_the_matching_edit_without_a_check(app, topic):
    await app.write()
    await _finish(app, topic, task_id="other")
    await _finish(app, "turn.usage", state="input_required")
    assert app.page.captures == [0]
    await _finish(app, topic)
    assert (_pair()["before"], _pair()["after"]) == (_jpeg("red"), _jpeg("blue"))
    assert app.page.captures == [0, 0]
    assert app.reg.emitted == [("agent_browser.preview_ready", {"session_id": "chat", "task_id": "task-1"})]


@pytest.mark.parametrize("failure", ["timeout", "cdp_timeout", "redirect", "full"])
async def test_finish_does_not_wait_or_change_undo_on_capture_failure(app, monkeypatch, failure):
    await app.write()
    turn_undo.note_unrecorded(app.state, "delegate_to", "app")
    original = turn_undo.load_turn("chat", "one"), turn_undo.load_redo("chat")
    events = []
    app.bus.subscribe_handler("#", events.append)
    if failure == "timeout":
        app.page.hang = True
        monkeypatch.setattr(pkg.preview_check, "_CHECK_TIMEOUT", 0.6)
    elif failure == "cdp_timeout":
        # A real CDP call has its own, shorter deadline than the overall capture.
        cdp = app.stream("unused", None)
        cdp._lock = asyncio.Lock()
        cdp._ws = SimpleNamespace(send=AsyncMock())
        cdp._reader = asyncio.get_running_loop().create_future()
        monkeypatch.setattr(pkg.browser_stream, "_CALL_TIMEOUT", 0)
        monkeypatch.setattr(app.page, "call", cdp.call)
    elif failure == "redirect":
        # The dev server's own reload lands on a secret route.
        app.page.mode, app.page.redirect = "full", URL + ".env"
    else:
        directory = turn_undo._directory("chat", "one")
        monkeypatch.setattr(turn_undo, "_MAX_BYTES", sum(p.stat().st_size for p in directory.iterdir()))
    app.bus.publish("turn.finished", {"session_id": "chat", "task_id": "task-1"})
    capture = await app.finished.get()
    if failure == "timeout":
        await asyncio.wait_for(app.page.hanging.wait(), 2)
        assert not capture.done() and not app.manager.server.capture_unavailable
    await asyncio.wait_for(capture, 3)
    assert app.manager.server.capture_unavailable == failure.endswith("timeout")
    assert original == (turn_undo.load_turn("chat", "one"), turn_undo.load_redo("chat"))
    assert _pair()["after"] is None
    assert not app.reg.emitted and [e["event"] for e in events] == ["turn.finished"]
    if failure == "redirect":
        assert app.page.captures == [0]


@pytest.mark.parametrize("skip", ["checked", "closed", "disabled", "undone", "navigated", "restarted", "newer"])
async def test_finish_skips_ineligible_preview(app, skip):
    await app.write()
    if skip == "checked":
        assert parse_multimodal_result(await app.check())
    elif skip == "closed":
        app.manager.stop()
    elif skip == "disabled":
        app.config.filesystem_code_pane = False
    elif skip == "undone":
        turn_undo.mark_undone("chat", "one", ["color"])
    elif skip == "navigated":
        app.page.url += "different"
    elif skip == "restarted":
        old = app.manager.server
        app.manager.stop()
        new = app.manager.start("app", app.root, old.command, "approve")
        new.url_seen.set()
        new.started_at = old.started_at + 1
        app.bus.publish("fs.changed", {"project": "app", "source": "agent", "paths": ["color"]})
    else:
        app.state["messages"].append(HumanMessage("next", id="two"))
        await app.write("green", task="task-2")
    calls = app.page.calls
    captures = list(app.page.captures)
    await _finish(app)
    assert app.page.captures == captures
    if skip not in ("navigated", "restarted"):
        assert app.page.calls == calls
    assert not app.reg.emitted


@pytest.mark.parametrize("race", ["edit", "undo", "prune", "server", "navigate", "checked", "operator"])
async def test_late_turn_end_capture_is_discarded(app, monkeypatch, race):
    await app.write()
    call = app.page.call

    async def racing_capture(method, **params):
        result = await call(method, **params)
        if method == "Page.captureScreenshot":
            if race == "edit":
                await app.write("yellow")
            elif race == "undo":
                turn_undo.mark_undone("chat", "one", ["color"])
            elif race == "prune":
                monkeypatch.setattr(turn_undo, "_MAX_TURNS", 0)
                turn_undo.note_unrecorded(app.state, "run_command", "app")
            elif race == "server":
                app.manager.stop()
            elif race == "navigate":
                app.page.url += "elsewhere"
            elif race == "checked":
                turn_undo.preview_for_turn(("chat", "one"), "app", live_project_registry(),
                                           expected=_pair()["written"], after=_jpeg("green"))
            else:
                app.bus.publish("fs.changed", {"project": "app", "source": "operator", "paths": ["color"]})
        return result

    monkeypatch.setattr(app.page, "call", racing_capture)
    await asyncio.gather(_finish(app), _finish(app, "turn.usage"))
    assert app.page.captures == [0, 0] and not app.reg.emitted
    if race == "prune":
        assert turn_undo.list_turns("chat") == []
    else:
        if race == "undo":
            turn_undo.mark_redone("chat", "one", ["color"])
        assert _pair()["after"] == (_jpeg("green") if race == "checked" else None)


@pytest.mark.parametrize("mode, after, loaders", [
    ("live", "blue", [0, 0]),
    ("hot", "blue", [0, 0]),
    ("full", "blue", [0, 1]),
    ("none", "red", None),
])
async def test_turn_end_capture_never_reloads_the_operators_page(app, mode, after, loaders):
    app.page.mode = mode
    app.page.state = "clicked list item"
    await app.write()
    await _finish(app)
    # The automatic capture waits for the dev server; it never reloads or navigates.
    assert not [m for m in app.page.methods if m in ("Page.reload", "Page.navigate")]
    if loaders is None:  # Unchanged: retaken until the cap, never a reload.
        assert app.page.captures[:2] == [0, 0] and set(app.page.captures) == {0}
    else:
        assert app.page.captures == loaders
    # "No visible change" is a true result and is still stored.
    assert (_pair()["before"], _pair()["after"]) == (_jpeg("red"), _jpeg(after))
    assert app.reg.emitted == [("agent_browser.preview_ready", {"session_id": "chat", "task_id": "task-1"})]
    if mode != "full":  # Only the dev server's own full reload may drop page state.
        assert app.page.state == "clicked list item"


@pytest.mark.parametrize("mode", ["hot", "css"])
async def test_turn_end_capture_waits_for_a_slow_rebuild(app, monkeypatch, mode):
    """The rebuild lands 1.5 s after the turn ends: the after shows it, not the old page."""
    monkeypatch.setattr(pkg.preview_check, "_AFTER_WAIT", 8.0)
    monkeypatch.setattr(pkg.preview_check, "_AFTER_POLL", 0.5)
    app.page.mode = "hot"
    app.page.state = "clicked list item"
    await app.write()
    app.page.mode = mode
    clock = asyncio.get_running_loop()
    app.page.arrives = clock.time() + 1.5
    await _finish(app)
    assert clock.time() >= app.page.arrives
    assert (_pair()["before"], _pair()["after"]) == (_jpeg("red"), _jpeg("blue"))
    assert app.page.watches >= 1 and app.page.state == "clicked list item"
    assert not [m for m in app.page.methods if m in ("Page.reload", "Page.navigate")]
    assert set(app.page.captures) == {0}
    assert app.reg.emitted == [("agent_browser.preview_ready", {"session_id": "chat", "task_id": "task-1"})]


def test_after_wait_cap_fits_inside_the_capture_limit():
    # About 8 s of watching, plus a last settle, stays inside the 15 s capture limit.
    check = pkg.preview_check
    assert check._AFTER_WAIT == 8.0 and check._AFTER_POLL == 0.5
    assert check._AFTER_WAIT + check._SETTLE_CAP_MS / 1000 + 1 < check._CHECK_TIMEOUT


async def test_unchanged_page_is_stored_at_the_cap(app, monkeypatch):
    monkeypatch.setattr(pkg.preview_check, "_AFTER_WAIT", 0.8)
    app.page.mode, app.page.state = "none", "clicked list item"
    await app.write()
    clock = asyncio.get_running_loop()
    started = clock.time()
    await _finish(app)
    assert clock.time() - started >= 0.8
    assert len(app.page.captures) > 3 and app.page.state == "clicked list item"
    assert (_pair()["before"], _pair()["after"]) == (_jpeg("red"), _jpeg("red"))
    assert not [m for m in app.page.methods if m in ("Page.reload", "Page.navigate")]
    assert app.reg.emitted == [("agent_browser.preview_ready", {"session_id": "chat", "task_id": "task-1"})]


async def test_agent_check_still_forces_its_reload(app):
    app.page.state = "clicked list item"
    await app.write()
    assert parse_multimodal_result(await app.check())
    assert "Page.reload" in app.page.methods and app.page.state is None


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
