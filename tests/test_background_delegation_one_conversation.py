"""Background delegations from one chat continue ONE conversation on the peer (#5939).

The incident (2026-12-05, hub → projectManager): one chat sent projectManager six
background delegations in a row. Each opened a NEW A2A context on the peer, so every
request reached a projectManager that remembered none of the earlier ones — it described
the same watch two ways, and when asked to update it, rewrote it and dropped the release
check the earlier request had set up.

These drive the real path (``delegate_to(background=True)`` → ``BackgroundManager`` → the
A2A adapter) against a fake peer that, like a protoAgent peer, runs one turn per context at
a time and queues a second message on a busy context behind the running turn. They pin that:

* a second background request from the same chat continues the first one's conversation;
* one sent while the first is still running joins it and runs after it — never beside it —
  and each job still gets its OWN reply;
* a request from a different chat gets a different conversation;
* a background job that outlives its poll window and is collected late is not also handed
  to the room's late collection (one reply, delivered once), and its conversation is
  remembered again once it answers.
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

    ``plan`` maps a marker in the message text to ``(steps, step_s)``: the turn reports a new
    status message every ``step_s`` for ``steps`` steps, then completes with ``<task> done``.
    A message on a context whose turn is still running waits (SUBMITTED) until it ends. A
    message without a ``contextId`` gets a fresh one, as a real peer mints."""

    def __init__(self, plan: dict[str, tuple[int, float]]):
        self.plan = plan
        self.tasks: dict[str, dict] = {}
        self.received: list[dict] = []
        self.locks: dict[str, asyncio.Lock] = {}
        self.running: set[str] = set()
        self.max_concurrent = 0
        self.order: list[str] = []
        self._timers: list[asyncio.Task] = []
        self._contexts = 0

    async def _run(self, tid: str, ctx: str, steps: int, step_s: float) -> None:
        async with self.locks.setdefault(ctx, asyncio.Lock()):
            self.running.add(tid)
            self.max_concurrent = max(self.max_concurrent, len(self.running))
            task = self.tasks[tid]
            for n in range(steps):
                task["status"] = {"state": "TASK_STATE_WORKING", "message": {"parts": [{"text": f"{tid} step {n}"}]}}
                await asyncio.sleep(step_s)
            task["artifacts"] = [{"parts": [{"text": f"{tid} done"}]}]
            task["status"] = {"state": "TASK_STATE_COMPLETED"}
            self.running.discard(tid)
            self.order.append(tid)

    def context_of(self, marker: str) -> str:
        return self.tasks[f"t-{marker}"]["contextId"]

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
            steps, step_s = self.plan[marker]
            tid = f"t-{marker}"
            ctx = msg.get("contextId")
            if not ctx:
                self._contexts += 1
                ctx = f"ctx-{self._contexts}"
            self.tasks[tid] = {"id": tid, "contextId": ctx, "status": {"state": "TASK_STATE_SUBMITTED"}}
            self._timers.append(asyncio.create_task(self._run(tid, ctx, steps, step_s)))
            return httpx.Response(200, json={"jsonrpc": "2.0", "result": {"task": self.tasks[tid]}})
        if method == "GetTask":
            tid = body["params"]["id"]
            if tid not in self.tasks:
                return httpx.Response(200, json={"jsonrpc": "2.0", "error": {"code": -32001, "message": "task not found"}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "result": {"task": self.tasks[tid]}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "error": {"code": -32601, "message": "nope"}})


@pytest.fixture
def wire(monkeypatch, tmp_path):
    import runtime.state as rs
    from plugins.delegates import _build_delegate_to, conversations
    from plugins.delegates.registry import DelegateRegistry

    conversations.reset()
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

    yield mgr, install
    conversations.reset()


async def _send(delegate_to, query: str, *, session: str = "s-hub") -> str:
    out = await delegate_to.coroutine(
        target="projectManager", query=query, background=True, state={"session_id": session}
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
    """Wait until the peer has accepted ``job_id``'s request (its task id is on the job)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        job = store.get(job_id)
        if job is not None and job.peer_task_id:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{job_id} was never acknowledged by the peer")


def test_a_second_request_continues_the_first_ones_conversation(wire):
    mgr, install = wire
    peer = SerialPeer({"FIRST": (1, 0.01), "SECOND": (1, 0.01)})
    delegate_to = install(peer)

    async def run():
        first = await _send(delegate_to, "FIRST: set up the merge watch")
        assert (await _settled(mgr.store, first)).status == "completed"
        second = await _send(delegate_to, "SECOND: add a release check to that watch")
        assert (await _settled(mgr.store, second)).status == "completed"

    asyncio.run(run())
    assert peer.context_of("SECOND") == peer.context_of("FIRST")
    assert peer.received[1]["message"]["contextId"] == peer.context_of("FIRST")


def test_a_request_sent_while_the_first_runs_queues_behind_it_and_gets_its_own_reply(wire):
    mgr, install = wire
    # FIRST reports progress for ~0.6s; SECOND arrives while it is still working.
    peer = SerialPeer({"FIRST": (6, 0.1), "SECOND": (1, 0.01)})
    delegate_to = install(peer)

    async def run():
        first = await _send(delegate_to, "FIRST: card the defect")
        await _acknowledged(mgr.store, first)
        second = await _send(delegate_to, "SECOND: also cover plugin_read_file")
        return await _settled(mgr.store, first), await _settled(mgr.store, second)

    first_job, second_job = asyncio.run(run())
    assert peer.context_of("SECOND") == peer.context_of("FIRST")
    assert peer.max_concurrent == 1
    assert peer.order == ["t-FIRST", "t-SECOND"]
    assert first_job.status == second_job.status == "completed"
    assert "t-FIRST done" in first_job.result and "t-SECOND" not in first_job.result
    assert "t-SECOND done" in second_job.result and "t-FIRST" not in second_job.result


def test_a_different_chat_gets_a_different_conversation(wire):
    mgr, install = wire
    peer = SerialPeer({"FIRST": (1, 0.01), "OTHER": (1, 0.01)})
    delegate_to = install(peer)

    async def run():
        first = await _send(delegate_to, "FIRST: from chat one", session="s-one")
        await _settled(mgr.store, first)
        other = await _send(delegate_to, "OTHER: from chat two", session="s-two")
        await _settled(mgr.store, other)

    asyncio.run(run())
    assert peer.context_of("OTHER") != peer.context_of("FIRST")


def test_a_late_collected_job_is_delivered_once_and_keeps_the_conversation(wire, monkeypatch):
    from plugins.delegates import conversations, late

    mgr, install = wire
    # LONG goes quiet longer than the poll window, so its own job collects it late.
    monkeypatch.setattr(late, "_FIRST_POLL_S", 0.05)
    monkeypatch.setattr(late, "_MAX_POLL_S", 0.05)
    peer = SerialPeer({"LONG": (1, 3.0), "NEXT": (1, 0.01)})
    delegate_to = install(peer, poll_timeout_s=0.2)

    async def run():
        long_job = await _send(delegate_to, "LONG: build the release tracker")
        settled = await _settled(mgr.store, long_job)
        # Only the job delivers it: nothing is left for the room's late collection.
        pending_after = conversations.snapshot_pending()
        nxt = await _send(delegate_to, "NEXT: what does the tracker check?")
        await _settled(mgr.store, nxt)
        return settled, pending_after

    long_job, pending = asyncio.run(run())
    assert long_job.status == "completed" and "t-LONG done" in long_job.result
    assert pending == {}
    assert peer.context_of("NEXT") == peer.context_of("LONG")
