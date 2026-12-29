"""Preview: a browser that stops drawing after a Mac's display slept is relaunched once.

Two layers, no real Chrome: ``CDPStream.stopped_drawing`` over a fake CDP socket (the
detection), and the panel's ``/stream`` route over a fake stream (close → wake → reopen →
re-arm, the one automatic try, and the Reopen browser card)."""

import asyncio
import importlib
import io
import json
import subprocess
from pathlib import Path

import pytest
import websockets
from fastapi import FastAPI
from fastapi.testclient import TestClient

from graph.plugins.testkit import load_plugin
from tests.test_agent_browser_stream_resize import FakeCDP

_PKG = load_plugin(Path(__file__).resolve().parents[1] / "plugins" / "agent_browser", "agent_browser")
bs = importlib.import_module(f"{_PKG.__name__}.browser_stream")
bp = importlib.import_module(f"{_PKG.__name__}.browser_panel")
URL = "http://localhost:5173/settings"
SERVER = {"running": True, "url": "http://localhost:5173/"}
STALLED = "The browser stopped drawing after the display slept."


# ── detection: CDPStream.stopped_drawing over a fake CDP socket ──────────────────


class AnsweringCDP(FakeCDP):
    """The resize test's fake socket, plus a page that answers Runtime.evaluate (or not)."""

    def __init__(self):
        super().__init__()
        self.href = URL   # None: the page doesn't answer

    async def send(self, raw):
        await super().send(raw)
        msg = json.loads(raw)
        if msg["method"] == "Runtime.evaluate" and self.href is not None:
            self.incoming.put_nowait(json.dumps({"id": msg["id"], "result": {"result": {"value": self.href}}}))


@pytest.fixture
async def stream(monkeypatch):
    sock = AnsweringCDP()
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: sock.now)
    monkeypatch.setattr(websockets, "connect", sock.connect)
    async with bs.CDPStream("ws://fake", sock.deliver) as cdp:
        yield cdp, sock


async def _settle(sock, seconds=0):
    await sock.advance(seconds)
    for _ in range(3):
        await sock.advance()


async def test_no_first_frame_while_the_page_answers_is_a_stall(stream):
    cdp, sock = stream
    await cdp.start_screencast()
    watch = asyncio.create_task(cdp.stopped_drawing())
    await _settle(sock, bs.FIRST_FRAME_LIMIT - 0.1)
    assert not watch.done()
    await _settle(sock, 0.2)
    assert watch.done() and watch.result() == URL
    assert "Runtime.evaluate" in [m for m, _ in sock.sent]


async def test_one_frame_then_nothing_is_healthy(stream):
    cdp, sock = stream
    await cdp.start_screencast()
    watch = asyncio.create_task(cdp.stopped_drawing())
    await _settle(sock, 1)
    sock.frame(1280, 800)
    await _settle(sock)
    assert watch.done() and watch.result() is None
    # A still page sends nothing after a re-arm; that never counts once it has drawn.
    await cdp.set_viewport(400, 700)
    again = asyncio.create_task(cdp.stopped_drawing())
    await _settle(sock, 30)
    assert again.done() and again.result() is None
    assert "Runtime.evaluate" not in [m for m, _ in sock.sent]


async def test_a_page_that_does_not_answer_is_not_a_stall(stream):
    cdp, sock = stream
    sock.href = None
    await cdp.start_screencast()
    watch = asyncio.create_task(cdp.stopped_drawing())
    await _settle(sock, bs.FIRST_FRAME_LIMIT + 0.1)
    await _settle(sock, bs._CALL_TIMEOUT + 0.1)
    assert watch.done() and watch.result() is None


async def test_a_rearm_before_the_first_frame_restarts_the_limit(stream):
    cdp, sock = stream
    await cdp.start_screencast()
    watch = asyncio.create_task(cdp.stopped_drawing())
    await _settle(sock, 3)
    await cdp.dispatch({"t": "refresh"})   # re-arms the screencast
    await _settle(sock, 2.5)
    assert not watch.done()
    await _settle(sock, 2.6)
    assert watch.result() == URL


# ── the route: relaunch once, or ask with the Reopen browser card ────────────────


class Browser:
    """Records the CLI, the display wake and every armed stream, in order."""

    def __init__(self, stalls, pages, devtools=0):
        self.log = []
        self.devtools = devtools   # open DevTools windows (devtools:// page targets)
        self.stalls = list(stalls)   # stopped_drawing() result per armed stream, in order
        self.pages = pages
        self.url = self.stalls[0] or URL
        self.server = SERVER
        self.page = 1
        self.barrier = None
        self.sizes = []

    def run(self, argv, **kwargs):
        verb = argv[1:]
        if "close" in verb:
            self.log.append("close")
        elif "open" in verb:
            self.log.append(("open", verb[verb.index("open") + 1:]))
            self.page += 1
        return subprocess.CompletedProcess(argv, 0, "", "")

    def wake(self, *a, **kw):
        self.log.append("wake")
        return True


@pytest.fixture
def browser(monkeypatch):
    def make(stalls, pages=1, devtools=0):
        b = Browser(stalls, pages, devtools)

        class Stream:
            def __init__(self, page_ws, on_frame, quality=80, nav_cb=None):
                self.page_ws, self.nav_cb = page_ws, nav_cb
                self.on_frame = on_frame

            async def __aenter__(self):
                self.reader_task = asyncio.get_running_loop().create_future()  # never dies
                return self

            async def __aexit__(self, *exc):
                pass

            async def start_screencast(self):
                b.log.append(("arm", self.page_ws))
                await self.nav_cb({"url": self.page_ws, "title": "", "canBack": False, "canForward": False})

            async def stopped_drawing(self):
                if b.barrier and self.page_ws == "ws://page1":
                    await b.barrier.wait()
                stalled = b.stalls.pop(0)
                if stalled is None:
                    await self.on_frame(b"jpeg", {"deviceWidth": 800, "deviceHeight": 600})
                return stalled

            async def dispatch(self, msg):
                if msg["t"] == "resize":
                    b.sizes.append((self.page_ws, msg["w"], msg["h"]))

        monkeypatch.setitem(bp._recoveries, bp.runtime.shared_session_name(), bp._Recovery())
        monkeypatch.setattr(bs, "CDPStream", Stream)
        monkeypatch.setattr(bs, "resolve_page_target", lambda *a, **k: (f"ws://page{b.page}", ""))
        targets = [{"type": "page", "url": b.url}] * b.pages + [
            {"type": "page", "url": "devtools://devtools/x"},
        ] * b.devtools + [{"type": "page", "url": "chrome://newtab/"}]
        monkeypatch.setattr(bs.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(targets).encode()))
        monkeypatch.setattr(bp.preview.MANAGER, "state", lambda: {"server": b.server})
        monkeypatch.setattr(bp.display, "wake_if_asleep", b.wake)
        monkeypatch.setattr(bp.preflight, "cli_for_run", lambda *a, **k: "agent-browser")
        monkeypatch.setattr(bp.subprocess, "run", b.run)
        app = FastAPI()
        app.include_router(bp.build_panel_data_router({}))
        b.client = TestClient(app)
        return b
    return make


def _connect(b):
    ticket = b.client.post("/stream-ticket").json()["ticket"]
    return b.client.websocket_connect(f"/stream?ticket={ticket}")


def _relaunch(n):
    return ["close", "wake", ("open", [URL]), ("arm", f"ws://page{n}")]


def test_only_the_preview_page_open_relaunches_once_by_itself(browser):
    b = browser([URL, None], pages=1)
    assert bs.open_pages("ws://page1") == [{"type": "page", "url": URL}]
    with _connect(b) as ws:
        assert ws.receive_json()["url"] == "ws://page1"
        assert ws.receive_json()["url"] == "ws://page2"   # the relaunched stream is armed
        assert b.log == [("arm", "ws://page1"), *_relaunch(2)]


def test_the_relaunched_page_gets_the_panel_size(browser):
    # The panel sends its size only when it changes, so nobody would send it again.
    b = browser([URL, None], pages=1)

    class Sized:
        async def wait(self):
            while not b.sizes:
                await asyncio.sleep(0.01)

    b.barrier = Sized()
    with _connect(b) as ws:
        assert ws.receive_json()["url"] == "ws://page1"
        ws.send_json({"t": "resize", "w": 300, "h": 200})
        assert ws.receive_json()["url"] == "ws://page2"
        assert ws.receive_json()["t"] == "meta"
    assert b.sizes == [("ws://page1", 300, 200), ("ws://page2", 300, 200)]


@pytest.mark.parametrize("url, server", [
    ("https://signed-in.example/account", SERVER),
    ("https://localhost:5173/", SERVER),
    ("http://127.0.0.1:5173/", SERVER),
    ("http://localhost:5174/", SERVER),
    (URL, None),
    (URL, {**SERVER, "running": False}),
])
def test_lone_page_outside_running_preview_needs_confirmation(browser, url, server):
    b = browser([url])
    b.server = server
    with _connect(b) as ws:
        assert ws.receive_json()["t"] == "nav"
        card = ws.receive_json()
        assert card["t"] == "stalled" and card["msg"] == STALLED and card["action"] == "Reopen browser"
    assert b.log == [("arm", "ws://page1")]


def test_a_stream_that_drew_is_left_alone(browser):
    b = browser([None], pages=1)
    with _connect(b) as ws:
        assert ws.receive_json()["t"] == "nav"
        ws.send_json({"t": "resize", "w": 300, "h": 200})
        ws.send_json({"t": "reopen-not-a-thing"})
    assert b.log == [("arm", "ws://page1")]


def test_other_pages_open_are_never_closed_and_the_card_asks_first(browser):
    b = browser([URL, None], pages=3)
    with _connect(b) as ws:
        assert ws.receive_json()["t"] == "nav"
        card = ws.receive_json()
        assert card["t"] == "stalled" and card["msg"] == STALLED
        assert card["action"] == "Reopen browser"
        assert "closes the 3 open pages" in card["detail"]
        assert b.log == [("arm", "ws://page1")]

        # r5: pressing Reopen browser runs close → wake → reopen → re-arm.
        ws.send_json({"t": "reopen"})
        assert ws.receive_json()["url"] == "ws://page2"
        assert b.log == [("arm", "ws://page1"), *_relaunch(2)]


def test_an_open_devtools_window_counts_as_another_page(browser):
    b = browser([URL, None], pages=1, devtools=1)
    with _connect(b) as ws:
        assert ws.receive_json()["t"] == "nav"
        card = ws.receive_json()
        assert card["t"] == "stalled" and "closes the 2 open pages" in card["detail"]
    assert b.log == [("arm", "ws://page1")]   # Preview + DevTools: nothing closed


def test_two_stalled_viewers_share_one_relaunch_and_both_get_the_card(browser):
    b = browser([URL] * 4)
    b.barrier = asyncio.Barrier(2)
    with b.client, _connect(b) as first, _connect(b) as second:
        for ws in (first, second):
            assert ws.receive_json()["url"] == "ws://page1"
            assert ws.receive_json()["url"] == "ws://page2"
            card = ws.receive_json()
            assert card["t"] == "stalled" and card["msg"] == STALLED and card["action"] == "Reopen browser"
        assert b.log == [("arm", "ws://page1")] * 2 + _relaunch(2) + [("arm", "ws://page2")]


def test_reconnect_keeps_the_attempt_until_a_viewer_receives_a_frame(browser):
    b = browser([URL, URL, URL, None, URL, None])
    with b.client:
        with _connect(b) as ws:
            assert ws.receive_json()["url"] == "ws://page1"
            assert ws.receive_json()["url"] == "ws://page2"
            assert ws.receive_json()["t"] == "stalled"
        with _connect(b) as ws:
            assert ws.receive_json()["url"] == "ws://page2"
            assert ws.receive_json()["t"] == "stalled"
        with _connect(b) as ws:
            assert ws.receive_json()["t"] == "nav"
            assert ws.receive_json()["t"] == "meta"
            assert ws.receive_bytes() == b"jpeg"
        with _connect(b) as ws:
            assert ws.receive_json()["url"] == "ws://page2"
            assert ws.receive_json()["url"] == "ws://page3"
    assert b.log.count("close") == 2


def test_a_relaunch_that_still_cannot_draw_shows_the_button_instead_of_looping(browser):
    b = browser([URL, URL, None], pages=1)
    with _connect(b) as ws:
        assert ws.receive_json()["url"] == "ws://page1"
        assert ws.receive_json()["url"] == "ws://page2"
        card = ws.receive_json()
        assert card["t"] == "stalled" and card["msg"] == STALLED and card["action"] == "Reopen browser"
        assert b.log == [("arm", "ws://page1"), *_relaunch(2)]   # exactly one automatic try

        ws.send_json({"t": "reopen"})   # the operator may still ask again
        assert ws.receive_json()["url"] == "ws://page3"
        assert b.log[-4:] == _relaunch(3)


@pytest.mark.parametrize("pages", [None, [], [{"url": "https://signed-in.example/"}], [{}]])
def test_missing_or_changed_page_after_the_probe_never_closes_the_browser(browser, monkeypatch, pages):
    b = browser([URL], pages=1)
    monkeypatch.setattr(bs, "open_pages", lambda *a, **k: pages)
    with _connect(b) as ws:
        assert ws.receive_json()["t"] == "nav"
        card = ws.receive_json()
        assert card["t"] == "stalled" and "closes the open pages" in card["detail"]
    assert "close" not in b.log


def test_the_panel_page_renders_the_card_and_sends_reopen():
    page = bp._INTERACTIVE_PAGE
    assert 'm.t==="stalled"' in page and "showStalled(m)" in page
    assert 'send({t:"reopen"})' in page and "window.reopenBrowser=reopenBrowser" in page


def test_open_pages_distinguishes_no_real_pages_from_an_unreadable_list(monkeypatch):
    targets = [{"type": "page", "url": "chrome://newtab/"}, {"type": "service_worker", "url": URL}]
    monkeypatch.setattr(bs.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(targets).encode()))
    assert bs.open_pages("ws://127.0.0.1:9222/devtools/page/1") == []

    def unreadable(*a, **k):
        raise OSError("refused")
    monkeypatch.setattr(bs.urllib.request, "urlopen", unreadable)
    assert bs.open_pages("ws://127.0.0.1:9222/devtools/page/1") is None
