"""Next.js (Turbopack) Preview picks through a scripted Chrome page and dev server."""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from graph.plugins.testkit import load_plugin

pkg = load_plugin(Path(__file__).resolve().parents[1] / "plugins" / "agent_browser", "agent_browser")
bp = importlib.import_module(f"{pkg.__name__}.browser_panel")
pick, pv, bs = bp.pick, bp.preview, bp.browser_stream
pick_next = importlib.import_module(f"{pkg.__name__}.pick_next")

ORIGIN = "http://localhost:3000"
CHUNK = ORIGIN + "/_next/static/chunks/app_card_tsx._.js"
LIB = ORIGIN + "/_next/static/chunks/node_modules_next_dist_client_image-component_js._.js"
SERVER_CHUNK = "rsc://React/Server/file:///proj/.next/server/chunks/ssr/%5Broot-of-the-server%5D__abc._.js?3"
JSX = f"Error: react-stack-top-frame\n    at exports.jsxDEV ({LIB}:5:9)"
CLIENT = """'use client'
import Image from 'next/image'
export default function Card() {
  return <section>
    <h2>Card</h2>
    <Image src="/a.png" alt="a" />
  </section>
}
"""
SERVER = """import Card from './card'
export default function Page() {
  return <main>
    {/* intro */}
    <p>First</p>
    <p>Second</p>
    <Card />
  </main>
}
"""
SECTION = 10  # the card module starts at chunk line 11; generated line = original + 10
SERVER_BASE = 20  # server chunk line = original + 20

# Chrome + create-next-app 16.5.3 (Turbopack, cacheComponents), before and
# after adding three comments above Home and editing Counter three times.
# Only the project frame of each stack is retained. Paths and port normalized.
FIXTURES = Path(__file__).parent / "fixtures" / "next-16.5.3"
FRAMES = json.loads((FIXTURES / "frames.json").read_bytes())
COUNTER = ORIGIN + "/_next/static/chunks/app_cc_tsx_1lonlx5b9590k._.js"


def _recording(name):
    return (FIXTURES / f"{name}.json").read_bytes()


def _source(name, section=0):
    return json.loads(_recording(name))["sections"][section]["map"]["sourcesContent"][0]


def _identity(lines=80):
    """VLQ mappings: generated line n -> original line n, column 0."""
    return "AAAA" + ";AACA" * lines


def _line(text, needle):
    return next(i for i, row in enumerate(text.split("\n"), 1) if needle in row)


def _content(result):
    inner, marker = pick.boundaries.unwrap(result["untrusted"])
    assert marker
    return json.loads(inner)


class DevServer:
    """Turbopack dev server: maps follow the CURRENT compile (the disk), and the
    original-stack-frames endpoint maps a server frame through it too."""

    def __init__(self, root):
        self.root = root
        self.posts = []
        self.filenames = []
        self.client_map = "client"

    def recorded_map(self, name):
        root = self.root.as_uri() if os.name != "nt" else "turbopack:///[project]"
        return _recording(name).replace(b"file:///project/", root.encode() + b"/")

    def card_map(self):
        text = (self.root / "app" / "card.tsx").read_bytes().decode()
        return {"version": 3, "sources": [], "sections": [
            {"offset": {"line": 0, "column": 0},
             "map": {"version": 3, "sources": ["turbopack:///[turbopack]/runtime.ts"], "mappings": "AAAA"}},
            {"offset": {"line": SECTION, "column": 0},
             "map": {"version": 3, "sources": ["turbopack:///[project]/app/card.tsx"],
                     "sourcesContent": [text], "mappings": _identity()}}]}

    def fetch(self, url, body=None):
        if body is None:
            if url == COUNTER + ".map":
                return self.recorded_map(self.client_map)
            if url.startswith(ORIGIN + "/__nextjs_source-map?"):
                filename, = parse_qs(urlsplit(url).query)["filename"]
                self.filenames.append(filename)
                # Both zero and double decoding returned HTTP 200 with this
                # other, chunk-wide map instead of the virtual module's map.
                return self.recorded_map("hot-module" if filename == FRAMES["hot-filename"] else "hot-chunk")
            if url == CHUNK + ".map":
                return json.dumps(self.card_map()).encode()
            if url == LIB + ".map":
                return json.dumps({"version": 3, "mappings": _identity(),
                                   "sources": ["turbopack:///[project]/node_modules/next/dist/client/image-component.js"],
                                   "sourcesContent": ["x"]}).encode()
            raise OSError(url)
        assert url == ORIGIN + "/__nextjs_original-stack-frames" and body["isServer"]
        self.posts.append(body)
        frame = body["frames"][0]
        if frame["file"].startswith("file:///project/"):
            position = frame["line1"], frame["column1"]
            assert position == (frame["lineNumber"], frame["column"])
            reply = {(81, 284): "code", (62, 268): "image", (48, 284): "rejected", (29, 268): "rejected"}
            return json.dumps(FRAMES[reply[position] + "-response"]).encode()
        # Older Next versions use lineNumber/column.
        out = []
        for frame in body["frames"]:
            assert frame["file"].startswith("file:///proj/.next/")
            out.append({"status": "fulfilled", "value": {"originalCodeFrame": "...", "originalStackFrame": {
                "file": "app/page.tsx", "lineNumber": frame["lineNumber"] - SERVER_BASE,
                "column": 5, "methodName": "Page"}}})
        return json.dumps(out).encode()


class Chrome:
    def __init__(self, root, target):
        self.root = root
        self.target = target
        self.messages = asyncio.Queue()
        self.text = "First" if target == "p" else "Card"
        self.reloads = 0
        self.unique_id = False
        self.cached_card = None
        self.on_reload = lambda: None
        self.in_gap = lambda: None   # after the load event, before the HMR socket opens
        self.load()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.messages.get()

    def emit(self, method, **params):
        self.messages.put_nowait(json.dumps({"method": method, "params": params}))

    def load(self):
        """Render the served card, which can lag the file while the watcher catches up."""
        card = self.cached_card or (self.root / "app" / "card.tsx").read_bytes().decode()
        self.loaded_card = card
        page = (self.root / "app" / "page.tsx").read_bytes().decode()
        newest = max(os.stat(p).st_mtime_ns for p in (self.root / "app").iterdir())
        self.time_origin = newest / 1e6 + 1000
        if self.target in ("code", "image", "button"):
            owner = FRAMES[("hot-" if self.reloads else "") + self.target]
            self.owners = [owner]
            if self.target == "image":
                self.owners.insert(0, {"tag": "img", "stack": f"{JSX}\n    at ImageElement ({LIB}:40:3)"})
        elif self.target == "p":
            line = _line(page, "<p>First") + SERVER_BASE
            self.owners = [{"tag": "p", "stack": f"Error: react-stack-top-frame\n    at Page ({SERVER_CHUNK}:{line}:7)"}]
        elif self.target == "h2":
            line = _line(card, "<h2>Card") + SECTION
            self.owners = [{"tag": "h2", "stack": f"{JSX}\n    at Card ({CHUNK}:{line}:5)"}]
        else:  # next/image: the host <img> and ImageElement live in node_modules
            line = _line(card, "<Image") + SECTION
            self.owners = [{"tag": "img", "stack": f"{JSX}\n    at ImageElement ({LIB}:40:3)"},
                           {"tag": "ImageElement", "stack": f"{JSX}\n    at Image ({LIB}:41:3)"},
                           {"tag": "Image", "stack": f"{JSX}\n    at Card ({CHUNK}:{line}:5)"}]

    def scripts(self):
        if self.target == "button":
            self.emit("Debugger.scriptParsed", url=COUNTER, sourceMapURL=COUNTER + ".map")
            return
        self.emit("Debugger.scriptParsed", url=LIB, sourceMapURL="node_modules_next_dist_client_image-component_js._.js.map")
        self.emit("Debugger.scriptParsed", url=CHUNK, sourceMapURL="app_card_tsx._.js.map")

    def hot_update(self, text):
        """Fast Refresh evaluates the update for the same chunk with an inline map."""
        data = json.dumps({"version": 3, "sources": ["turbopack:///[project]/app/card.tsx"],
                           "sourcesContent": [text], "mappings": _identity()}).encode()
        self.emit("Debugger.scriptParsed", url=CHUNK,
                  sourceMapURL="data:application/json;charset=utf-8;base64," + base64.b64encode(data).decode())

    async def send(self, raw):
        message = json.loads(raw)
        cmd, params = message["method"], message["params"]
        result = {}
        if cmd == "Debugger.enable":
            self.scripts()
        elif cmd == "Runtime.evaluate" and params["expression"] == "performance.timeOrigin":
            result = {"result": {"value": self.time_origin}}
        elif cmd == "Runtime.evaluate" and not params.get("awaitPromise"):
            result = {"result": {"value": [ORIGIN, 0, 0, 200, 100]}}
        elif cmd == "DOM.getNodeForLocation":
            result = {"backendNodeId": 1}
        elif cmd == "DOM.resolveNode":
            result = {"object": {"objectId": "1"}}
        elif cmd == "Runtime.callFunctionOn":
            value = {"identity": ["cc" if self.target == "button" else None], "uniqueId": self.unique_id,
                     "tag": self.owners[0]["tag"], "text": self.text,
                     "styles": {"color": "red"}, "rect": [10, 10, 50, 30], "owners": self.owners}
            result = {"result": {"value": value}}
        elif cmd == "Page.captureScreenshot":
            result = {"data": "anBlZw=="}
        elif cmd == "Page.reload":
            self.reloads += 1
            self.on_reload()
            self.load()
            self.emit("Page.frameNavigated", frame={"id": "main"})
            self.scripts()
            self.emit("Page.loadEventFired")
            self.in_gap()
            # Next's HMR client (webpack and Turbopack) connects to /_next/webpack-hmr.
            self.emit("Network.webSocketCreated", requestId=f"hmr{self.reloads}",
                      url="ws://localhost:3000/_next/webpack-hmr?id=abc")
            self.emit("Network.webSocketHandshakeResponseReceived", requestId=f"hmr{self.reloads}",
                      response={"status": 101, "headers": {}})
        self.messages.put_nowait(json.dumps({"id": message["id"], "result": result}))


async def _nothing(cdp, element):
    return None


def _edit(path: Path, text: str, chrome: Chrome):
    """Save after the page loaded (mtime strictly after performance.timeOrigin)."""
    path.write_bytes(text.encode())
    later = int((chrome.time_origin + 5000) * 1e6)
    os.utime(path, ns=(later, later))


@pytest.fixture
def page(tmp_path, monkeypatch, target):
    (tmp_path / "app").mkdir()
    old = 1_700_000_000_000_000_000
    server_text = _source("server", 3) if target in ("code", "image") else SERVER
    for name, text in (("card.tsx", CLIENT), ("page.tsx", server_text), ("cc.tsx", _source("client"))):
        (tmp_path / "app" / name).write_bytes(text.encode())
        os.utime(tmp_path / "app" / name, ns=(old, old))
    server = DevServer(tmp_path)
    monkeypatch.setattr(pick, "_fetch", server.fetch)
    monkeypatch.setattr(pick, "_ds_check", None)
    manager = pv.PreviewManager()
    manager._server = pv.DevServer("app", str(tmp_path), SimpleNamespace(framework="next"),
                                   SimpleNamespace(poll=lambda: None), ORIGIN + "/")
    manager.server.url_seen.set()
    return SimpleNamespace(manager=manager, root=tmp_path, dev=server)


@pytest.fixture
def target():
    return "h2"


@pytest.fixture
async def session(page, target):
    chrome = Chrome(page.root, target)
    page.chrome = chrome
    cdp = bs.CDPStream("unused", None)
    cdp._ws = chrome
    cdp._lock = asyncio.Lock()
    cdp._reader = asyncio.create_task(cdp._read_loop())
    try:
        yield pick.Picker(cdp, page.manager)
    finally:
        cdp.reader_task.cancel()
        await asyncio.gather(cdp.reader_task, return_exceptions=True)


@pytest.mark.parametrize(("target", "file", "line"), [
    ("h2", "app/card.tsx", 5), ("p", "app/page.tsx", 5), ("img", "app/card.tsx", 6),
    ("code", "app/page.tsx", 23), ("image", "app/page.tsx", 12), ("button", "app/cc.tsx", 8),
])
async def test_fresh_load_resolves_client_server_and_next_image_lines_exactly(page, session, target, file, line):
    result = await session.pick(20, 15)
    data = _content(result)
    assert (data["file"], result["line"], result["line_status"]) == (file, line, "exact")
    assert not result["reloaded"] and page.chrome.reloads == 0
    # Only server-component frames reach the dev server's original-stack-frames endpoint.
    assert bool(page.dev.posts) == (file == "app/page.tsx")


async def test_unreadable_screencast_frame_keeps_next_source_line(session):
    session.cdp.last_frame = b"bad jpeg", {"deviceWidth": 200, "deviceHeight": 100}
    result = await session.pick(20, 15)
    data = _content(result)
    assert (data["file"], result["line"], result["line_status"]) == ("app/card.tsx", 5, "exact")
    assert data["styles"] == {"color": "red"}
    assert result["screenshot"] is None and "Picture missing" in result["screenshot_error"]


@pytest.mark.parametrize(("target", "line"), [("code", 26), ("image", 15)])
async def test_prerender_after_edit_uses_only_once_decoded_module_map(page, session, target, line):
    _edit(page.root / "app/page.tsx", _source("hot-module"), page.chrome)
    result = await session.pick(20, 15)
    assert result["reloaded"]
    assert (_content(result)["file"], result["line"], result["line_status"]) == ("app/page.tsx", line, "exact")
    assert page.dev.filenames == [FRAMES["hot-filename"]]
    # Even matching sourcesContent and JSX cannot authenticate a *current*
    # compile's map if the source was saved again since this page loaded.
    _edit(page.root / "app/page.tsx", _source("hot-module"), page.chrome)
    page.chrome.on_reload = lambda: setattr(page.chrome, "text", "different")
    assert (await session.pick(20, 15))["line_status"] == "approximate"


@pytest.mark.parametrize("target", ["code"])
async def test_write_before_next_hmr_socket_connects_reloads_once_more(page, session):
    _edit(page.root / "app/page.tsx", _source("hot-module"), page.chrome)
    saved = page.root / "app/page.tsx"

    def gap():
        if page.chrome.reloads == 1:   # a save the first reload's page never saw
            _edit(saved, _source("hot-module"), page.chrome)
            page.manager.on_fs_changed({"data": {"project": "app", "paths": ["app/page.tsx"], "source": "agent"}})

    page.chrome.in_gap = gap
    result = await session.pick(20, 15)
    assert result["reloaded"] and page.chrome.reloads == 2
    assert page.chrome.time_origin * 1e6 > os.stat(saved).st_mtime_ns   # the shown page postdates the save
    assert (result["line"], result["line_status"]) == (26, "exact")


@pytest.mark.platform_sensitive
@pytest.mark.parametrize("target", ["p"])
@pytest.mark.parametrize("when", ["in_gap", "100ms_before"])
async def test_editor_save_reaches_next_page_without_fs_changed(page, session, when, monkeypatch):
    # Pick the server paragraph, but save a client component in a sectioned chunk map.
    _edit(page.root / "app/page.tsx", SERVER, page.chrome)
    card = page.root / "app/card.tsx"
    newest = CLIENT.replace(">Card<", ">Updated<")

    def save():
        temp = card.with_suffix(".tmp")
        temp.write_bytes(newest.encode())
        temp.replace(card)

    def reload():
        # The first response still contains the previously compiled card.
        page.chrome.cached_card = CLIENT if page.chrome.reloads == 1 else None

    page.chrome.on_reload = reload
    if when == "100ms_before":
        save()
        stamp = card.stat().st_mtime_ns
        monkeypatch.setattr(time, "time_ns", lambda: stamp + 100_000_000)
    else:
        page.chrome.in_gap = lambda: page.chrome.reloads == 1 and save()
    await session.pick(20, 15)
    assert (page.chrome.reloads, page.chrome.loaded_card) == (2, newest)


@pytest.mark.parametrize("target", ["code"])
async def test_missing_virtual_map_cannot_reuse_previous_pick(page, session, monkeypatch):
    _edit(page.root / "app/page.tsx", _source("hot-module"), page.chrome)
    assert (await session.pick(20, 15))["line"] == 26
    fetch = page.dev.fetch

    def unavailable(url, body=None):
        if body is None:
            raise OSError("map unavailable")
        return fetch(url, body)

    monkeypatch.setattr(pick, "_fetch", unavailable)
    result = await session.pick(20, 15)
    assert (_content(result)["file"], result["line"], result["line_status"]) == (None, None, "approximate")


@pytest.mark.parametrize("target", ["button"])
@pytest.mark.parametrize("unique_id", [True, False])
async def test_counter_after_three_edits_reloads_fresh_map_and_checks_identity(page, session, unique_id):
    chrome = page.chrome
    chrome.unique_id = unique_id
    assert (await session.pick(20, 15))["line"] == 8
    for i in range(3):
        text = _source("client").replace("Client {n}", f"Clicks{i} {{n}}")
        text = text.replace("  return (", "  // one\n" * i + "  return (")
        _edit(page.root / "app/cc.tsx", text, chrome)
    page.dev.client_map = "edited-client"
    chrome.text = "Clicks2 1"
    chrome.on_reload = lambda: setattr(chrome, "text", "Clicks2 0")
    result = await session.pick(20, 15)
    assert result["reloaded"] and _content(result)["text"] == "Clicks2 1"
    if unique_id:
        assert (_content(result)["file"], result["line"], result["line_status"]) == ("app/cc.tsx", 10, "exact")
    else:
        assert result["line_status"] == "approximate"
    again = await session.pick(20, 15)
    assert (again["line"], again["line_status"], again["reloaded"]) == (10, "exact", False)


@pytest.mark.parametrize("target", ["p"])
@pytest.mark.parametrize("reload_ok", [True, False])
async def test_server_edit_shifting_second_same_tag_onto_old_line_is_never_exact(page, session, reload_ok):
    # Dropping the comment moves <p>Second onto <p>First's old line 5; the dev server
    # maps the page's old frame through its new compile and still answers line 5.
    _edit(page.root / "app" / "page.tsx", SERVER.replace("    {/* intro */}\n", ""), page.chrome)
    if not reload_ok:
        page.chrome.on_reload = lambda: setattr(page.chrome, "text", "other")
    result = await session.pick(20, 15)
    assert result["reloaded"] and page.chrome.reloads == 1
    assert (result["line"], result["line_status"]) != (5, "exact")
    if reload_ok:
        assert (_content(result)["file"], result["line"], result["line_status"]) == ("app/page.tsx", 4, "exact")
    else:
        assert result["line_status"] == "approximate"


@pytest.mark.parametrize("hot_update", [True, False])
@pytest.mark.parametrize("reload_ok", [True, False])
async def test_client_edit_after_load_is_verified_or_labelled_approximate(page, session, hot_update, reload_ok):
    edited = CLIENT.replace("  return <section>\n", "  return <section>\n    <h2>New</h2>\n")
    if hot_update:
        await session.prepare()  # maps of the loaded chunk are fetched before the edit
        await session._resolve(SimpleNamespace(resolve=_nothing), {})  # drains map fetches
        assert session.maps[CHUNK].startswith(pick.FETCHED_MAP)
        _edit(page.root / "app" / "card.tsx", edited, page.chrome)
        page.chrome.hot_update(edited)
    else:
        # Attaching only after the edit: the fetched map is newer than the running
        # chunk, and its line 5 now holds a different <h2>.
        _edit(page.root / "app" / "card.tsx", edited, page.chrome)
    if not reload_ok:
        page.chrome.on_reload = lambda: setattr(page.chrome, "text", "other")
    result = await session.pick(20, 15)
    assert result["reloaded"] and page.chrome.reloads == 1
    assert (result["line"], result["line_status"]) != (5, "exact")
    if reload_ok:
        assert (_content(result)["file"], result["line"], result["line_status"]) == ("app/card.tsx", 6, "exact")
    else:
        assert result["line_status"] == "approximate"


@pytest.mark.parametrize("target", ["p"])
async def test_server_frames_outside_project_or_hidden_are_refused(page, session, monkeypatch):
    real = page.dev.fetch

    def hidden(url, body=None):
        if body is None:
            return real(url)
        frame = body["frames"][0]
        return json.dumps([{"status": "fulfilled", "value": {"originalStackFrame": {
            "file": ".env.local", "lineNumber": frame["lineNumber"], "column": 1}}}]).encode()

    (page.root / ".env.local").write_bytes(b"SECRET=1\n" * 40)
    monkeypatch.setattr(pick, "_fetch", hidden)
    result = await session.pick(20, 15)
    assert _content(result)["file"] is None and result["line"] is None
    assert result["line_status"] == "approximate"


@pytest.mark.parametrize(("raw", "expected"), [
    ("turbopack:///[project]/app/page.tsx", "app/page.tsx"),
    ("turbopack://[project]/src/app/page.tsx", "src/app/page.tsx"),
    ("[project]/app/page.tsx", "app/page.tsx"),
    ("./app/page.tsx", "app/page.tsx"),
    ("turbopack:///[turbopack]/browser/runtime.ts", None),
    ("file:///elsewhere/app/page.tsx", None),
])
def test_project_paths_are_project_relative(tmp_path, raw, expected):
    assert pick_next.project_path(raw, tmp_path) == expected


def test_server_frame_file_strips_react_prefix_and_counter():
    assert pick_next._server_file(SERVER_CHUNK) == SERVER_CHUNK[len("rsc://React/Server/"):-2]


def test_next_resolver_is_registered_and_fetches_maps():
    assert pick._RESOLVERS["next"] is pick_next.NextResolver and pick_next.NextResolver.fetch_maps
    assert not getattr(pick._RESOLVERS["vite"], "fetch_maps", False)
