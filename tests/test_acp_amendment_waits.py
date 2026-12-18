"""An amendment to a running coding (ACP) delegation waits for it instead of running beside it.

The incident (jobCoach, 2026-12-17): a pass-2 job to the ``opus`` coding delegate was still
running when two corrections were sent with ``delegate_to(amends=…)``. A coding delegate has
no peer conversation to queue on: each background job gets a fresh session in the same git
checkout, so all three coders edited one working tree at once. The tool's own docs promised
the amendment would wait for the in-flight turn.

These drive ``delegate_to`` → ``BackgroundManager`` with the registry's dispatch faked as a
coder that takes a while, and pin that an amendment (and an amendment of an amendment) only
starts after the job it amends has settled, and is told how that job ended.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from background.manager import BackgroundManager
from background.store import BackgroundStore


class SlowCoder:
    """Stands in for ``registry.dispatch`` to an ACP delegate: each run takes ``run_s``."""

    def __init__(self, run_s: float = 0.3):
        self.run_s = run_s
        self.running = 0
        self.max_concurrent = 0
        self.started: list[str] = []
        self.queries: list[str] = []

    async def dispatch(self, target, query, **_kw):
        marker = next((m for m in ("ORIGINAL", "FIRST-FIX", "SECOND-FIX", "UNRELATED") if m in query.split("\n\n")[-1]), "?")
        self.started.append(marker)
        self.queries.append(query)
        self.running += 1
        self.max_concurrent = max(self.max_concurrent, self.running)
        try:
            await asyncio.sleep(self.run_s)
        finally:
            self.running -= 1
        return f"{marker} done"


@pytest.fixture
def wire(monkeypatch, tmp_path):
    import runtime.state as rs
    import plugins.delegates as delegates
    from plugins.delegates.registry import DelegateRegistry

    monkeypatch.setattr(delegates, "_AMENDMENT_WAIT_POLL_S", 0.02, raising=False)
    mgr = BackgroundManager(
        agent_name="jobCoach",
        invoke_url="http://127.0.0.1:0",
        store=BackgroundStore(str(tmp_path / "background" / "jobs.db")),
    )
    monkeypatch.setattr(rs.STATE, "background_mgr", mgr, raising=False)
    registry = DelegateRegistry([{"name": "opus", "type": "acp", "command": "true", "workdir": str(tmp_path)}])
    coder = SlowCoder()
    monkeypatch.setattr(registry, "dispatch", coder.dispatch)
    return mgr, delegates._build_delegate_to(registry), coder


async def _send(delegate_to, query: str, *, amends: str = "") -> str:
    out = await delegate_to.coroutine(
        target="opus", query=query, background=True, amends=amends, state={"session_id": "chat-1"}
    )
    assert "job `" in out, out
    return out.split("job `", 1)[1].split("`", 1)[0]


async def _settled(store: BackgroundStore, job_id: str, timeout: float = 10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        job = store.get(job_id)
        if job is not None and job.status not in ("running", "queued"):
            return job
        await asyncio.sleep(0.01)
    raise AssertionError(f"{job_id} never settled")


async def test_amendments_to_a_running_coder_run_one_after_another(wire):
    mgr, delegate_to, coder = wire

    original = await _send(delegate_to, "ORIGINAL: pass 2 on the portfolio prototype.")
    await asyncio.sleep(0.05)  # the original is mid-run
    first_fix = await _send(delegate_to, "FIRST-FIX: cut the 'Live pieces' line.", amends=original)
    second_fix = await _send(delegate_to, "SECOND-FIX: drop the copy-lint tests.", amends=first_fix)

    for job_id in (original, first_fix, second_fix):
        job = await _settled(mgr.store, job_id)
        assert job.status == "completed", job.error

    assert coder.max_concurrent == 1, "an amendment ran beside the job it amends in the same checkout"
    assert coder.started == ["ORIGINAL", "FIRST-FIX", "SECOND-FIX"]
    # Told how the amended job ended (re-read after the wait), not "still running".
    amended_brief = coder.queries[1]
    assert "[Amendment:" in amended_brief
    assert ", answered;" in amended_brief.split("\n\n")[0], amended_brief


async def test_an_unrelated_job_to_the_same_coder_is_not_held(wire):
    mgr, delegate_to, coder = wire

    original = await _send(delegate_to, "ORIGINAL: pass 2 on the portfolio prototype.")
    await asyncio.sleep(0.05)
    other = await _send(delegate_to, "UNRELATED: refresh the résumé PDF.")
    await _settled(mgr.store, original)
    await _settled(mgr.store, other)
    assert coder.max_concurrent == 2  # only amendments wait; independent jobs keep running in parallel


async def test_an_amendment_to_a_finished_job_runs_at_once(wire):
    mgr, delegate_to, coder = wire

    original = await _send(delegate_to, "ORIGINAL: pass 2 on the portfolio prototype.")
    await _settled(mgr.store, original)
    started = time.monotonic()
    fix = await _send(delegate_to, "FIRST-FIX: cut the 'Live pieces' line.", amends=original)
    await _settled(mgr.store, fix)
    assert time.monotonic() - started < 2.0
    assert coder.started == ["ORIGINAL", "FIRST-FIX"]


async def test_waiting_amendments_do_not_hold_background_slots(wire, monkeypatch):
    """A queue of corrections must not starve unrelated background work: the wait runs
    before the job takes a slot under the shared cap."""
    mgr, delegate_to, coder = wire
    mgr._sem = asyncio.Semaphore(2)

    original = await _send(delegate_to, "ORIGINAL: pass 2 on the portfolio prototype.")
    await asyncio.sleep(0.05)
    first_fix = await _send(delegate_to, "FIRST-FIX: cut the 'Live pieces' line.", amends=original)
    await _send(delegate_to, "SECOND-FIX: drop the copy-lint tests.", amends=first_fix)
    await asyncio.sleep(0.05)
    other = await _send(delegate_to, "UNRELATED: refresh the résumé PDF.")
    await asyncio.sleep(0.1)

    # With 2 slots, one taken by the running original, the unrelated job got the other.
    assert coder.started[:2] == ["ORIGINAL", "UNRELATED"], coder.started
    assert (await _settled(mgr.store, other)).status == "completed"
