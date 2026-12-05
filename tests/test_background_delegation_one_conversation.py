"""Background delegations from one chat continue ONE conversation on the peer (#5939).

The incident (2026-12-05, hub → projectManager): six background delegations from one chat
opened six peer contexts, so each request reached a projectManager that remembered none of
the earlier ones — it rewrote a watch and dropped the release check it had set up.

Driven through ``delegate_to(background=True)`` → ``BackgroundManager`` → the A2A adapter
against a fake peer that, like protoAgent, runs one turn per context and queues the rest.
Pinned: a later request continues the chat's conversation (not another chat's, not with
``fresh_session``); one sent while the first runs, or back to back, queues behind it and
gets its own reply; a late-collected job is delivered once and keeps the conversation.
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


async def _send(delegate_to, query: str, *, session: str = "s-hub", **kw) -> str:
    out = await delegate_to.coroutine(
        target="projectManager", query=query, background=True, state={"session_id": session}, **kw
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


@pytest.mark.parametrize(("second", "same"), [
    ({}, True),  # the same chat continues the conversation
    ({"session": "s-other"}, False),  # another chat has its own
    ({"fresh_session": True}, False),  # an explicit fresh session opens a new one
])
def test_a_later_request_continues_the_chats_conversation(wire, second, same):
    mgr, install = wire
    peer = SerialPeer({"FIRST": (1, 0.01), "SECOND": (1, 0.01)})
    delegate_to = install(peer)

    async def run():
        await _settled(mgr.store, await _send(delegate_to, "FIRST: set up the merge watch"))
        await _settled(mgr.store, await _send(delegate_to, "SECOND: add a release check", **second))

    asyncio.run(run())
    assert (peer.context_of("SECOND") == peer.context_of("FIRST")) is same
    assert ("contextId" in peer.received[-1]["message"]) is same


def test_a_request_sent_while_the_first_runs_queues_behind_it_and_gets_its_own_reply(wire):
    mgr, install = wire
    # FIRST reports progress for ~0.6s; SECOND arrives while it is still working.
    peer = SerialPeer({"FIRST": (6, 0.1), "SECOND": (1, 0.01)})
    delegate_to = install(peer)

    async def run():
        first = await _send(delegate_to, "FIRST: card the defect")
        await _acknowledged(mgr.store, first)
        second = await _send(delegate_to, "SECOND: also cover plugin_read_file")
        # The case under test: the first request is still running when the second is sent.
        assert mgr.store.get(first).status == "running"
        assert "t-FIRST" in peer.running
        return await _settled(mgr.store, first), await _settled(mgr.store, second)

    first_job, second_job = asyncio.run(run())
    assert peer.context_of("SECOND") == peer.context_of("FIRST")
    assert peer.max_concurrent == 1
    assert peer.order == ["t-FIRST", "t-SECOND"]
    assert first_job.status == second_job.status == "completed"
    assert "t-FIRST done" in first_job.result and "t-SECOND" not in first_job.result
    assert "t-SECOND done" in second_job.result and "t-FIRST" not in second_job.result


def test_two_requests_sent_back_to_back_share_one_conversation(wire):
    """Both sent in one turn, before the peer has accepted the first or named a conversation
    for it: the second waits for the first to be accepted, then joins it."""
    mgr, install = wire
    peer = SerialPeer({"FIRST": (4, 0.1), "SECOND": (1, 0.01)})
    delegate_to = install(peer)

    async def run():
        first = await _send(delegate_to, "FIRST: card the defect")
        second = await _send(delegate_to, "SECOND: and the other one")
        return await _settled(mgr.store, first), await _settled(mgr.store, second)

    first_job, second_job = asyncio.run(run())
    assert peer.context_of("SECOND") == peer.context_of("FIRST")
    assert peer.max_concurrent == 1
    assert peer.order == ["t-FIRST", "t-SECOND"]
    assert "t-FIRST done" in first_job.result and "t-SECOND done" in second_job.result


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
