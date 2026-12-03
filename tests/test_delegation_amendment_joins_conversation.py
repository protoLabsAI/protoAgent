"""An amendment joins the conversation of the request it amends (#5913).

The incident (2026-12-02, hub → projectManager): the hub delegated a request in the
background, then sent a correction with ``delegate_to(amends=…)`` while the peer was still
working on the first one. The amendment opened a NEW peer context, so the peer ran two
turns at once on the same work. They cancelled each other's cards and overwrote each
other's specs, and the run that never saw the correction finished last.

These drive the real path (``delegate_to`` → ``BackgroundManager`` → the A2A adapter)
against a fake peer that, like a protoAgent peer, runs one turn per context at a time and
queues a second message on a busy context behind the running turn. They pin that:

* an amendment to a still-running request is sent on that request's contextId, so the two
  never run at once and the amendment runs after the original;
* the wait behind the original isn't cut off by ``poll_timeout_s`` while the original keeps
  making progress;
* an amendment to a completed request lands in its conversation too;
* an amendment to a failed or parked request, or one the peer can't find, opens a fresh
  conversation as before.
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from background.manager import BackgroundManager
from background.store import BackgroundStore

URL = "http://peer.example/a2a"
_RealAsyncClient = httpx.AsyncClient


class SerialPeer:
    """An A2A 1.0 peer that runs one turn per context at a time, like protoAgent's executor.

    ``plan`` maps a marker in the message text to ``(steps, final_state)``. A turn reports a
    new status message every ``step_s`` for ``steps`` steps, then settles. A message on a
    context whose turn is still running waits (SUBMITTED, no progress) until it ends."""

    def __init__(self, plan: dict[str, tuple[int, str]], *, step_s: float = 0.1, lose_tasks: bool = False):
        self.plan = plan
        self.step_s = step_s
        self.lose_tasks = lose_tasks
        self.tasks: dict[str, dict] = {}
        self.received: list[dict] = []
        self.locks: dict[str, asyncio.Lock] = {}
        self.running: set[str] = set()
        self.max_concurrent = 0
        self.order: list[str] = []
        self._timers: list[asyncio.Task] = []

    async def _run(self, tid: str, ctx: str, steps: int, final: str) -> None:
        lock = self.locks.setdefault(ctx, asyncio.Lock())
        async with lock:
            self.running.add(tid)
            self.max_concurrent = max(self.max_concurrent, len(self.running))
            task = self.tasks[tid]
            for n in range(steps):
                task["status"] = {"state": "TASK_STATE_WORKING", "message": {"parts": [{"text": f"{tid} step {n}"}]}}
                await asyncio.sleep(self.step_s)
            if final == "TASK_STATE_COMPLETED":
                task["artifacts"] = [{"parts": [{"text": f"{tid} done"}]}]
                task["status"] = {"state": final}
            else:
                task["status"] = {"state": final, "message": {"parts": [{"text": f"{tid} {final}"}]}}
            self.running.discard(tid)
            self.order.append(tid)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST":
            return httpx.Response(404)  # no agent card: the pre-flight probe degrades
        body = json.loads(request.content)
        method = body.get("method")
        if method == "SendMessage":
            msg = body["params"]["message"]
            self.received.append(body["params"])
            text = msg["parts"][0]["text"]
            marker = next(m for m in self.plan if m in text)
            steps, final = self.plan[marker]
            tid = f"t-{marker}"
            ctx = msg.get("contextId") or f"c-{marker}"
            self.tasks[tid] = {"id": tid, "contextId": ctx, "status": {"state": "TASK_STATE_SUBMITTED"}}
            self._timers.append(asyncio.create_task(self._run(tid, ctx, steps, final)))
            return httpx.Response(200, json={"jsonrpc": "2.0", "result": {"task": self.tasks[tid]}})
        if method == "GetTask":
            tid = body["params"]["id"]
            if tid not in self.tasks or (self.lose_tasks and tid.startswith("t-ORIGINAL")):
                return httpx.Response(200, json={"jsonrpc": "2.0", "error": {"code": -32001, "message": "task not found"}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "result": {"task": self.tasks[tid]}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "error": {"code": -32601, "message": "nope"}})


@pytest.fixture
def wire(monkeypatch, tmp_path):
    import runtime.state as rs
    from plugins.delegates import _build_delegate_to
    from plugins.delegates.registry import DelegateRegistry

    monkeypatch.setattr("security.policy.check_url", lambda *_a, **_k: None)
    mgr = BackgroundManager(
        agent_name="hub",
        invoke_url="http://127.0.0.1:0",
        store=BackgroundStore(str(tmp_path / "background" / "jobs.db")),
    )
    monkeypatch.setattr(rs.STATE, "background_mgr", mgr, raising=False)

    def install(peer: SerialPeer, *, poll_timeout_s: float = 30):
        transport = httpx.MockTransport(peer.handle)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _RealAsyncClient(transport=transport, **kw))
        registry = DelegateRegistry([
            {"name": "projectManager", "type": "a2a", "url": URL, "poll_timeout_s": poll_timeout_s},
        ])
        return _build_delegate_to(registry)

    return mgr, install


async def _send(delegate_to, query: str, *, amends: str = "") -> str:
    out = await delegate_to.coroutine(
        target="projectManager", query=query, background=True, amends=amends, state={"session_id": "s-hub"}
    )
    assert "job `" in out, out
    return out.split("job `", 1)[1].split("`", 1)[0]


async def _settled(store: BackgroundStore, job_id: str, timeout: float = 10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        job = store.get(job_id)
        if job is not None and job.status != "running":
            return job
        await asyncio.sleep(0.01)
    raise AssertionError(f"{job_id} never settled")


async def _acknowledged(store: BackgroundStore, job_id: str, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if store.get(job_id).peer_task_id:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{job_id} was never acknowledged by the peer")


async def test_amending_a_running_request_queues_behind_it_instead_of_running_beside_it(wire):
    mgr, install = wire
    peer = SerialPeer({"AMENDMENT": (2, "TASK_STATE_COMPLETED"), "ORIGINAL": (30, "TASK_STATE_COMPLETED")})
    # The original runs ~3s, several times the no-progress bound: only the original's own
    # progress can keep the amendment's wait alive while it is queued.
    delegate_to = install(peer, poll_timeout_s=0.4)

    original = await _send(delegate_to, "ORIGINAL: add auth support to the SearXNG provider.")
    await _acknowledged(mgr.store, original)
    amendment = await _send(delegate_to, "AMENDMENT: it's basic auth; name the vars to match.", amends=original)

    first = await _settled(mgr.store, original)
    second = await _settled(mgr.store, amendment)

    assert first.status == "completed", first.error
    assert second.status == "completed", second.error
    # The amendment's own answer, not a "still running" handle from a wait that gave up.
    assert "t-AMENDMENT done" in (second.result or ""), second.result
    sent = peer.received[-1]["message"]
    assert sent.get("contextId") == "c-ORIGINAL", "the amendment opened a new conversation"
    assert peer.max_concurrent == 1, "the peer ran the original and the amendment at the same time"
    assert peer.order == ["t-ORIGINAL", "t-AMENDMENT"]
    assert "reconcile what you did" in sent["parts"][0]["text"]


@pytest.mark.parametrize(("final", "joined"), [
    ("TASK_STATE_COMPLETED", "c-ORIGINAL"),  # lands where its history is
    ("TASK_STATE_FAILED", None),  # its thread may be in any state
    ("TASK_STATE_INPUT_REQUIRED", None),  # a message there re-yields the same question
])
async def test_amending_a_settled_request(wire, final, joined):
    mgr, install = wire
    peer = SerialPeer({"AMENDMENT": (1, "TASK_STATE_COMPLETED"), "ORIGINAL": (1, final)})
    delegate_to = install(peer)

    original = await _send(delegate_to, "ORIGINAL brief.")
    await _settled(mgr.store, original)
    amendment = await _send(delegate_to, "AMENDMENT change.", amends=original)
    assert (await _settled(mgr.store, amendment)).status == "completed"
    assert peer.received[-1]["message"].get("contextId") == joined


async def test_an_original_the_peer_cannot_find_still_gets_its_amendment_delivered(wire):
    mgr, install = wire
    peer = SerialPeer({"AMENDMENT": (1, "TASK_STATE_COMPLETED"), "ORIGINAL": (3, "TASK_STATE_COMPLETED")},
                      lose_tasks=True)
    delegate_to = install(peer)

    original = await _send(delegate_to, "ORIGINAL brief.")
    await _acknowledged(mgr.store, original)
    amendment = await _send(delegate_to, "AMENDMENT change.", amends=original)
    assert (await _settled(mgr.store, amendment)).status == "completed"
    assert "contextId" not in peer.received[-1]["message"]


async def test_a_foreground_amendment_waits_out_the_running_request_it_queued_behind(wire):
    """A foreground call has no late collection: without the joined task's progress keeping
    the wait alive, a queued amendment would come back as "still running" after
    ``poll_timeout_s`` although the peer is busy with the very request it amends."""
    mgr, install = wire
    peer = SerialPeer({"AMENDMENT": (1, "TASK_STATE_COMPLETED"), "ORIGINAL": (25, "TASK_STATE_COMPLETED")})
    delegate_to = install(peer, poll_timeout_s=0.5)

    original = await _send(delegate_to, "ORIGINAL brief.")
    await _acknowledged(mgr.store, original)
    reply = await delegate_to.coroutine(
        target="projectManager", query="AMENDMENT change.", amends=original, state={"session_id": "s-hub"}
    )
    assert "t-AMENDMENT done" in str(reply), reply
    assert peer.max_concurrent == 1
    assert peer.received[-1]["message"].get("contextId") == "c-ORIGINAL"


async def test_a_foreground_amendment_with_nothing_to_join_keeps_the_room_path(wire, monkeypatch):
    """Only a resolved join leaves the room path. Amending a failed request opens a fresh
    conversation, so the amendment is an ordinary address: recorded in the room, with the
    room's continuity and late collection."""
    mgr, install = wire
    peer = SerialPeer({"AMENDMENT": (1, "TASK_STATE_COMPLETED"), "ORIGINAL": (1, "TASK_STATE_FAILED")})
    delegate_to = install(peer)
    original = await _send(delegate_to, "ORIGINAL brief.")
    await _settled(mgr.store, original)

    calls: list[str] = []
    import graph.mention_op as mention_op

    real_dispatch = mention_op.dispatch_into_room

    async def room(*a, **kw):
        calls.append("room")
        return await real_dispatch(*a, **kw)

    monkeypatch.setattr(mention_op, "dispatch_into_room", room)
    await delegate_to.coroutine(
        target="projectManager", query="AMENDMENT change.", amends=original, state={"session_id": "s-hub"}
    )
    assert calls == ["room"], "an amendment with nothing to join skipped the room path"
    assert "contextId" not in peer.received[-1]["message"]
