"""Preview area picks through the panel socket and the turn's preview journal."""

import asyncio
import base64
import importlib
import json
import shutil
import subprocess
from io import BytesIO

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage
from PIL import Image

from tests.test_agent_browser_preview_check import URL, _jpeg, _pair, app as app, pkg

pytestmark = pytest.mark.platform_sensitive
AREA = {"t": "pick-area", "x": 40, "y": 35, "w": 120, "h": 80, "request": 7}


@pytest.fixture
def socket(app, monkeypatch):
    async def start():
        app.page.reader_task = asyncio.get_running_loop().create_future()

    app.page.start_screencast = start
    monkeypatch.setattr(pkg.browser_stream, "CDPStream", lambda *a, **kw: app.page)
    api = FastAPI()
    api.include_router(pkg.browser_panel.build_panel_data_router({}))
    client = TestClient(api)
    ticket = client.post("/stream-ticket").json()["ticket"]
    with client.websocket_connect(f"/stream?ticket={ticket}") as ws:
        yield ws


def test_small_area_is_one_normal_click(socket):
    for w, h in [(4, 30), (30, 4), (0, 0)]:
        socket.send_json({**AREA, "w": w, "h": h})
    socket.send_json({"t": "pick", "x": 40, "y": 35})
    for number in range(1, 5):
        reply = socket.receive_json()
        assert reply.get("request") == (7 if number < 4 else None)
        assert reply["t"] == "pick" and reply["number"] == number
        assert "kind" not in reply and reply["cursor"]["tag"] == "button"


# Run the actual CDP page expressions against nested boxes. Each evaluation
# starts a fresh document, like the reload performed by browser_preview_check.
_DOM = """
const innerWidth = 400, innerHeight = 300;
const window = {scrollX, scrollY};
const crypto = {getRandomValues: a => a};  // stable page handle across CDP reads
const location = {origin: 'http://localhost:5173', pathname: '/'};
const getComputedStyle = () => ({getPropertyValue: () => 'untrusted style'});
function add(parent, tag, text, left, top, width, height, line, visible=true) {
  const el = {nodeType: 1, localName: tag, textContent: text, children: [], isConnected: true,
    parentElement: parent, getAttribute: () => 'untrusted attribute',
    checkVisibility: () => visible, getClientRects: () => [{}],
    getBoundingClientRect: () => ({left, top, width, height, right:left+width, bottom:top+height}),
    __reactFiber$test: {_debugStack: {stack: 'at App (http://localhost:5173/src/Hero.tsx:'+line+':1)'}}};
  if (parent) parent.children.push(el);
  return el;
}
const root = add(null, 'html', '', 0, 0, 400, short ? 60 : 300, 1);
const document = {documentElement:root};
if (short) {
  // A plain HTML folder: html is only as tall as its content, and nothing has a fiber.
  const body = add(root, 'body', '', 0, 0, 400, 60, 1);
  for (const el of [root, body, add(body, 'h1', 'untrusted heading', 45, 38, 100, 8, 1),
                    add(body, 'p', 'untrusted paragraph', 45, 48, 100, 6, 1),
                    add(body, 'button', 'untrusted button', 45, 55, 30, 4, 1)])
    delete el.__reactFiber$test;
}
const main = short ? null : add(root, 'main', '', 0, 0, 300, 200, 1);
if (!gone && !short) {
  const hero = add(main, bare ? 'div' : 'section', 'untrusted hero', 20, 20, 200, 120, 1);
  if (bare) delete hero.__reactFiber$test;
  add(hero, 'aside', 'outside', 180, 35, 30, 80, 2);
  add(hero, 'span', 'hidden', 40, 35, 110, 70, 2, false);
  for (let i=count; i>=1; i--) {
    const link = i===1 || i===9;
    const child = add(hero, link ? 'a' : 'button', 'item '+i, 42, 35+i*5, i*6, 4, link ? 3 : 2);
    if (i > mapped) delete child.__reactFiber$test;
  }
}
"""


@pytest.fixture
def region(app, monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    source = "<section>\n<button/>\n<a/>\n</section>"
    path = app.root / "src" / "Hero.tsx"
    path.parent.mkdir()
    path.write_bytes(source.encode())
    mapping = json.dumps({"sources": ["Hero.tsx"], "sourcesContent": [source], "mappings": "AAAA;AACA;AACA"})
    page = app.page
    page.region = {"count": 11, "bare": False, "mapped": 11, "short": False}
    page.scroll = (10, 100)
    call = page.call

    async def evaluate(method, **params):
        if method == "Debugger.enable":
            page.pick_event("Debugger.scriptParsed", {
                "url": URL + "src/Hero.tsx",
                "sourceMapURL": "data:application/json;base64," + base64.b64encode(mapping.encode()).decode(),
            })
        expr = params.get("expression", "")
        if "protoagent.previewElements" in expr:
            script = (f"const [scrollX, scrollY] = {list(page.scroll)}, gone = {json.dumps(page.rect is None)};"
                      f"const {{count, bare, mapped, short}} = {json.dumps(page.region)};"
                      + _DOM + f"console.log(JSON.stringify({expr}));")
            value = subprocess.check_output([node, "-e", script], timeout=10)
            return {"result": {"value": json.loads(value)}}
        return await call(method, **params)

    monkeypatch.setattr(page, "call", evaluate)
    return path


@pytest.mark.parametrize("count, omitted, names", [
    (11, 3, "Button, Button, A +8"),
    (5, 0, "Button, Button, Button +2"),
    (2, 0, "Button, A"),
])
def test_area_pick_has_one_number_and_fences_all_details(app, region, socket, count, omitted, names):
    app.page.region["count"] = count
    socket.send_json(AREA)
    reply = socket.receive_json()
    assert (reply["t"], reply["request"], reply["number"], reply["kind"]) == ("pick", 7, 1, "area")
    assert reply["label"] == "Area · Hero.tsx:1"
    assert reply["detail"] == f"Inside Section: {names}"
    assert reply["omitted"] == omitted
    assert (reply["line"], reply["line_status"]) == (1, "exact")
    assert reply["cursor"]["path"] == [0, 0]
    with Image.open(BytesIO(base64.b64decode(reply["screenshot"]))) as image:
        assert image.format == "JPEG" and image.size == (120, 80)

    socket.send_json({"t": "pick", "x": 40, "y": 35})
    click = socket.receive_json()
    assert click["number"] == 2
    unwrap = pkg.pick.boundaries.unwrap
    inner, marker = unwrap(reply["untrusted"])
    _, other = unwrap(click["untrusted"])
    assert marker.origin == other.origin == "preview" and marker.nonce != other.nonce
    assert marker.nonce in app.manager.server.pick_targets
    data = json.loads(inner)
    assert (data["tag"], data["file"], data["text"]) == ("section", "src/Hero.tsx", "untrusted hero")
    assert data["styles"]["color"] == "untrusted style"
    assert data["omitted"] == omitted
    assert [e["text"] for e in data["elements"]] == [f"item {n}" for n in range(count, omitted, -1)]
    first = data["elements"][0]
    assert (first["tag"], first["file"], first["line"], first["line_status"]) == ("button", "src/Hero.tsx", 2, "exact")
    assert "untrusted" not in json.dumps({k: v for k, v in reply.items() if k != "untrusted"})


@pytest.mark.parametrize("mapped, stale, line, status, label", [
    (10, False, 2, "exact", "Hero.tsx:2"),
    (10, True, 2, "approximate", "Hero.tsx:~2"),
    (1, False, 3, "exact", "Hero.tsx:3"),  # Only an unlisted child has a source.
    (0, False, None, "approximate", "source unknown"),
])
def test_bare_container_uses_largest_resolvable_child(app, region, socket, mapped, stale, line, status, label):
    app.page.region.update(bare=True, mapped=mapped)
    if stale:
        region.write_bytes(b"<a/>")
    socket.send_json(AREA)
    reply = socket.receive_json()
    data = json.loads(pkg.pick.boundaries.strip(reply["untrusted"]))
    assert (reply["label"], reply["line"], reply["line_status"]) == (f"Area · {label}", line, status)
    assert data["file"] == ("src/Hero.tsx" if line else None)
    assert data["container_source"] == "source unknown"
    assert data["tag"] == reply["cursor"]["tag"] == "div"
    assert len(data["elements"]) == 8 and reply["omitted"] == 3


def test_missing_source_keeps_area_and_stream_recovers(region, socket):
    region.rename(region.with_suffix(".old"))
    for bad in ({"w": 500}, {"x": -1}, {"h": -1}, {"w": True}, {"y": None}):
        socket.send_json({**AREA, **bad})
        assert socket.receive_json()["t"] == "pick-error"
    socket.send_json(AREA)
    reply = socket.receive_json()
    assert reply["label"] == "Area · source unknown" and reply["line"] is None
    assert reply["number"] == 1


@pytest.mark.parametrize("gone", [False, True])
async def test_turn_keeps_area_across_scroll_or_uses_both_page_shots(app, region, gone):
    reply = await pkg.pick.Picker(app.page, app.manager).pick_area(AREA)
    app.state["messages"] = [HumanMessage(f"Pick 1\n```\n{reply['untrusted']}\n```\nchange color", id="one")]
    assert app.page.clips == [{"x": 50, "y": 135, "width": 120, "height": 80, "scale": 1}]
    app.page.clips.clear()
    await app.write()
    app.page.scroll = (0, 250)
    if gone:
        app.page.rect = None
    await app.check()
    pair = _pair()
    clip = {"x": 26, "y": 111, "width": 168, "height": 128, "scale": 1}
    assert app.page.clips == ([clip] if gone else [clip, clip])
    size = (8, 8) if gone else (168, 128)
    assert pair["mode"] == ("page" if gone else "crop")
    assert (pair["before"], pair["after"]) == (_jpeg("red", size), _jpeg("blue", size))


async def test_short_page_area_falls_back_to_the_page(app, region):
    # A drag past the end of a short plain page: nothing but the page contains it.
    app.page.region["short"] = True
    picker = pkg.pick.Picker(app.page, app.manager)
    reply = await picker.pick_area(AREA)
    assert (reply["kind"], reply["number"], reply["label"]) == ("area", 1, "Area · source unknown")
    assert reply["detail"] == "Inside Html: H1, P, Button"
    assert (reply["cursor"]["tag"], reply["cursor"]["path"]) == ("html", [])
    inner, marker = pkg.pick.boundaries.unwrap(reply["untrusted"])
    data = json.loads(inner)
    assert (data["tag"], data["container_source"], data["omitted"]) == ("html", "source unknown", 0)
    assert [e["text"] for e in data["elements"]] == ["untrusted heading", "untrusted paragraph", "untrusted button"]
    # The badge locator anchors on the page element (empty path) and keeps the drag in page px.
    target = app.manager.server.pick_targets[marker.nonce]
    assert (target["path"], target["tag"], target["rect"]) == ([], "html", [50, 135, 170, 215])
    located = await picker.locate([target], include_offscreen=True)
    assert located["rects"][target["key"]] == [0, 0, 400, 60]
    # Both crop pictures use the drawn area, not the short page element.
    app.state["messages"] = [HumanMessage(f"Pick 1\n```\n{reply['untrusted']}\n```\nchange color", id="one")]
    app.page.clips.clear()
    await app.write()
    await app.check()
    clip = {"x": 26, "y": 111, "width": 168, "height": 128, "scale": 1}
    assert app.page.clips == [clip, clip]
    assert _pair()["mode"] == "crop"


def test_preview_bridge_maps_both_corners_through_letterboxing():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    panel = importlib.import_module(f"{pkg.__name__}.browser_panel")._INTERACTIVE_PAGE
    bridge = panel[panel.index("function send("):panel.index("const BTN=")]
    script = """
    const EMBED=true, connected=true, devW=400, devH=300;
    const cv={width:800, height:600, getBoundingClientRect:()=>({left:10, top:20, width:200, height:200})};
    const sent=[], ws={readyState:1, send:data=>sent.push(JSON.parse(data))};
    const parent={}, window={addEventListener:(name,fn)=>window[name]=fn};
    """ + bridge + """
    const post = data => window.message({source:parent, origin:'https://host', data});
    post({type:'protoagent:init'});
    post({type:'preview-pick', t:'pick-mode', enabled:true});
    post({type:'preview-pick', t:'pick-area', x:.25, y:.25, w:.5, h:.25, request:7});
    console.log(JSON.stringify(sent));
    """
    assert json.loads(subprocess.check_output([node, "-e", script], timeout=10)) == [
        {"t": "pick-mode", "enabled": True},
        {"t": "pick-area", "x": 100, "y": 50, "w": 200, "h": 100, "request": 7}
    ]
