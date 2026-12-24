"""Workspace Preview picks through a scripted Chrome page socket, no dev server required."""

from __future__ import annotations

import asyncio
import base64
import importlib
import io
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from graph.plugins.testkit import load_plugin

pkg = load_plugin(Path(__file__).resolve().parents[1] / "plugins" / "agent_browser", "agent_browser")
bp = importlib.import_module(f"{pkg.__name__}.browser_panel")
pick, pv, bs = bp.pick, bp.preview, bp.browser_stream

ORIGIN = "http://localhost:5173"
MODULE = ORIGIN + "/src/App.jsx"
LIB = f"    at exports.jsxDEV ({ORIGIN}/node_modules/.vite/deps/react_jsx-dev-runtime.js?v=123:218:88)"
STACK = f"Error: react-stack-top-frame\n{LIB}\n    at App ({MODULE}:20:21)"
SOURCE = """import {createRoot} from 'react-dom/client'
function App() {return <div>
  <a href="#">first</a>
  <a href="#">second</a>
</div>}
"""
# Vite React 19 fixture: generated line 20 column 21 maps to the first
# link. Includes negative deltas, an earlier segment and named mappings.
MAPPINGS = ("AAEE;;;;;;;;;;;;;;;;AAFF,SAAQA,kBAAiB;AACzB,SAASC,MAAM;AAAC,SAAO,uBAAC,SACtB;"
            "AAAA,2BAAC,OAAE,MAAK,KAAI,qBAAZ")


def _content(result):
    inner, marker = pick.boundaries.unwrap(result["untrusted"])
    assert marker
    return json.loads(inner)


class Chrome:
    def __init__(self):
        self.messages = asyncio.Queue()
        self.loaded = SOURCE
        self.text = "first"
        self.styles = {"color": "rgb(1, 2, 3)", "margin": "x" * 500, "other": "ignore"}
        self.source = "App.jsx"
        self.reloads = 0
        self.owners = [{"tag": "a", "stack": STACK}]
        self.clicks = []
        self.capture_error = None
        self.on_reload = lambda: None
        self.in_gap = lambda: None   # after the load event, before the HMR socket opens
        self.after_hmr = lambda: None  # just after the HMR socket opens
        self.hmr = "vite-hmr"
        self.calls = []
        self.located = []
        self.origin = ORIGIN

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.messages.get()

    def emit(self, method, **params):
        self.messages.put_nowait(json.dumps({"method": method, "params": params}))

    def script(self, url=MODULE):
        data = json.dumps({"version": 3, "sources": [self.source], "sourcesContent": [self.loaded],
                           "mappings": MAPPINGS}).encode()
        self.emit("Debugger.scriptParsed", url=url,
                  sourceMapURL="data:application/json;base64," + base64.b64encode(data).decode())

    async def send(self, raw):
        message = json.loads(raw)
        cmd, params = message["method"], message["params"]
        self.calls.append(cmd)
        result = {}
        if cmd == "Debugger.enable":
            self.script()
        elif cmd == "Runtime.evaluate" and "protoagent.previewPicks" in params["expression"]:
            self.located.append(params["expression"])
            result = {"result": {"value": [self.origin, 200, 100, {"a1": [5, 6, 50, 30], "gone": None}]}}
        elif cmd == "Runtime.evaluate" and not params.get("awaitPromise"):
            result = {"result": {"value": [ORIGIN, 21, 490, 200, 100]}}
        elif cmd == "DOM.getNodeForLocation":
            result = {"backendNodeId": 1 if (params["x"], params["y"]) == (41, 505) else 2}
        elif cmd == "DOM.resolveNode":
            result = {"object": {"objectId": str(params["backendNodeId"])}}
        elif cmd == "Runtime.callFunctionOn":
            value = {"identity": ["link"], "tag": "a", "handle": f"page-{self.reloads}", "text": self.text if params["objectId"] == "1" else "other",
                     "styles": self.styles,
                     "rect": [10, 10, 50, 30], "owners": self.owners, "page": "/docs?x=1"}
            result = {"result": {"value": value}}
        elif cmd == "Page.captureScreenshot":
            if self.capture_error:
                raise self.capture_error
            result = {"data": "anBlZw=="}
        elif cmd == "Page.reload":
            self.reloads += 1
            self.on_reload()
            self.emit("Page.frameNavigated", frame={"id": "main"})
            self.script()
            self.emit("Page.loadEventFired")
            self.in_gap()
            # The page's Vite client connects its HMR socket (plus an unrelated app socket).
            self.emit("Network.webSocketCreated", requestId="app", url="ws://localhost:5173/chat")
            self.emit("Network.webSocketHandshakeResponseReceived", requestId="app",
                      response={"status": 101, "headers": {}})
            self.emit("Network.webSocketCreated", requestId=f"hmr{self.reloads}", url="ws://localhost:5173/?token=t")
            self.emit("Network.webSocketHandshakeResponseReceived", requestId=f"hmr{self.reloads}",
                      response={"status": 101, "headers": {"Sec-WebSocket-Protocol": self.hmr}})
            self.after_hmr()
        elif cmd == "Input.dispatchMouseEvent":
            self.clicks.append(params["type"])
        self.messages.put_nowait(json.dumps({"id": message["id"], "result": result}))


@pytest.fixture
def page(tmp_path):
    path = tmp_path / "src" / "App.jsx"
    path.parent.mkdir()
    path.write_bytes(SOURCE.encode())
    manager = pv.PreviewManager()
    manager._server = pv.DevServer("app", str(tmp_path), SimpleNamespace(framework="vite"),
                                   SimpleNamespace(poll=lambda: None), ORIGIN + "/")
    manager.server.url_seen.set()
    return SimpleNamespace(manager=manager, chrome=Chrome(), path=path)


@pytest.fixture
async def session(page):
    cdp = bs.CDPStream("unused", None)
    cdp._ws = page.chrome
    cdp._lock = asyncio.Lock()
    cdp._reader = asyncio.create_task(cdp._read_loop())
    frame = io.BytesIO()
    Image.new("RGB", (400, 200), "red").save(frame, "JPEG")
    cdp.last_frame = frame.getvalue(), {"deviceWidth": 200, "deviceHeight": 100,
                                        "scrollOffsetX": 21, "scrollOffsetY": 490}
    try:
        yield pick.Picker(cdp, page.manager)
    finally:
        cdp.reader_task.cancel()
        await asyncio.gather(cdp.reader_task, return_exceptions=True)


@pytest.fixture
def design_check(monkeypatch, tmp_path):
    class DesignCheck:
        name = "ds_check"
        metadata = {"packages": ["@example/ui"]}

        async def ainvoke(self, args):
            return "use --pl-color-link" if "rgb(1, 2, 3)" in args["code"] else None

    (tmp_path / "package.json").write_text('{"dependencies":{"@example/ui":"1"}}')
    monkeypatch.setattr(pick, "_ds_check", None)
    pick.bind_design_tools([DesignCheck()], None)


async def test_scrolled_vite_pick_includes_verified_location_crop_and_untrusted_styles(session, design_check):
    result = await session.pick(20, 15)
    data = _content(result)
    assert (data["file"], result["line"], result["line_status"]) == ("src/App.jsx", 3, "exact")
    assert result["number"] == 1 and not result["reloaded"]
    assert data["text"] == "first" and data["design_system"].endswith("\nuse --pl-color-link")
    assert data["styles"] == {"color": "rgb(1, 2, 3)", "margin": "x" * 128}
    assert "screenshot_error" not in result
    with Image.open(io.BytesIO(base64.b64decode(result["screenshot"]))) as crop:
        assert crop.size == (80, 40)


@pytest.mark.parametrize("error", [RuntimeError, TimeoutError])
async def test_capture_failure_keeps_numbered_pick_and_recovers_on_next_click(page, session, design_check, error):
    session.cdp.last_frame = None
    page.chrome.capture_error = error("private page details")
    result = await session.pick(20, 15)
    data = _content(result)
    assert (result["t"], result["number"], result["screenshot"]) == ("pick", 1, None)
    assert result["screenshot_error"] == "Picture missing: the screenshot could not be taken"
    assert (data["file"], result["line"], result["line_status"]) == ("src/App.jsx", 3, "exact")
    assert data["styles"] == {"color": "rgb(1, 2, 3)", "margin": "x" * 128}
    assert data["text"] == "first" and data["design_system"].endswith("\nuse --pl-color-link")

    page.chrome.capture_error = None
    again = await session.pick(20, 15)
    assert again["number"] == 2 and again["screenshot"] == "anBlZw=="
    assert "screenshot_error" not in again


async def test_pick_screenshot_clears_capture_unavailable_mark_only_on_success(page, session, design_check):
    server = page.manager.server
    server.capture_unavailable = True
    session.cdp.last_frame = None
    page.chrome.capture_error = TimeoutError("asleep")
    assert (await session.pick(20, 15))["screenshot"] is None
    assert server.capture_unavailable
    page.chrome.capture_error = None
    assert (await session.pick(20, 15))["screenshot"] == "anBlZw=="
    assert not server.capture_unavailable


async def test_element_and_source_lookup_failures_still_abort_pick(page, session, monkeypatch):
    with pytest.raises(ValueError):
        await session.pick(-1, 15)
    monkeypatch.setattr(pick.ViteResolver, "resolve", AsyncMock(side_effect=RuntimeError("source lookup")))
    with pytest.raises(RuntimeError, match="source lookup"):
        await session.pick(20, 15)
    assert page.manager.server.picks == 0


@pytest.mark.parametrize("shift", [1, -1])
async def test_hot_update_keeps_original_script_even_if_old_line_now_holds_second_link(page, session, shift):
    await session.prepare()
    current = "\n" + SOURCE if shift > 0 else SOURCE.split("\n", 1)[1]
    page.path.write_bytes(current.encode())
    page.chrome.loaded = current
    page.chrome.script(MODULE + "?t=123")
    result = await session.pick(20, 15)
    assert (result["line"], result["line_status"], result["reloaded"]) == (3 + shift, "remapped", False)


async def test_conflicting_maps_for_same_url_cannot_authenticate_a_stack(page, session):
    await session.prepare()
    page.chrome.loaded = SOURCE.split("\n", 1)[1]
    page.path.write_bytes(page.chrome.loaded.encode())
    page.chrome.script()
    result = await session.pick(20, 15)
    assert result["line_status"] == "approximate" and result["line"] is None


@pytest.mark.parametrize("reload_case", ["fresh", "no_snapshot", "wrong_tag", "other_element"])
async def test_uncertain_location_reloads_once_then_requires_both_checks_and_same_element(page, session, reload_case):
    current = SOURCE.replace('href="#"', 'href="/new"')
    if reload_case == "wrong_tag":
        current = current.replace("<a ", "<abbr ")
    page.path.write_bytes(current.encode())
    os.utime(page.path, (1_700_000_000, 1_700_000_000))  # stale before the pick

    def reload():
        page.chrome.loaded = None if reload_case == "no_snapshot" else current
        if reload_case == "other_element":
            page.chrome.text = "other"

    page.chrome.on_reload = reload
    result = await session.pick(20, 15)
    assert result["reloaded"] and page.chrome.reloads == 1
    if reload_case == "fresh":
        assert (result["original_handle"], result["cursor"]["handle"]) == ("page-0", "page-1")
        assert result["cursor"]["page"] == "/docs?x=1"   # where it was picked: a flip reveals it only there
    assert result["line_status"] == ("exact" if reload_case == "fresh" else "approximate")


def _gap_reload(page, writes: int):
    """An approximate pick whose reload serves the file as it is on disk, with ``writes``
    project writes landing after the reload is sent and before the HMR socket opens."""
    page.path.write_bytes(SOURCE.replace('href="#"', 'href="/v1"').encode())   # stale snapshot
    os.utime(page.path, (1_700_000_000, 1_700_000_000))

    def reload():
        page.chrome.loaded = page.path.read_text()

    def gap():
        for n in range(writes):
            page.path.write_bytes(SOURCE.replace('href="#"', f'href="/v{n + 2}"').encode())
            page.manager.on_fs_changed({"data": {"project": "app", "paths": ["src/App.jsx"], "source": "agent"}})

    page.chrome.on_reload, page.chrome.in_gap = reload, gap


@pytest.mark.parametrize("writes", [0, 1, 3])
async def test_write_between_reload_and_hmr_connect_reloads_exactly_once_more(page, session, writes):
    _gap_reload(page, writes)
    result = await session.pick(20, 15)
    newest = page.path.read_text()
    # A write the dev server saw with no HMR client listening is never replayed: only one
    # more reload shows it. No write, no extra reload; several, still one (never a loop).
    assert page.chrome.reloads == (2 if writes else 1)
    assert page.chrome.calls.count("Page.reload") == page.chrome.reloads
    assert page.chrome.loaded == newest
    assert result["reloaded"] and result["line_status"] == "exact"
    assert page.chrome.calls.count("Network.enable") == page.chrome.calls.count("Network.disable") == 1


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("when", ["in_gap", "100ms_before"])
async def test_editor_save_reaches_vite_page_without_fs_changed(page, session, when, monkeypatch):
    _gap_reload(page, 0)
    cached = page.path.read_text()
    newest = cached.replace("first", "updated")

    def save():
        temp = page.path.with_suffix(".tmp")
        temp.write_bytes(newest.encode())
        temp.replace(page.path)

    def reload():
        # The watcher hasn't invalidated the old module for the first request.
        page.chrome.loaded = cached if page.chrome.reloads == 1 else page.path.read_text()

    page.chrome.on_reload = reload
    if when == "100ms_before":
        save()
        stamp = page.path.stat().st_mtime_ns
        real, start = time.time_ns, time.time_ns()
        # The mark is taken 100 ms after the save; the wall clock still advances.
        monkeypatch.setattr(time, "time_ns", lambda: stamp + 100_000_000 + real() - start)
    else:
        page.chrome.in_gap = lambda: page.chrome.reloads == 1 and save()
    await session.pick(20, 15)
    assert (page.chrome.reloads, page.chrome.loaded) == (2, newest)


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("navigated", [False, True])
async def test_save_in_another_vite_module_only_retries_on_same_page(page, session, navigated):
    _gap_reload(page, 0)
    module = page.path.with_name("label.js")
    module.write_text("export default 'old'")
    os.utime(module, (1_700_000_000, 1_700_000_000))

    def gap():
        if page.chrome.reloads == 1:
            page.chrome.emit("Debugger.scriptParsed", url=ORIGIN + "/src/label.js?t=123")
            module.write_text("export default 'new'")
            if navigated:
                page.chrome.emit("Page.frameNavigated", frame={"id": "main"})
                page.chrome.emit("Page.loadEventFired")
                page.manager.on_fs_changed({"data": {"project": "app", "paths": ["src/label.js"]}})

    page.chrome.in_gap = gap
    await session.pick(20, 15)
    assert page.chrome.reloads == (1 if navigated else 2)


@pytest.mark.platform_sensitive
async def test_retry_waits_for_dev_server_to_serve_a_write_just_after_hmr_connect(page, session):
    """Real console trace: the write lands ~15 ms after the HMR socket opened and the retry
    went out ~37 ms later, before Vite invalidated the module, so it loaded the old code."""
    _gap_reload(page, 0)
    cached = page.path.read_text()
    newest = cached.replace("first", "updated")
    written = []

    def reload():
        # The fake dev server keeps serving the OLD module until 150 ms after the write.
        fresh = written and time.monotonic() - written[0] >= 0.15
        page.chrome.loaded = page.path.read_text() if fresh else cached

    def write():
        if page.chrome.reloads == 1:
            page.path.write_text(newest)
            written.append(time.monotonic())

    page.chrome.on_reload, page.chrome.after_hmr = reload, write
    await session.pick(20, 15)
    assert (page.chrome.reloads, page.chrome.loaded) == (2, newest)


async def test_pick_without_recent_write_never_polls_before_returning(page, session, monkeypatch):
    _gap_reload(page, 0)
    checks = []
    real = pick._recent_source
    monkeypatch.setattr(pick, "_recent_source", lambda *a: checks.append(a) or real(*a))
    await session.pick(20, 15)
    assert page.chrome.reloads == 1 and len(checks) == 1   # one decision, no settle polling


async def test_unrecognized_hmr_socket_waits_out_the_bound_then_keeps_the_pick(page, session, monkeypatch):
    # No vite-hmr socket ever opens: the load still counts, the wait stays bounded.
    real = asyncio.wait_for

    async def short(aw, timeout):
        return await real(aw, min(timeout, 0.2))

    monkeypatch.setattr(pick.asyncio, "wait_for", short)
    page.chrome.hmr = "other"
    _gap_reload(page, 1)
    result = await session.pick(20, 15)
    assert result["reloaded"] and page.chrome.reloads == 2   # the write still counts after the bound
    assert page.chrome.loaded == page.path.read_text()


async def test_exact_pick_never_reloads_or_watches_the_network(page, session):
    page.manager.on_fs_changed({"data": {"project": "app", "paths": ["src/App.jsx"], "source": "agent"}})
    result = await session.pick(20, 15)
    assert result["line_status"] == "exact" and not result["reloaded"]
    assert "Page.reload" not in page.chrome.calls and "Network.enable" not in page.chrome.calls


def test_hmr_socket_signal_per_framework():
    assert pick._hmr_socket("vite", "ws://localhost:24678/", "vite-hmr")
    assert not pick._hmr_socket("vite", "ws://localhost:5173/", "")
    assert pick._hmr_socket("next", "ws://localhost:3000/_next/webpack-hmr?id=x", "")
    assert not pick._hmr_socket("next", "ws://localhost:3000/chat", "vite-hmr")
    assert not pick._hmr_socket("astro", "ws://localhost:4321/", "vite-hmr")


async def test_library_fiber_climbs_to_project_jsx_and_reconnect_keeps_number(page, session):
    page.chrome.loaded = SOURCE.replace("<a ", "<Link ")
    page.path.write_bytes(page.chrome.loaded.encode())
    page.chrome.owners = [{"tag": "a", "stack": LIB}, {"tag": "Link", "stack": STACK}]
    result = await session.pick(20, 15)
    assert (_content(result)["file"], result["line"], result["line_status"]) == ("src/App.jsx", 3, "exact")
    again = await pick.Picker(session.cdp, page.manager).pick(20, 15)
    assert (result["number"], again["number"]) == (1, 2)


async def test_pick_numbering_keeps_preview_lock_off_event_loop(page, session, monkeypatch):
    loop_thread = threading.get_ident()
    number_pick = page.manager.number_pick

    def checked_number_pick(server, *args):
        # Stopping the dev server can hold the same lock for several seconds.
        assert threading.get_ident() != loop_thread
        return number_pick(server, *args)

    monkeypatch.setattr(page.manager, "number_pick", checked_number_pick)
    result = await session.pick(20, 15)
    assert result["number"] == 1


@pytest.mark.platform_sensitive
async def test_hover_counts_direct_text_runs_including_spacers(session, monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    # Run the actual CDP function and its arguments against a scrolled, mixed heading.
    script = """
    const innerWidth = 200, innerHeight = 100, window = {scrollX: 21, scrollY: 490};
    const getComputedStyle = () => ({getPropertyValue: () => ''});
    const heading = {nodeType: 1, localName: 'h1', getAttribute: () => null,
      getBoundingClientRect: () => ({top: 10, left: 5, bottom: 40, right: 180})};
    const code = {nodeType: 1, localName: 'code', parentElement: heading};
    const text = (data, parentElement = heading) => ({nodeType: 3, data, parentElement});
    const first = text('To get started, edit the'), space = text(' '), last = text(' file.');
    heading.childNodes = [first, {nodeType: 8}, space, code, last];
    const at = x => x < 60 ? first : x < 70 ? space : x < 110 ? text('page.tsx', code) : last;
    const document = {
      caretPositionFromPoint: x => ({offsetNode: at(x)}),
      caretRangeFromPoint: x => ({startContainer: at(x)}),
      createRange: () => ({selectNodeContents() {},
        getClientRects: () => [{left: 5, top: 10, right: 150, bottom: 25}]})
    };
    """
    call = session.cdp.call

    async def evaluate(method, **params):
        if method != "Runtime.callFunctionOn":
            return await call(method, **params)
        args = json.dumps([arg["value"] for arg in params["arguments"]])
        js = script + ("delete document.caretPositionFromPoint;" if fallback else "")
        js += f"console.log(JSON.stringify(({params['functionDeclaration']}).call(heading, ...{args})))"
        return {"result": {"value": json.loads(subprocess.check_output([node, "-e", js], timeout=10))}}

    monkeypatch.setattr(session.cdp, "call", evaluate)
    for x, fallback, expected in [(20, False, 0), (65, False, 1), (90, False, None),
                                  (125, True, 2), (170, False, None)]:
        reply = await session.inspect(x, 15)
        assert reply["t"] == "pick-hover"
        assert reply["cursor"].get("run_index") == expected


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("case", ["insert", "shadow"])
def test_keyboard_pick_keeps_outlined_element(case):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    script = """
    const innerWidth = 300, innerHeight = 200, window = {}, location = {origin: 'http://localhost'};
    const getComputedStyle = () => ({});
    const make = name => ({name, nodeType: 1, localName: 'button', children: [], isConnected: true,
      getAttribute: () => null, getClientRects: () => [{}], scrollIntoView() {},
      getBoundingClientRect: () => ({top: 5, left: 5, bottom: 25, right: 45, width: 40, height: 20})});
    const host = make('host'), target = make('target'), sibling = make('inserted');
    const document = {documentElement: host};
    const shadow = """ + json.dumps(case == "shadow") + """;
    if (shadow) {
      host.shadowRoot = {host, children: [target], firstElementChild: target};
      target.parentNode = host.shadowRoot;
    } else {
      host.children = [target];
      target.parentElement = host;
    }
    const inspect = """ + pick._INSPECT + """;
    const navigate = """ + pick._NAVIGATE + """;
    const locate = """ + pick._LOCATE + """;
    const cursor = inspect.call(target, []);
    host.children.unshift(sibling);
    sibling.parentElement = host;
    target.previousElementSibling = shadow ? null : sibling;
    const confirm = move => navigate(cursor.path, move, cursor.handle)?.name ?? null;
    const result = [confirm(), confirm(shadow ? 'parent' : 'left')];
    result.push(inspect.call(target, []).handle === cursor.handle,
                inspect.call(sibling, []).handle !== cursor.handle);
    const boxes = () => locate([{...cursor, key: 'badge'}])[3].badge;
    result.push(boxes());
    target.isConnected = false;
    result.push(confirm(), boxes());
    console.log(JSON.stringify(result));
    """
    result = json.loads(subprocess.check_output([node, "-e", script], timeout=10))
    assert result == ["target", "host" if case == "shadow" else "inserted", True, True, [5, 5, 45, 25], None, None]


@pytest.mark.platform_sensitive
def test_react_19_inspection_reads_host_and_owner_debug_stacks():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    script = """
    const innerWidth = 300, innerHeight = 200, window = {scrollX: 0, scrollY: 0};
    const getComputedStyle = () => ({getPropertyValue: () => 'red'});
    const el = {nodeType: 1, localName: 'a', getAttribute: () => null,
      getBoundingClientRect: () => ({top: 10, left: 5, bottom: 30, right: 100}),
      __reactFiber$test: {_debugStack: {stack: 'library'},
        _debugOwner: {type: function Link(){}, _debugStack: {stack: 'project'}}}};
    const hidden = {getClientRects: () => []};
    const parent = {children: [hidden, el], firstElementChild: hidden, scrollIntoView() {}};
    const document = {documentElement: parent};
    Object.assign(el, {parentElement: parent, getClientRects: () => [{}], scrollIntoView() {}});
    hidden.nextElementSibling = el;
    """ + f"""
    const inspected = ({pick._INSPECT}).call(el, ['color']);
    const navigate = {pick._NAVIGATE};
    if (navigate([], 'child') !== el || navigate(inspected.path, 'parent') !== parent)
      throw Error('cursor did not round-trip');
    console.log(JSON.stringify(inspected));
    """
    data = json.loads(subprocess.check_output([node, "-e", script], timeout=10))
    assert data["owners"] == [{"tag": "a", "stack": "library"}, {"tag": "Link", "stack": "project"}]


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("source", [".env.local", ".git/App.jsx", "credentials.json", "../escape.jsx", "missing.jsx"])
async def test_refuses_hidden_traversal_and_missing_files(page, session, source):
    page.chrome.source = source
    if source != "missing.jsx":
        path = page.path.parent / source
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(SOURCE.encode())
    result = await session.pick(20, 15)
    assert _content(result)["file"] is None and result["line"] is None
    assert result["line_status"] == "approximate" and not result["reloaded"]


@pytest.fixture
def pick_socket(page, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    class Stream(bs.CDPStream):
        async def __aenter__(self):
            self._lock = asyncio.Lock()
            self._ws = page.chrome
            self._reader = asyncio.create_task(self._read_loop())
            return self

        async def __aexit__(self, *args):
            self._reader.cancel()

    monkeypatch.setattr(bs, "CDPStream", Stream)
    monkeypatch.setattr(bs, "resolve_page_target", lambda *a, **kw: ("ws://page", ""))
    monkeypatch.setattr(pv, "MANAGER", page.manager)
    app = FastAPI()
    app.include_router(bp.build_panel_data_router({}))
    client = TestClient(app)
    ticket = client.post("/stream-ticket").json()["ticket"]
    return client.websocket_connect(f"/stream?ticket={ticket}")


def test_pick_mode_intercepts_click_only_while_enabled(page, pick_socket):
    with pick_socket as ws:
        ws.send_json({"t": "pick-hover", "x": 20, "y": 15, "request": 7})
        hover = ws.receive_json()
        assert hover["request"] == 7 and hover["cursor"]["rect"] == [10, 10, 50, 30]
        assert hover["cursor"]["tag"] == "a"
        for enabled in (True, False):
            ws.send_json({"t": "pick-mode", "enabled": enabled})
            for action in ("down", "up"):
                ws.send_json({"t": "mouse", "action": action, "x": 20, "y": 15})
        ws.send_json({"t": "pick", "x": 20, "y": 15})
        assert [ws.receive_json()["number"] for _ in range(2)] == [1, 2]
        assert page.chrome.clicks == ["mousePressed", "mouseReleased"]
        # While picking, the overlay's wheel still reaches the page: it scrolls, never picks.
        ws.send_json({"t": "pick-mode", "enabled": True})
        ws.send_json({"t": "wheel", "x": 20, "y": 15, "dx": 0, "dy": 120})
        # Badges re-measure their elements; a bad request reads as nothing to show.
        ws.send_json({"t": "pick-locate", "request": 9, "picks": [{"key": "a1", "path": [1, 0], "tag": "a"}]})
        located = ws.receive_json()
        assert located == {"t": "pick-locate", "request": 9, "viewport": [200, 100],
                           "rects": {"a1": [5, 6, 50, 30], "gone": None}}
        ws.send_json({"t": "pick-locate", "request": 10, "picks": [{"key": "a1", "path": ["x"], "tag": "a"}]})
        assert ws.receive_json() == {"t": "pick-locate", "request": 10, "rects": {}, "viewport": [1, 1]}
        assert page.chrome.clicks[-1] == "mouseWheel"


async def test_locate_reads_only_the_preview_origin(page, session):
    items = [{"key": "a1", "path": [0, 2], "tag": "button"}]
    assert (await session.locate(items))["rects"]["a1"] == [5, 6, 50, 30]
    assert '"path": [0, 2]' in page.chrome.located[-1]
    assert '"reveal": false' in page.chrome.located[-1]
    # A variation flip asks for its element in view; only a literal true counts.
    await session.locate([{**items[0], "reveal": True}])
    assert '"reveal": true' in page.chrome.located[-1]
    await session.locate([{**items[0], "reveal": "yes"}])
    assert '"reveal": false' in page.chrome.located[-1]
    await session.locate([{**items[0], "reveal": True, "page": "/settings?tab=2"}])
    assert '"page": "/settings?tab=2"' in page.chrome.located[-1]
    with pytest.raises(ValueError):
        await session.locate([{**items[0], "page": 7}])
    page.chrome.origin = "https://elsewhere.test"
    assert (await session.locate(items))["rects"] == {}
    for bad in (None, [{"key": "", "path": [], "tag": "a"}], [{"key": "k", "path": [-1], "tag": "a"}]):
        with pytest.raises(ValueError):
            await session.locate(bad)


@pytest.mark.platform_sensitive
def test_locate_follows_the_picked_element_and_hides_it_off_screen_or_gone():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    script = """
    const innerWidth = 300, innerHeight = 200, location = {origin: 'http://localhost:5173', pathname: '/', search: ''};
    globalThis.window = globalThis;
    const box = (left, top) => ({left, top, right: left + 40, bottom: top + 20, width: 40, height: 20});
    const make = (localName) => ({localName, isConnected: true, children: [], at: box(10, 10),
      getBoundingClientRect() { return this.at; }});
    const count = make('button'), explore = make('a'), main = make('main');
    main.children = [count, explore];
    const document = {documentElement: {children: [main]}};
    const locate = """ + pick._LOCATE + """;
    const run = () => locate([{key: 'p3', path: [0, 0], tag: 'button'}, {key: 'bad', path: [0, 1], tag: 'div'}])[3];
    const out = [];
    out.push(run());
    // an edit inserts a sibling above: the path now names a different element,
    // the badge still follows the one picked
    main.children = [explore, count];
    count.at = box(10, 60);
    out.push(run());
    count.at = box(10, -50);          // scrolled off the top
    out.push(run());
    // a variation flip reveals it: an element already in view never moves; one out of view
    // never on another page (or with no page), then scrolled into view on its own page
    count.scrollIntoView = function (opts) { this.opts = opts; this.at = box(10, 0); };
    const offTop = count.at;
    count.at = box(10, 60);
    out.push(locate([{key: 'p3', path: [0, 0], tag: 'button', reveal: true, page: '/'}])[3]);
    out.push(count.opts ?? 'not scrolled');
    count.at = offTop;
    out.push(locate([{key: 'p3', path: [0, 0], tag: 'button', reveal: true, page: '/other'}])[3]);
    out.push(locate([{key: 'p3', path: [0, 0], tag: 'button', reveal: true}])[3]);
    out.push(locate([{key: 'p3', path: [0, 0], tag: 'button', reveal: true, page: '/'}])[3]);
    out.push(count.opts.block);
    count.isConnected = false;        // React replaced it
    out.push(run());
    console.log(JSON.stringify(out));
    """
    data = json.loads(subprocess.check_output([node, "-e", script], timeout=10))
    assert data == [{"p3": [10, 10, 50, 30], "bad": None}, {"p3": [10, 60, 50, 80], "bad": None},
                    {"p3": None, "bad": None}, {"p3": [10, 60, 50, 80]}, "not scrolled",
                    {"p3": None}, {"p3": None}, {"p3": [10, 0, 50, 20]}, "nearest",
                    {"p3": None, "bad": None}]
