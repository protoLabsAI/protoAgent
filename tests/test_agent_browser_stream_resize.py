"""Preview must recover even when a still page paints just once after resize."""

import asyncio
import base64
import importlib
import json
import struct
from pathlib import Path

import pytest
import websockets

from graph.plugins.testkit import load_plugin

_PKG = load_plugin(Path(__file__).resolve().parents[1] / "plugins" / "agent_browser", "agent_browser")
bs = importlib.import_module(f"{_PKG.__name__}.browser_stream")
OVERRIDE = "Emulation.setDeviceMetricsOverride"
START = "Page.startScreencast"
ACK = "Page.screencastFrameAck"
PANEL = (339, 718)
PHONE = (390, 844)


def _jpeg(width, height, sof=0xC0):
    # SOI, comment, then a single-component frame header. No pixel data needed.
    header = b"\xff\xd8\xff\xfe\x00\x04ok"
    frame = struct.pack(">BBHBHH", 0xFF, sof, 11, 8, height, width)
    return header + frame + b"\x01\x01\x11\x00"


class FakeCDP:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.frames = []
        self.on_start = []
        self.fail_next_start = False
        self.now = asyncio.get_running_loop().time()

    async def connect(self, *args, **kwargs):
        return self

    async def close(self):
        pass

    async def __aiter__(self):
        while True:
            yield await self.incoming.get()

    async def send(self, raw):
        msg = json.loads(raw)
        method = msg["method"]
        self.sent.append((method, msg["params"]))
        if method == START and self.fail_next_start:
            self.fail_next_start = False
            raise OSError("target closing")
        if method == START and self.on_start:
            self.frame(*self.on_start.pop(0))

    def frame(self, width, height, jpeg=None, session=1):
        metadata = {"deviceWidth": width, "deviceHeight": height}
        data = base64.b64encode(jpeg if jpeg is not None else _jpeg(width, height)).decode()
        self.incoming.put_nowait(json.dumps({
            "method": "Page.screencastFrame",
            "params": {"sessionId": session, "data": data, "metadata": metadata},
        }))

    async def deliver(self, jpeg, metadata):
        self.frames.append((metadata.get("deviceWidth"), metadata.get("deviceHeight"), jpeg))

    async def advance(self, seconds=0):
        self.now += seconds
        for _ in range(8):  # let timers, socket writes and the reader drain at this instant
            await asyncio.sleep(0)


@pytest.fixture
async def stream(monkeypatch):
    sock = FakeCDP()
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: sock.now)
    monkeypatch.setattr(websockets, "connect", sock.connect)
    async with bs.CDPStream("ws://fake", sock.deliver) as cdp:
        yield cdp, sock


async def _resize(cdp, preset):
    if preset:
        await cdp.set_device(PHONE)
        return PHONE
    await cdp.set_viewport(*PANEL, 2)
    return PANEL


@pytest.mark.parametrize("preset,size,stale", [
    pytest.param(False, PANEL, _jpeg(313, 718), id="panel"),
    pytest.param(True, PHONE, _jpeg(318, 844, sof=0xC2), id="phone"),
])
async def test_one_stale_frame_prompts_one_delayed_rearm(stream, preset, size, stale):
    cdp, sock = stream
    # Chrome reports the new CSS size even while scaling the previous picture to fit.
    old, new = (*size, stale), (*size, _jpeg(*size))
    sock.on_start = [old, new]
    await _resize(cdp, preset)
    await sock.advance()
    await sock.advance(0.1)
    assert sock.frames == [old]
    assert [method for method, _ in sock.sent] == [OVERRIDE, START, ACK]
    await sock.advance(0.21)
    await sock.advance(1)
    assert sock.frames == [old, new]
    assert sock.sent[3:] == sock.sent[:3]


@pytest.mark.parametrize("preset,first,jpeg", [
    pytest.param(False, None, _jpeg(678, 1436), id="2x"),
    pytest.param(False, _jpeg(313, 718), _jpeg(*PANEL), id="recovered-before-retry"),
    pytest.param(True, None, _jpeg(779, 1688), id="rounded-preset"),
    pytest.param(False, None, _jpeg(313, 718)[:-1], id="truncated-header"),
])
async def test_matching_frame_needs_no_retry_even_if_one_was_pending(stream, preset, first, jpeg):
    cdp, sock = stream
    size = await _resize(cdp, preset)
    if first:
        sock.frame(*size, first)
        await sock.advance()
    sock.frame(*size, jpeg)
    await sock.advance()
    await sock.advance(1)
    assert sock.frames[-1] == (*size, jpeg)
    assert [method for method, _ in sock.sent] == [OVERRIDE, START] + [ACK] * len(sock.frames)


@pytest.mark.parametrize("preset", [False, True])
async def test_stale_bursts_share_one_retry_and_stop_after_three(stream, preset):
    cdp, sock = stream
    size = await _resize(cdp, preset)
    stale = _jpeg(313, 718)
    for burst in range(5):
        await _resize(cdp, preset)  # duplicate observations cannot replenish retries
        for i in range(10):
            sock.frame(*size, stale, session=burst * 10 + i)
        await sock.advance()
        assert len(sock.frames) == (burst + 1) * 10
        assert [p["sessionId"] for m, p in sock.sent if m == ACK] == list(range(len(sock.frames)))
        await sock.advance(0.31)
        await sock.advance(1)  # no new frame, so no further retry
        assert [m for m, _ in sock.sent if m != ACK] == [OVERRIDE, START] * (1 + min(burst + 1, 3))

    # A correct frame or a genuinely new size restores the budget.
    if preset:
        sock.frame(*size)
    else:
        size = (400, 700)
        await cdp.set_viewport(*size)
    sock.sent.clear()
    sock.frame(*size, stale)
    await sock.advance()
    await sock.advance(0.31)
    assert [m for m, _ in sock.sent if m != ACK] == [OVERRIDE, START]


async def test_superseded_or_cleared_preset_cannot_rearm_later(stream):
    cdp, sock = stream
    for size in [(390, 844), (768, 1024), None]:
        await cdp.set_device(size)
        await sock.advance(1)
        sock.frame(318, 730)
        await sock.advance()
    await sock.advance(1)
    assert [m for m, _ in sock.sent if m != ACK] == [
        OVERRIDE, START, OVERRIDE, START, "Emulation.clearDeviceMetricsOverride",
    ]


async def test_failed_rearm_keeps_delivering_and_acking_frames(stream, caplog):
    cdp, sock = stream
    await cdp.set_viewport(339, 778)
    sock.fail_next_start = True
    sock.frame(339, 758, _jpeg(339, 778), session=41)  # stale metadata alone still counts
    await sock.advance()
    with caplog.at_level("DEBUG", logger=bs.log.name):
        await sock.advance(0.31)
    assert "target closing" in caplog.text
    sock.frame(339, 778, session=42)
    await sock.advance()
    assert sock.frames == [(339, 758, _jpeg(339, 778)), (339, 778, _jpeg(339, 778))]
    assert [p["sessionId"] for m, p in sock.sent if m == ACK] == [41, 42]
