"""Next.js (Turbopack) Preview picks through a scripted Chrome page and dev server."""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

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
            if url == CHUNK + ".map":
                return json.dumps(self.card_map()).encode()
            if url == LIB + ".map":
                return json.dumps({"version": 3, "mappings": _identity(),
                                   "sources": ["turbopack:///[project]/node_modules/next/dist/client/image-component.js"],
                                   "sourcesContent": ["x"]}).encode()
            raise OSError(url)
        assert url == ORIGIN + "/__nextjs_original-stack-frames" and body["isServer"]
        self.posts.append(body)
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
        self.on_reload = lambda: None
        self.load()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.messages.get()

    def emit(self, method, **params):
        self.messages.put_nowait(json.dumps({"method": method, "params": params}))

    def load(self):
        """A page load renders from the files as they are now."""
        card = (self.root / "app" / "card.tsx").read_bytes().decode()
        page = (self.root / "app" / "page.tsx").read_bytes().decode()
        newest = max(os.stat(p).st_mtime_ns for p in (self.root / "app").iterdir())
        self.time_origin = newest / 1e6 + 1000
        if self.target == "p":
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
            value = {"identity": [None], "tag": self.owners[0]["tag"], "text": self.text,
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
        self.messages.put_nowait(json.dumps({"id": message["id"], "result": result}))


async def _nothing(cdp, element):
    return None


def _edit(path: Path, text: str, chrome: Chrome):
    """Save after the page loaded (mtime strictly after performance.timeOrigin)."""
    path.write_bytes(text.encode())
    later = int((chrome.time_origin + 5000) * 1e6)
    os.utime(path, ns=(later, later))


@pytest.fixture
def page(tmp_path, monkeypatch):
    (tmp_path / "app").mkdir()
    old = 1_700_000_000_000_000_000
    for name, text in (("card.tsx", CLIENT), ("page.tsx", SERVER)):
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


@pytest.mark.parametrize(("target", "line"), [("h2", 5), ("p", 5), ("img", 6)])
async def test_fresh_load_resolves_client_server_and_next_image_lines_exactly(page, session, target, line):
    result = await session.pick(20, 15)
    data = _content(result)
    file = "app/page.tsx" if target == "p" else "app/card.tsx"
    assert (data["file"], result["line"], result["line_status"]) == (file, line, "exact")
    assert not result["reloaded"] and page.chrome.reloads == 0
    # Only server-component frames reach the dev server's original-stack-frames endpoint.
    assert bool(page.dev.posts) == (target == "p")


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
