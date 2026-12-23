"""Tests for background subagents (ADR 0050) — the durable store + the
self-POST manager.

The store's exactly-once drain and restart reconciliation are the parts most
likely to regress (they back the "notify the model exactly once" guarantee). The
manager's firing path is covered by stubbing ``httpx.AsyncClient`` so a unit test
doesn't need a running A2A endpoint — same approach as the scheduler tests.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from background.manager import BackgroundManager, _build_fired_prompt
from background.store import BackgroundStore


def _store(tmp_path: Path) -> BackgroundStore:
    return BackgroundStore(str(tmp_path / "background" / "jobs.db"))


# ── store ────────────────────────────────────────────────────────────────────


class TestStore:
    def test_create_is_running(self, tmp_path):
        s = _store(tmp_path)
        jid = s.create(
            agent_name="a",
            origin_session="s1",
            subagent_type="researcher",
            description="dig",
            prompt="go",
        )
        assert jid.startswith("bg-")
        job = s.get(jid)
        assert job is not None
        assert job.status == "running"
        assert job.notified is False
        assert job.origin_session == "s1"

    def test_no_drain_while_running(self, tmp_path):
        s = _store(tmp_path)
        s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        assert s.drain_pending("s1") == []

    def test_mark_complete_is_idempotent(self, tmp_path):
        s = _store(tmp_path)
        jid = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        assert s.mark_complete(jid, "completed", "the answer") is True
        # a second (e.g. delivery-failure) write must NOT clobber the real result
        assert s.mark_complete(jid, "failed", "nope") is False
        assert s.get(jid).status == "completed"
        assert s.get(jid).result == "the answer"

    def test_drain_is_exactly_once(self, tmp_path):
        s = _store(tmp_path)
        jid = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        s.mark_complete(jid, "completed", "result text")
        first = s.drain_pending("s1")
        assert [j.id for j in first] == [jid]
        assert first[0].result == "result text"
        # drained once → never again
        assert s.drain_pending("s1") == []

    def test_drain_is_session_scoped(self, tmp_path):
        s = _store(tmp_path)
        a = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        b = s.create(agent_name="a", origin_session="s2", subagent_type="researcher", description="d", prompt="p")
        s.mark_complete(a, "completed", "ra")
        s.mark_complete(b, "completed", "rb")
        assert [j.id for j in s.drain_pending("s1")] == [a]
        assert [j.id for j in s.drain_pending("s2")] == [b]

    def test_failed_jobs_drain_too(self, tmp_path):
        s = _store(tmp_path)
        jid = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        s.mark_complete(jid, "failed", "boom")
        drained = s.drain_pending("s1")
        assert [(j.id, j.status) for j in drained] == [(jid, "failed")]

    def test_reconcile_fails_running_jobs(self, tmp_path):
        s = _store(tmp_path)
        running = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        done = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d2", prompt="p2")
        s.mark_complete(done, "completed", "ok")
        assert s.reconcile_interrupted() == 1  # only the running one
        assert s.get(running).status == "failed"
        assert s.get(done).status == "completed"

    def test_list_filters(self, tmp_path):
        s = _store(tmp_path)
        a = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        s.create(agent_name="a", origin_session="s2", subagent_type="researcher", description="d", prompt="p")
        s.mark_complete(a, "completed", "x")
        assert {j.id for j in s.list(origin_session="s1")} == {a}
        assert {j.status for j in s.list(status="completed")} == {"completed"}
        assert len(s.list()) == 2

    def test_dismiss_hides_a_finished_job_but_retains_it(self, tmp_path):
        # #1808: dismiss is a SOFT flag — the job drops out of the panel listing but its row
        # (and report) are retained, so the chat card can still open the full report by id.
        s = _store(tmp_path)
        jid = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        s.mark_complete(jid, "completed", "done")
        assert s.dismiss(jid) is True
        assert s.get(jid) is not None and s.get(jid).dismissed is True  # retained
        assert {j.id for j in s.list()} == set()  # but hidden from the panel
        assert s.dismiss(jid) is False  # already dismissed — idempotent

    def test_dismiss_keeps_a_running_job(self, tmp_path):
        s = _store(tmp_path)
        jid = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        assert s.dismiss(jid) is False  # running jobs are kept — cancel first
        assert {j.id for j in s.list()} == {jid}  # still shown

    def test_dismiss_finished_hides_only_finished(self, tmp_path):
        s = _store(tmp_path)
        done = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        s.mark_complete(done, "completed", "r")
        run = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        assert s.dismiss_finished() == 1
        assert {j.id for j in s.list()} == {run}  # finished hidden, running kept
        assert s.get(done) is not None  # retained, just hidden

    def test_dismiss_finished_is_session_scoped(self, tmp_path):
        s = _store(tmp_path)
        a = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        b = s.create(agent_name="a", origin_session="s2", subagent_type="researcher", description="d", prompt="p")
        s.mark_complete(a, "completed", "ra")
        s.mark_complete(b, "completed", "rb")
        assert s.dismiss_finished("s1") == 1
        assert {j.id for j in s.list()} == {b}  # only s2 still shown
        assert s.get(a) is not None  # a retained, just hidden

    # ── retention (#4726) ─────────────────────────────────────────────────────

    def _job(self, s, session="s1", *, status=None, completed=None, drain=False):
        jid = s.create(agent_name="a", origin_session=session, subagent_type="researcher", description="d", prompt="p")
        if status is not None:
            s.mark_complete(jid, status, "r", now=completed)
        if drain:
            s.drain_pending(session)
        return jid

    def test_prune_deletes_an_old_delivered_finished_job(self, tmp_path):
        s = _store(tmp_path)
        old = datetime.now(UTC) - timedelta(days=100)
        done = self._job(s, status="completed", completed=old, drain=True)
        failed = self._job(s, "s2", status="failed", completed=old, drain=True)
        canceled = self._job(s, "s3", status="canceled", completed=old, drain=True)
        s.dismiss(canceled)  # dismissed or not doesn't matter
        assert s.prune(90) == 3
        assert all(s.get(j) is None for j in (done, failed, canceled))

    def test_prune_keeps_a_running_job(self, tmp_path):
        s = _store(tmp_path)
        old = datetime.now(UTC) - timedelta(days=100)
        running = s.create(
            agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p", now=old
        )
        assert s.prune(90) == 0
        assert s.get(running) is not None

    def test_prune_keeps_an_undelivered_result(self, tmp_path):
        s = _store(tmp_path)
        pending = self._job(s, status="completed", completed=datetime.now(UTC) - timedelta(days=100))
        assert s.prune(90) == 0
        assert s.get(pending).notified is False

    def test_prune_keeps_a_recent_delivered_job(self, tmp_path):
        s = _store(tmp_path)
        recent = self._job(s, status="completed", completed=datetime.now(UTC) - timedelta(days=10), drain=True)
        assert s.prune(90) == 0
        assert s.get(recent) is not None

    def test_prune_zero_keeps_everything(self, tmp_path):
        s = _store(tmp_path)
        old = self._job(s, status="completed", completed=datetime.now(UTC) - timedelta(days=1000), drain=True)
        assert s.prune(0) == 0
        assert s.get(old) is not None

    # ── fan-out batches (#1766) ───────────────────────────────────────────────

    def test_batch_id_persists_and_defaults_none(self, tmp_path):
        s = _store(tmp_path)
        lone = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        member = s.create(
            agent_name="a",
            origin_session="s1",
            subagent_type="researcher",
            description="d",
            prompt="p",
            batch_id="batch-A",
        )
        assert s.get(lone).batch_id is None  # unbatched spawn → NULL
        assert s.get(member).batch_id == "batch-A"

    def test_batch_size_and_outstanding(self, tmp_path):
        s = _store(tmp_path)
        ids = [
            s.create(
                agent_name="a",
                origin_session="s1",
                subagent_type="researcher",
                description=f"d{i}",
                prompt="p",
                batch_id="batch-A",
            )
            for i in range(3)
        ]
        # a job in a DIFFERENT batch (and one unbatched) must not leak into the counts
        s.create(
            agent_name="a",
            origin_session="s1",
            subagent_type="researcher",
            description="other",
            prompt="p",
            batch_id="batch-B",
        )
        s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="lone", prompt="p")
        assert s.batch_size("batch-A") == 3
        assert s.batch_outstanding("batch-A") == 3  # all running
        s.mark_complete(ids[0], "completed", "r0")
        assert s.batch_outstanding("batch-A") == 2  # a queued/running sibling still counts
        s.mark_complete(ids[1], "failed", "boom")
        s.mark_complete(ids[2], "completed", "r2")
        assert s.batch_outstanding("batch-A") == 0  # fully settled
        assert s.batch_size("batch-A") == 3  # size never changes
        # null / unknown batch is empty, never an error
        assert s.batch_size("") == 0 and s.batch_size("nope") == 0
        assert s.batch_outstanding("") == 0

    def test_batch_status_counts(self, tmp_path):
        s = _store(tmp_path)
        ids = [
            s.create(
                agent_name="a",
                origin_session="s1",
                subagent_type="researcher",
                description=f"d{i}",
                prompt="p",
                batch_id="batch-A",
            )
            for i in range(3)
        ]
        s.mark_complete(ids[0], "completed", "r0")
        s.mark_complete(ids[1], "failed", "boom")  # a failed member is still a settled member
        # ids[2] left running
        counts = s.batch_status_counts("batch-A")
        assert counts == {"completed": 1, "failed": 1, "running": 1}
        assert s.batch_status_counts("nope") == {}

    def test_new_store_columns_migrate_in_place(self, tmp_path):
        """A legacy DB upgrades in place: old rows get safe defaults and new rows can
        persist the current batch and authored-result fields."""
        import sqlite3

        db_path = tmp_path / "background" / "jobs.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(db_path))
        con.execute(
            """
            CREATE TABLE background_jobs (
                id TEXT PRIMARY KEY, agent_name TEXT NOT NULL, origin_session TEXT NOT NULL,
                subagent_type TEXT NOT NULL, description TEXT NOT NULL, prompt TEXT NOT NULL,
                status TEXT NOT NULL, result TEXT, notified INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, completed_at TEXT
            )
            """
        )
        con.execute(
            "INSERT INTO background_jobs (id, agent_name, origin_session, subagent_type, description, prompt, "
            "status, result, notified, created_at, completed_at) "
            "VALUES ('bg-old', 'a', 's1', 'researcher', 'legacy', 'p', 'completed', 'r', 0, 't1', 't2')"
        )
        con.commit()
        con.close()

        s = BackgroundStore(str(db_path))  # opening runs the guarded migration
        old = s.get("bg-old")
        assert old is not None and old.batch_id is None  # legacy row migrated, unbatched
        assert old.result_author == ""  # legacy results remain ordinary task notifications
        new = s.create(
            agent_name="a",
            origin_session="s1",
            subagent_type="researcher",
            description="d",
            prompt="p",
            batch_id="batch-A",
            result_author="proto",
        )
        assert s.get(new).batch_id == "batch-A"
        assert s.get(new).result_author == "proto"
        assert s.batch_size("batch-A") == 1


# ── manager ──────────────────────────────────────────────────────────────────


class _FakeResponse:
    def __init__(self, status_code: int, text: str = "", body: dict | None = None):
        self.status_code = status_code
        self.text = text
        self._body = body

    def json(self):
        # The real A2A reply carries the durable Task; callers read the task id off it to
        # address the turn-lifecycle events they publish. An older fake without a body
        # answers None, which is exactly the "couldn't read it" path.
        if self._body is None:
            raise ValueError("no body")
        return self._body


class _FakeClient:
    """Captures the POST and returns a canned response (stubs httpx.AsyncClient)."""

    captured: dict = {}

    def __init__(self, response, raise_exc=None, **_kw):
        self._response = response
        self._raise = raise_exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def post(self, url, headers=None, json=None):
        _FakeClient.captured = {"url": url, "headers": headers, "json": json}
        if self._raise:
            raise self._raise
        return self._response


def _manager(tmp_path: Path, **kw) -> BackgroundManager:
    return BackgroundManager(
        agent_name="a",
        invoke_url="http://127.0.0.1:7870",
        store=_store(tmp_path),
        api_key="k",
        bearer_token="b",
        **kw,
    )


async def _drain_fire_tasks(mgr: BackgroundManager) -> None:
    """Let the detached fire task run to completion."""
    for _ in range(50):
        if not mgr._fire_tasks:
            return
        await asyncio.sleep(0.01)


class TestManager:
    async def test_spawn_returns_immediately_and_registers(self, tmp_path, monkeypatch):
        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))
        mgr = _manager(tmp_path)
        jid = await mgr.spawn(
            origin_session="s1",
            subagent_type="researcher",
            description="research X",
            prompt="do the thing",
        )
        # registered as running immediately (terminal hook would settle it later)
        assert mgr.store.get(jid).status == "running"
        await _drain_fire_tasks(mgr)
        # a 200 must NOT mark it failed — the (here absent) terminal hook owns completion
        assert mgr.store.get(jid).status == "running"

    @pytest.mark.parametrize("incognito", [True, False])
    async def test_fire_posts_a2a_shape(self, tmp_path, monkeypatch, incognito):
        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))
        mgr = _manager(tmp_path)
        jid = await mgr.spawn(
            origin_session="s1",
            subagent_type="researcher",
            description="d",
            prompt="p",
            origin_incognito=incognito,
        )
        await _drain_fire_tasks(mgr)
        cap = _FakeClient.captured
        assert cap["url"] == "http://127.0.0.1:7870/a2a"
        assert cap["headers"]["A2A-Version"] == "1.0"
        assert cap["headers"]["Authorization"] == "Bearer b"
        body = cap["json"]
        assert body["method"] == "SendMessage"
        msg = body["params"]["message"]
        assert msg["role"] == "ROLE_USER"
        assert msg["contextId"] == f"background:{jid}"
        assert msg["metadata"]["origin"] == "background"
        assert msg["metadata"]["trigger"] == jid
        assert msg["metadata"].get("incognito", False) is incognito
        # A registry subagent's detached run carries its tool ALLOWLIST (#1639) —
        # the chat entry stamps it on the turn's state and SubagentFenceMiddleware
        # enforces it, closing the "role guidance is the only guard" gap.
        from graph.subagents.config import SUBAGENT_REGISTRY

        assert msg["metadata"]["subagent_fence"] == list(SUBAGENT_REGISTRY["researcher"].tools)

    async def test_fire_carries_no_fence_for_unknown_types(self, tmp_path, monkeypatch):
        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))
        mgr = _manager(tmp_path)
        await mgr.spawn(
            origin_session="s1",
            subagent_type="totally-custom-role",
            description="d",
            prompt="p",
        )
        await _drain_fire_tasks(mgr)
        assert "subagent_fence" not in _FakeClient.captured["json"]["params"]["message"]["metadata"]

    async def test_spawn_publishes_started_event(self, tmp_path, monkeypatch):
        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))
        events: list = []
        mgr = _manager(tmp_path, event_publish=lambda topic, data: events.append((topic, data)))
        jid = await mgr.spawn(
            origin_session="s1",
            subagent_type="researcher",
            description="dig",
            prompt="p",
        )
        await _drain_fire_tasks(mgr)
        started = [d for (t, d) in events if t == "background.started"]
        assert len(started) == 1
        assert started[0]["job_id"] == jid
        assert started[0]["origin_session"] == "s1"
        assert started[0]["description"] == "dig"

    async def test_http_error_marks_failed(self, tmp_path, monkeypatch):
        import httpx

        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: _FakeClient(_FakeResponse(500, "boom")),
        )
        mgr = _manager(tmp_path)
        jid = await mgr.spawn(
            origin_session="s1",
            subagent_type="researcher",
            description="d",
            prompt="p",
        )
        await _drain_fire_tasks(mgr)
        assert mgr.store.get(jid).status == "failed"

    async def test_network_exception_marks_failed(self, tmp_path, monkeypatch):
        import httpx

        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: _FakeClient(None, raise_exc=RuntimeError("conn refused")),
        )
        mgr = _manager(tmp_path)
        jid = await mgr.spawn(
            origin_session="s1",
            subagent_type="researcher",
            description="d",
            prompt="p",
        )
        await _drain_fire_tasks(mgr)
        assert mgr.store.get(jid).status == "failed"

    @pytest.mark.parametrize("exc_name", ["ReadTimeout", "ReadError", "RemoteProtocolError"])
    async def test_send_error_after_handover_lets_the_turn_settle(self, tmp_path, monkeypatch, exc_name):
        """#5797: the client gave up on a long turn (an empty-message ReadTimeout) after
        our own /a2a had the request. The turn ran on and finished; its terminal hook
        must still be able to settle the job with its real result."""
        import httpx

        exc = getattr(httpx, exc_name)("")
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(None, raise_exc=exc))
        mgr = _manager(tmp_path)
        jid = await mgr.spawn(origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        await _drain_fire_tasks(mgr)
        assert mgr.store.get(jid).status == "running"
        # The turn's own completion (what server/a2a.py's terminal hook does) lands.
        assert mgr.store.mark_complete(jid, "completed", "11 cards made")
        job = mgr.store.get(jid)
        assert (job.status, job.result) == ("completed", "11 cards made")

    async def test_connect_error_marks_failed_with_a_named_cause(self, tmp_path, monkeypatch):
        """A send that never reached the server is a real delivery failure, and an
        exception with an empty message still leaves a cause, not a blank (#5797)."""
        import httpx

        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: _FakeClient(None, raise_exc=httpx.ConnectError(""))
        )
        mgr = _manager(tmp_path)
        jid = await mgr.spawn(origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        await _drain_fire_tasks(mgr)
        job = mgr.store.get(jid)
        assert job.status == "failed"
        assert job.result.startswith("Background turn delivery error: ConnectError(")
        assert job.error == job.result

    async def test_fire_respects_concurrency_cap(self, tmp_path, monkeypatch):
        """A fan-out of background jobs runs at most ``max_concurrency`` turns at once —
        the semaphore gates the self-POST, which holds its slot for the whole turn. Without
        the cap all N would POST concurrently and hammer the gateway."""
        import httpx

        live = {"n": 0, "peak": 0}

        class _SlowClient:
            def __init__(self, **_kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            async def post(self, url, headers=None, json=None):
                live["n"] += 1
                live["peak"] = max(live["peak"], live["n"])
                await asyncio.sleep(0.03)  # stand in for a whole turn running server-side
                live["n"] -= 1
                return _FakeResponse(200)

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _SlowClient(**kw))
        mgr = _manager(tmp_path, max_concurrency=2)
        for i in range(6):
            await mgr.spawn(origin_session="s", subagent_type="researcher", description=f"d{i}", prompt="p")
        # Drain all six fires (longer budget than the default helper — 6 jobs / cap 2).
        for _ in range(400):
            if not mgr._fire_tasks:
                break
            await asyncio.sleep(0.01)
        assert not mgr._fire_tasks, "fires did not all complete"
        assert 1 <= live["peak"] <= 2, f"peak concurrency {live['peak']} should be capped at 2"

    async def test_default_concurrency_from_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("BACKGROUND_MAX_CONCURRENCY", "7")
        assert _manager(tmp_path)._max_concurrency == 7
        monkeypatch.setenv("BACKGROUND_MAX_CONCURRENCY", "bogus")
        assert _manager(tmp_path)._max_concurrency == 3  # default on a bad value


# ── #1767: turn-lifecycle events around the push-resume self-POST ─────────────


def _resume_job(status: str = "completed") -> "BackgroundJob":  # noqa: F821 — imported at call sites
    from background.store import BackgroundJob

    return BackgroundJob(
        id="bg-xyz",
        agent_name="a",
        origin_session="sess-1",
        subagent_type="researcher",
        description="dig the archives",
        prompt="p",
        status=status,
        result="found it",
        notified=False,
        created_at="t1",
        completed_at="t2",
    )


class TestResumeOriginTurnEvents:
    """A push-resume nudge (ADR 0070) holds the connection open for the WHOLE
    origin-session turn; #1767 wraps it in ``turn.started`` / ``turn.finished`` so an
    open console can render its typing indicator during that otherwise-invisible turn."""

    async def test_resume_origin_emits_started_then_finished(self, tmp_path, monkeypatch):
        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))
        events: list = []
        mgr = _manager(tmp_path, event_publish=lambda topic, data: events.append((topic, data)))

        ok = await mgr.resume_origin(_resume_job())

        assert ok is True
        turn_events = [(t, d) for (t, d) in events if t.startswith("turn.")]
        assert [t for (t, _) in turn_events] == ["turn.started", "turn.finished"]
        for _t, d in turn_events:
            assert d["session_id"] == "sess-1"
            assert d["origin"] == "background-resume"
            assert d["trigger"] == "bg-xyz"
        # turn.finished carries the outcome so the console clears an accurate state.
        assert turn_events[-1][1]["ok"] is True

    async def test_resume_origin_addresses_its_finish_with_the_task_id(self, tmp_path, monkeypatch):
        """``turn.finished`` must say WHICH turn ended (#3446). Two nudges can be in flight
        on one session — the A2A server serializes them, but the second's control frame
        reaches the console while the first still runs — so an un-addressed finish made the
        console drop the LIVE turn's control, and with it a queued interjection."""
        import httpx

        body = {"jsonrpc": "2.0", "id": "1", "result": {"id": "task-42", "contextId": "sess-1"}}
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200, body=body)))
        events: list = []
        mgr = _manager(tmp_path, event_publish=lambda topic, data: events.append((topic, data)))

        assert await mgr.resume_origin(_resume_job()) is True

        finished = next(d for (t, d) in events if t == "turn.finished")
        assert finished["task_id"] == "task-42"
        # `turn.started` is published BEFORE the task exists, so it carries no id.
        started = next(d for (t, d) in events if t == "turn.started")
        assert "task_id" not in started

    async def test_resume_origin_finish_omits_an_unreadable_task_id(self, tmp_path, monkeypatch):
        """An unreadable body must not break the fire: the finish degrades to the old
        un-addressed form, which the console resolves with its own in-flight count."""
        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))
        events: list = []
        mgr = _manager(tmp_path, event_publish=lambda topic, data: events.append((topic, data)))

        assert await mgr.resume_origin(_resume_job()) is True
        assert "task_id" not in next(d for (t, d) in events if t == "turn.finished")

    async def test_resume_origin_finishes_even_on_delivery_failure(self, tmp_path, monkeypatch):
        """A failed nudge must still emit ``turn.finished`` — a hanging ``turn.started``
        would spin the console's indicator forever."""
        import httpx

        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: _FakeClient(None, raise_exc=RuntimeError("conn refused")),
        )
        events: list = []
        mgr = _manager(tmp_path, event_publish=lambda topic, data: events.append((topic, data)))

        ok = await mgr.resume_origin(_resume_job(status="failed"))

        assert ok is False  # push-resume is best-effort; the report still drains next turn
        topics = [t for (t, _) in events if t.startswith("turn.")]
        assert topics == ["turn.started", "turn.finished"]
        finished = next(d for (t, d) in events if t == "turn.finished")
        assert finished["ok"] is False


# ── #3110: attendance snapshot stamped onto the push-resume nudge ────────────


class TestResumeAttendance:
    """The push-resume nudge snapshots live operator attendance for its origin session
    ONCE, at resume time, and stamps the decision (``attended``) into the turn metadata so
    the server-side HITL path is deterministic (#3110). An attended report delivery may then
    park for ask_human / request_user_input; an unattended one keeps the autonomous
    auto-answer. Singleton and coalesced-batch resume read the SAME origin session through
    ``_session_attended``, so they can never disagree."""

    def _recorder(self, mgr) -> list:
        sends: list[dict] = []

        async def _fake_send(*, context_id, text, metadata):
            sends.append({"context_id": context_id, "metadata": metadata})

        mgr._send_a2a_message = _fake_send
        return sends

    async def test_singleton_stamps_attended_true_when_operator_present(self, tmp_path):
        mgr = _manager(tmp_path, attended_check=lambda s: s == "sess-1")
        sends = self._recorder(mgr)
        assert await mgr.resume_origin(_resume_job()) is True  # origin_session == "sess-1"
        assert sends[0]["metadata"]["attended"] is True

    async def test_singleton_stamps_attended_false_when_unattended(self, tmp_path):
        mgr = _manager(tmp_path, attended_check=lambda _s: False)
        sends = self._recorder(mgr)
        assert await mgr.resume_origin(_resume_job()) is True
        assert sends[0]["metadata"]["attended"] is False

    async def test_batch_stamps_the_same_decision_as_singleton(self, tmp_path):
        # r4 — one origin session, one decision, whichever resume shape delivers it.
        attended_sessions = {"sess-1"}
        mgr = _manager(tmp_path, batch_join_timeout_s=1000, attended_check=lambda s: s in attended_sessions)
        sends = self._recorder(mgr)
        # a singleton nudge into sess-1
        await mgr.resume_origin(_resume_job())
        # a coalesced batch on the SAME origin session
        a = mgr.store.create(
            agent_name="a",
            origin_session="sess-1",
            subagent_type="researcher",
            description="a",
            prompt="p",
            batch_id="batch-Z",
        )
        b = mgr.store.create(
            agent_name="a",
            origin_session="sess-1",
            subagent_type="researcher",
            description="b",
            prompt="p",
            batch_id="batch-Z",
        )
        mgr.store.mark_complete(a, "completed", "ra")
        assert await mgr.resume_for_terminal(mgr.store.get(a)) is None  # holds for the sibling
        mgr.store.mark_complete(b, "completed", "rb")
        assert await mgr.resume_for_terminal(mgr.store.get(b)) is True  # last member fires
        assert [s["metadata"]["attended"] for s in sends] == [True, True]  # same decision
        assert sends[1]["metadata"]["background_batch_id"] == "batch-Z"

    async def test_session_attended_fails_closed_on_check_error(self, tmp_path):
        def _boom(_s):
            raise RuntimeError("presence probe down")

        mgr = _manager(tmp_path, attended_check=_boom)
        assert mgr._session_attended("sess-1") is False  # ambiguity → unattended

    async def test_session_attended_falls_back_to_server_registry(self, tmp_path):
        # With no injected check the manager reads the server-side registry lazily, and an
        # unknown session is unattended (fail-closed). Registering it flips the decision.
        # (Import the submodule via importlib — the re-exported ``chat`` function shadows
        # the ``server.chat`` attribute in server/__init__.py.)
        import importlib

        turn_control = importlib.import_module("server.turn_control")

        turn_control._ATTENDED_SESSIONS.clear()
        mgr = _manager(
            tmp_path
        )  # attended_check=None → lazy server.chat.is_session_attended (owned by server.turn_control)
        assert mgr._session_attended("sess-live") is False
        assert turn_control.mark_session_attended("sess-live") is True
        try:
            assert mgr._session_attended("sess-live") is True
        finally:
            turn_control.release_session_attended("sess-live")
        assert mgr._session_attended("sess-live") is False  # released → unattended again


# ── #1766: fan-out batch-join (coalesce N completions into one push-resume) ──


class TestBatchJoin:
    """A fan-out of background jobs sharing one ``batch_id`` push-resumes ONCE — held
    until the last member settles — instead of N drip-fed briefing turns (#1766)."""

    def _member(self, mgr, batch_id, origin="s1", desc="d"):
        return mgr.store.create(
            agent_name="a",
            origin_session=origin,
            subagent_type="researcher",
            description=desc,
            prompt="p",
            batch_id=batch_id,
        )

    def _patch_send(self, mgr) -> list:
        """Replace the network self-A2A send with an in-memory recorder (no network)."""
        sends: list[dict] = []

        async def _fake_send(*, context_id, text, metadata):
            sends.append({"context_id": context_id, "text": text, "metadata": metadata})

        mgr._send_a2a_message = _fake_send
        return sends

    async def _settle(self, mgr, job_id, status="completed", result="r"):
        """Mirror the server flow: mark the row terminal, then route the fresh row through
        the batch-aware terminal delivery."""
        mgr.store.mark_complete(job_id, status, result)
        return await mgr.resume_for_terminal(mgr.store.get(job_id))

    async def test_batch_of_three_fires_exactly_one_join(self, tmp_path):
        mgr = _manager(tmp_path, batch_join_timeout_s=1000)
        sends = self._patch_send(mgr)
        a = self._member(mgr, "batch-A", desc="topic a")
        b = self._member(mgr, "batch-A", desc="topic b")
        c = self._member(mgr, "batch-A", desc="topic c")
        # the first two settles HOLD — nothing delivered, not a failure
        assert await self._settle(mgr, a) is None
        assert await self._settle(mgr, b) is None
        assert sends == []
        # the last member fires ONE coalesced batch nudge for the whole fan-out
        assert await self._settle(mgr, c) is True
        assert len(sends) == 1
        nudge = sends[0]
        assert nudge["context_id"] == "s1"
        assert nudge["metadata"]["background_batch_id"] == "batch-A"
        assert nudge["metadata"]["origin"] == "background-resume"
        assert "synthesize ONE briefing" in nudge["text"]
        assert "all 3 background jobs" in nudge["text"]

    async def test_already_joined_batch_never_double_fires(self, tmp_path):
        mgr = _manager(tmp_path, batch_join_timeout_s=1000)
        sends = self._patch_send(mgr)
        a = self._member(mgr, "batch-A")
        b = self._member(mgr, "batch-A")
        assert await self._settle(mgr, a) is None
        assert await self._settle(mgr, b) is True  # last → fires exactly once
        assert len(sends) == 1
        # a redundant delivery for an already-joined batch delivers nothing (no double-fire)
        assert await mgr.resume_for_terminal(mgr.store.get(b)) is None
        assert len(sends) == 1

    async def test_singleton_none_batch_uses_resume_origin(self, tmp_path):
        mgr = _manager(tmp_path, batch_join_timeout_s=1000)
        sends = self._patch_send(mgr)
        jid = mgr.store.create(  # batch_id defaults to None → singleton
            agent_name="a", origin_session="s1", subagent_type="researcher", description="lone", prompt="p"
        )
        assert await self._settle(mgr, jid) is True
        assert len(sends) == 1
        # single-job text + single-job metadata (no batch key) — the UNCHANGED path
        assert "background job bg-" in sends[0]["text"]
        assert "background_batch_id" not in sends[0]["metadata"]
        assert sends[0]["metadata"]["background_job_id"] == jid

    async def test_batch_of_one_is_a_singleton(self, tmp_path):
        mgr = _manager(tmp_path, batch_join_timeout_s=1000)
        sends = self._patch_send(mgr)
        jid = self._member(mgr, "batch-solo")
        assert await self._settle(mgr, jid) is True  # batch_size 1 → singleton path
        assert len(sends) == 1
        assert "background_batch_id" not in sends[0]["metadata"]

    async def test_failed_member_counts_as_settled_and_in_summary(self, tmp_path):
        mgr = _manager(tmp_path, batch_join_timeout_s=1000)
        sends = self._patch_send(mgr)
        a = self._member(mgr, "batch-A")
        b = self._member(mgr, "batch-A")
        assert await self._settle(mgr, a, status="failed", result="boom") is None
        assert await self._settle(mgr, b, status="completed", result="ok") is True
        assert len(sends) == 1
        text = sends[0]["text"]
        assert "completed 1" in text and "failed 1" in text
        assert "all 2 background jobs" in text

    async def test_straggler_timeout_forces_partial_join(self, tmp_path):
        mgr = _manager(tmp_path, batch_join_timeout_s=0.05)  # tiny straggler window
        sends = self._patch_send(mgr)
        a = self._member(mgr, "batch-A")
        b = self._member(mgr, "batch-A")  # left running — the straggler
        assert await self._settle(mgr, a) is None  # holds + arms the timeout
        assert sends == []
        for _ in range(200):  # let the straggler timeout fire the partial join
            if sends:
                break
            await asyncio.sleep(0.01)
        assert len(sends) == 1
        text = sends[0]["text"]
        assert "1 of 2 background jobs" in text
        assert "still running" in text
        assert "batch-A" in mgr._joined_batches
        # the hung member finishing later must NOT fire a second nudge
        assert await self._settle(mgr, b) is None
        assert len(sends) == 1


# ── Phase 2: autonomous idle-wake (server/a2a.py) ────────────────────────────


class TestPhase2Wake:
    def _job(self, status="completed"):
        from background.store import BackgroundJob

        return BackgroundJob(
            id="bg-abc",
            agent_name="a",
            origin_session="sess-X",
            subagent_type="strategist",
            description="audit fleet",
            prompt="p",
            status=status,
            result="Tuned buy_buffer to 30k.",
            notified=False,
            created_at="t1",
            completed_at="t2",
        )

    def test_wake_enabled_default_and_optout(self, monkeypatch):
        from server.a2a import _background_wake_enabled

        monkeypatch.delenv("BACKGROUND_WAKE", raising=False)
        assert _background_wake_enabled() is True
        monkeypatch.setenv("BACKGROUND_WAKE", "0")
        assert _background_wake_enabled() is False
        monkeypatch.setenv("BACKGROUND_WAKE", "1")
        assert _background_wake_enabled() is True

    def test_wake_text_includes_job_and_result(self):
        from server.a2a import _background_wake_text

        t = _background_wake_text(self._job("completed"))
        assert "audit fleet" in t and "strategist" in t
        assert "finished" in t and "sess-X" in t
        assert "Tuned buy_buffer" in t

    def test_wake_text_failed_verb(self):
        from server.a2a import _background_wake_text

        assert "failed" in _background_wake_text(self._job("failed"))

    async def test_wake_adds_now_inbox_item(self, monkeypatch):
        import operator_api.console_handlers as ch
        import server.a2a as a2a
        from runtime.state import STATE

        monkeypatch.setattr(STATE, "inbox_store", object(), raising=False)
        captured: dict = {}

        async def fake_add(payload):
            captured.update(payload)
            return {"ok": True, "fired": True}

        monkeypatch.setattr(ch, "_operator_inbox_add", fake_add)
        fired = await a2a._background_wake(self._job())
        assert fired is True
        assert captured["priority"] == "now"
        assert captured["source"] == "background"
        assert captured["dedup_key"] == "background-wake:bg-abc"
        assert "audit fleet" in captured["text"]

    async def test_wake_noop_without_inbox(self, monkeypatch):
        import server.a2a as a2a
        from runtime.state import STATE

        monkeypatch.setattr(STATE, "inbox_store", None, raising=False)
        assert await a2a._background_wake(self._job()) is False


def test_task_tool_constrains_subagent_type_to_enum():
    """The `task` tool's subagent_type must render as a JSON-schema enum of the live
    registry (ADR 0050 follow-up) so the model can't pass a name that doesn't exist."""
    from graph.agent import _build_task_tools
    from graph.config import LangGraphConfig
    from graph.subagents.config import SUBAGENT_REGISTRY

    tools = _build_task_tools(LangGraphConfig(), [])
    task = next(t for t in tools if t.name == "task")
    st = task.args_schema.model_json_schema()["properties"]["subagent_type"]
    assert st.get("enum") == list(SUBAGENT_REGISTRY.keys())
    assert "run_in_background" in task.args_schema.model_json_schema()["properties"]


def test_fired_prompt_includes_task_and_prompt():
    out = _build_fired_prompt("researcher", "research ships", "find all ship types")
    assert "research ships" in out
    assert "find all ship types" in out
    assert "background" in out.lower()


# ── Phase 4 / realtime: a2a_task_id, cancel, progress hook (ADR 0051) ─────────


class TestStorePhase4:
    def test_set_a2a_task_id_only_fills_blank(self, tmp_path):
        s = _store(tmp_path)
        jid = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        assert s.get(jid).a2a_task_id == ""
        s.set_a2a_task_id(jid, "task-1")
        assert s.get(jid).a2a_task_id == "task-1"
        s.set_a2a_task_id(jid, "task-2")  # must not clobber
        assert s.get(jid).a2a_task_id == "task-1"

    def test_canceled_is_terminal_and_drains(self, tmp_path):
        s = _store(tmp_path)
        jid = s.create(agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p")
        assert s.mark_complete(jid, "canceled", "stopped") is True
        assert s.get(jid).status == "canceled"
        assert [j.status for j in s.drain_pending("s1")] == ["canceled"]


class TestManagerCancel:
    async def test_cancel_posts_canceltask_and_settles(self, tmp_path, monkeypatch):
        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))
        mgr = _manager(tmp_path)
        jid = mgr.store.create(
            agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p"
        )
        mgr.store.set_a2a_task_id(jid, "task-xyz")
        res = await mgr.cancel(jid)
        assert res["ok"] is True and res["status"] == "canceled"
        cap = _FakeClient.captured
        assert cap["json"]["method"] == "CancelTask"
        assert cap["json"]["params"]["id"] == "task-xyz"
        assert mgr.store.get(jid).status == "canceled"

    async def test_cancel_without_task_id_marks_canceled(self, tmp_path):
        mgr = _manager(tmp_path)
        jid = mgr.store.create(
            agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p"
        )
        res = await mgr.cancel(jid)  # no a2a_task_id captured yet
        assert res["status"] == "canceled"
        assert mgr.store.get(jid).status == "canceled"

    async def test_cancel_noop_on_terminal_job(self, tmp_path):
        mgr = _manager(tmp_path)
        jid = mgr.store.create(
            agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p"
        )
        mgr.store.mark_complete(jid, "completed", "done")
        res = await mgr.cancel(jid)
        assert res["ok"] is False and res["status"] == "completed"


class TestProgressHook:
    def test_turn_started_records_task_id_no_publish(self, tmp_path, monkeypatch):
        import server.a2a as a2a
        from runtime.state import STATE

        mgr = _manager(tmp_path)
        jid = mgr.store.create(
            agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p"
        )
        monkeypatch.setattr(STATE, "background_mgr", mgr, raising=False)
        published: list = []
        monkeypatch.setattr(a2a._event_bus, "publish", lambda t, d=None: published.append((t, d)))
        a2a._a2a_progress(f"background:{jid}", "task-42", {"phase": "turn_started"})
        assert mgr.store.get(jid).a2a_task_id == "task-42"
        assert published == []  # turn_started records, doesn't publish

    def test_tool_frame_publishes_progress(self, tmp_path, monkeypatch):
        import server.a2a as a2a
        from runtime.state import STATE

        mgr = _manager(tmp_path)
        jid = mgr.store.create(
            agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p"
        )
        monkeypatch.setattr(STATE, "background_mgr", mgr, raising=False)
        published: list = []
        monkeypatch.setattr(a2a._event_bus, "publish", lambda t, d=None, **kw: published.append((t, d, kw)))
        a2a._a2a_progress(f"background:{jid}", "task-42", {"phase": "tool_start", "id": "tc1", "name": "web_search"})
        assert len(published) == 1
        topic, data, kwargs = published[0]
        assert topic == "background.progress"
        assert data["job_id"] == jid and data["tool"] == "web_search" and data["phase"] == "tool_start"
        # #2692 — live-only, same as chat.progress: a busy job's own tool chatter must
        # not crowd background.completed out of the shared replay ring.
        assert kwargs.get("retain") is False

    def test_non_background_context_ignored(self, monkeypatch):
        """An OPERATOR-driven chat turn publishes nothing: the browser is streaming that
        turn itself, so republishing would render every tool card twice (#2361)."""
        import server.a2a as a2a

        published: list = []
        monkeypatch.setattr(a2a._event_bus, "publish", lambda t, d=None, **kw: published.append((t, d)))
        a2a._a2a_progress("some-chat-session", "task-1", {"phase": "tool_start", "name": "x"})
        assert published == []
        # …and explicitly so for a turn the operator started over plain A2A.
        a2a._a2a_progress("chat-1", "task-1", {"phase": "text", "text": "hi", "origin": "a2a"})
        assert published == []


class TestChatProgress:
    """#2361 — a SERVER-FIRED turn (scheduler / watch / background push-resume) self-POSTs
    into a chat session and the server holds its A2A stream, so the browser sees nothing
    for the whole turn. Its frames are republished on the bus as ``chat.progress``."""

    @staticmethod
    def _capture(monkeypatch):
        import server.a2a as a2a

        published: list = []
        monkeypatch.setattr(a2a._event_bus, "publish", lambda t, d=None, **kw: published.append((t, d, kw)))
        return a2a, published

    def test_server_fired_text_frame_is_republished(self, monkeypatch):
        a2a, published = self._capture(monkeypatch)
        a2a._a2a_progress("chat-7", "task-9", {"phase": "text", "text": "Ball secured.", "origin": "scheduler"})
        assert len(published) == 1
        topic, data, kw = published[0]
        assert topic == "chat.progress"
        assert data == {"session_id": "chat-7", "task_id": "task-9", "phase": "text", "text": "Ball secured."}

    def test_server_fired_tool_frame_is_republished(self, monkeypatch):
        a2a, published = self._capture(monkeypatch)
        a2a._a2a_progress(
            "chat-7",
            "task-9",
            {"phase": "tool_start", "id": "tc1", "name": "roll_block", "origin": "watch"},
        )
        topic, data, _ = published[0]
        assert topic == "chat.progress"
        assert data["tool"] == "roll_block" and data["tool_call_id"] == "tc1"

    def test_server_fired_room_reply_is_republished_whole(self, monkeypatch):
        a2a, published = self._capture(monkeypatch)
        answer = "delegate words " * 300
        a2a._a2a_progress(
            "chat-7",
            "task-9",
            {
                "phase": "room_reply",
                "id": "bg-1",
                "author": "proto",
                "from": "assistant",
                "text": answer,
                "ok": True,
                "origin": "background-resume",
            },
        )
        topic, data, kw = published[0]
        assert topic == "chat.progress"
        assert data == {
            "session_id": "chat-7",
            "task_id": "task-9",
            "phase": "room_reply",
            "message_id": "bg-1",
            "author": "proto",
            "from": "assistant",
            "text": answer,
            "ok": True,
        }
        assert kw == {"retain": False}

    def test_an_addressed_exchange_is_not_republished_as_a_preview_bubble(self, monkeypatch):
        """#3449 F — the server-turn PREVIEW has no room-v1 decoder, so it cannot tell a
        participant's bubble from the turn's answer. It is safe today only because the
        mention exchange frames carry no `id`: `message_id` comes out empty and
        `parseProgress` drops the frame, leaving `chat.resumed` to render the answer once.

        Pinned deliberately. #3447 gave the ASK branch a content-hash id fallback; giving
        this branch one would make a scheduled or watch-fired `@name` turn draw the
        participant's bubble AND the final answer — #3449 again, on the one path with no
        `in_answer` decoder. Whoever wants that must teach the preview about `in_answer`
        first, and will land here.
        """
        a2a, published = self._capture(monkeypatch)
        a2a._a2a_progress(
            "chat-7",
            "task-9",
            {
                "phase": "room_reply",
                "author": "protoEngineer",
                "from": "operator",
                "text": "The bundled Artifact plugin is 0.17.0.",
                "ok": True,
                "in_answer": True,
                "catchup": 0,
                "truncated": False,
                "origin": "scheduler",
            },
        )
        _, data, _ = published[0]
        assert data["message_id"] == "", "no id is synthesised for an authored frame"
        assert "in_answer" not in data, "the preview has no decoder for the claim"

    def test_the_rooms_own_note_is_not_republished_to_the_preview(self, monkeypatch):
        """The note frame (#3449) has neither author nor `addressed_to`, so it falls into
        the existing drop. Same reasoning as above: the preview renders the whole answer
        from `chat.resumed`, and a note republished beside it would be prose twice."""
        a2a, published = self._capture(monkeypatch)
        a2a._a2a_progress(
            "chat-7",
            "task-9",
            {"phase": "room_reply", "note": True, "from": "room", "text": "_clipped._", "ok": True, "origin": "watch"},
        )
        assert published == []

    def test_a_delegation_made_during_a_server_turn_republishes_its_ask(self, monkeypatch):
        """The lead answering background reports by delegating again: the ask (no author)
        used to be dropped here, so that delegation had no row in the open chat."""
        a2a, published = self._capture(monkeypatch)
        a2a._a2a_progress(
            "chat-7",
            "task-9",
            {
                "phase": "room_reply",
                "addressed_to": "sonnet",
                "text": "the whole brief",
                "summary": "Land PR #13",
                "background": True,
                "job_id": "bg-4109c71161eb",
                "ok": True,
                "origin": "background-resume",
            },
        )
        assert len(published) == 1, "one frame in, one chat.progress out"
        _, data, kw = published[0]
        assert data == {
            "session_id": "chat-7",
            "task_id": "task-9",
            "phase": "room_reply",
            "message_id": "ask-bg-4109c71161eb",  # the job id dedupes the live copy
            "addressed_to": "sonnet",
            "text": "the whole brief",
            "ok": True,
            "summary": "Land PR #13",
            "background": True,
            "job_id": "bg-4109c71161eb",
        }
        assert kw == {"retain": False}

    def test_each_delegation_gets_its_own_id_even_when_two_asks_are_identical(self, monkeypatch):
        """The client dedupes rows by this id, so two identical asks — same target, same
        words — must not collapse into one. The emitter's run id is what separates them."""
        a2a, published = self._capture(monkeypatch)
        frame = {"phase": "room_reply", "addressed_to": "proto", "text": "look", "ok": True, "origin": "scheduler"}
        a2a._a2a_progress("chat-7", "task-9", {**frame, "id": "run-1"})
        a2a._a2a_progress("chat-7", "task-9", {**frame, "id": "run-2"})
        assert [d["message_id"] for _, d, _ in published] == ["ask-run-1", "ask-run-2"]

    def test_an_ask_from_an_emitter_with_no_id_still_gets_one(self, monkeypatch):
        """A pre-#3447 emitter sends no id: fall back to the ask's content, which at least
        dedupes the live bus copy of THAT ask."""
        a2a, published = self._capture(monkeypatch)
        frame = {"phase": "room_reply", "addressed_to": "proto", "text": "look", "ok": True, "origin": "scheduler"}
        a2a._a2a_progress("chat-7", "task-9", dict(frame))
        a2a._a2a_progress("chat-7", "task-9", dict(frame))
        ids = [d["message_id"] for _, d, _ in published]
        assert ids[0] == ids[1] and ids[0].startswith("ask-") and len(ids[0]) == len("ask-") + 12

    def test_published_unretained(self, monkeypatch):
        """Live-only: the 128-event replay ring must not fill with one turn's progress,
        and a reconnecting tab must not render frames from a turn that already ended."""
        a2a, published = self._capture(monkeypatch)
        a2a._a2a_progress("chat-7", "task-9", {"phase": "text", "text": "x", "origin": "scheduler"})
        assert published[0][2] == {"retain": False}

    def test_every_autonomous_origin_is_covered(self, monkeypatch):
        """The gate is the shared autonomy set — a new server-fired origin gets live
        progress for free rather than silently staying invisible."""
        from server.chat import _AUTONOMOUS_ORIGINS

        for origin in _AUTONOMOUS_ORIGINS:
            a2a, published = self._capture(monkeypatch)
            a2a._a2a_progress("chat-7", "t", {"phase": "text", "text": "x", "origin": origin})
            assert len(published) == 1, f"{origin} produced no chat.progress"

    def test_empty_text_is_not_published(self, monkeypatch):
        a2a, published = self._capture(monkeypatch)
        a2a._a2a_progress("chat-7", "t", {"phase": "text", "text": "", "origin": "scheduler"})
        assert published == []

    def test_unknown_phase_is_not_published(self, monkeypatch):
        """Reasoning / anything new must not leak a malformed frame."""
        a2a, published = self._capture(monkeypatch)
        a2a._a2a_progress("chat-7", "t", {"phase": "reasoning", "text": "hmm", "origin": "scheduler"})
        assert published == []

    def test_turn_started_publishes_control_payload_for_attended_server_turn(self, monkeypatch):
        import importlib

        turn_control = importlib.import_module("server.turn_control")
        turn_control._LIVE_SERVER_TURNS.clear()
        turn_control._ATTENDED_SESSIONS.clear()
        turn_control.mark_session_attended("chat-7")
        try:
            a2a, published = self._capture(monkeypatch)
            a2a._a2a_progress(
                "chat-7",
                "t",
                {"phase": "turn_started", "origin": "scheduler", "trigger": "job-1"},
            )
            assert published == [
                (
                    "chat.progress",
                    {
                        "session_id": "chat-7",
                        "task_id": "t",
                        "phase": "turn_started",
                        "control": {
                            "session_id": "chat-7",
                            "task_id": "t",
                            "origin": "scheduler",
                            "trigger": "job-1",
                            "controllable": True,
                            "operator_controllable": True,
                        },
                    },
                    {"retain": False},
                )
            ]
        finally:
            turn_control._LIVE_SERVER_TURNS.clear()
            turn_control._ATTENDED_SESSIONS.clear()

    def test_consumed_interjection_is_republished_with_its_control(self, monkeypatch):
        """The steer-consumed boundary is the console's only acknowledgement that an
        interjection into a server-fired turn reached the agent (the turn's own stream is
        held by the server). It must ride chat.progress with the operator's exact words and
        the live control contract, unretained like every other progress frame."""
        import importlib

        turn_control = importlib.import_module("server.turn_control")
        turn_control._LIVE_SERVER_TURNS.clear()
        turn_control._ATTENDED_SESSIONS.clear()
        turn_control.mark_session_attended("chat-7")
        try:
            a2a, published = self._capture(monkeypatch)
            a2a._a2a_progress(
                "chat-7",
                "t",
                {"phase": "turn_started", "origin": "background-resume", "trigger": "bg-1"},
            )
            published.clear()
            words = "yes 2024 as proposed " * 200  # the operator's text travels whole
            a2a._a2a_progress(
                "chat-7",
                "t",
                {
                    "phase": "steer_consumed",
                    "items": [{"id": "msg-1", "text": words}, {"id": "", "text": "no id"}, "junk"],
                    "origin": "background-resume",
                },
            )
            # The consumed steer first carries the session's change feed (ADR 0130 S2,
            # every origin) and then mirrors as chat.progress for the held server stream.
            assert [t for t, _d, _kw in published] == ["session.changed", "chat.progress"]
            assert published[0][1]["reason"] == "steer_consumed"
            topic, data, kw = published[1]
            assert topic == "chat.progress"
            assert kw == {"retain": False}
            assert data["phase"] == "steer_consumed"
            assert data["items"] == [{"id": "msg-1", "text": words}]
            assert data["control"]["task_id"] == "t" and data["control"]["operator_controllable"] is True
        finally:
            turn_control._LIVE_SERVER_TURNS.clear()
            turn_control._ATTENDED_SESSIONS.clear()

    def test_consumed_marker_without_usable_items_is_not_published(self, monkeypatch):
        a2a, published = self._capture(monkeypatch)
        a2a._a2a_progress("chat-7", "t", {"phase": "steer_consumed", "items": [{"id": "x"}], "origin": "scheduler"})
        # The session feed still carries the consumed-steer boundary (ADR 0130 S2), but
        # with no usable items there is no chat.progress mirror to republish.
        assert [t for t, _d, _kw in published] == ["session.changed"]

    def test_operator_turn_consumed_marker_is_not_republished(self, monkeypatch):
        """A browser-owned turn already carries the marker inline on its own stream —
        republishing it as chat.progress would settle the same interjection twice. The
        session feed still announces the consumed steer so OTHER devices resettle their
        queued bubbles (ADR 0130 S2: every origin)."""
        a2a, published = self._capture(monkeypatch)
        a2a._a2a_progress(
            "chat-7",
            "t",
            {"phase": "steer_consumed", "items": [{"id": "m", "text": "hi"}], "origin": "operator"},
        )
        assert [t for t, _d, _kw in published] == ["session.changed"]

    def test_long_tool_output_is_previewed(self, monkeypatch):
        a2a, published = self._capture(monkeypatch)
        a2a._a2a_progress(
            "chat-7",
            "t",
            {"phase": "tool_end", "id": "tc1", "name": "read", "output": "z" * 5000, "origin": "scheduler"},
        )
        out = published[0][1]["output"]
        assert len(out) < 5000 and out.endswith("…")

    def test_background_context_still_takes_the_job_path(self, tmp_path, monkeypatch):
        """A background:* context is a JOB card, not a chat session — it must keep
        publishing background.progress and must not also emit chat.progress."""
        import server.a2a as a2a
        from runtime.state import STATE

        mgr = _manager(tmp_path)
        jid = mgr.store.create(
            agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p"
        )
        monkeypatch.setattr(STATE, "background_mgr", mgr, raising=False)
        published: list = []
        monkeypatch.setattr(a2a._event_bus, "publish", lambda t, d=None, **kw: published.append((t, d)))
        a2a._a2a_progress(
            f"background:{jid}", "t", {"phase": "tool_start", "id": "c", "name": "x", "origin": "background"}
        )
        assert [t for t, _ in published] == ["background.progress"]


class TestHitlTurnEvents:
    """``turn.input_required`` / ``turn.resumed`` publish for EVERY context (#2132):
    a parked turn emits nothing terminal (no ``turn.usage``), so these frames are the
    only bus signal the fleet room's "needs approval" pill ever gets."""

    def test_live_input_required_publishes(self, monkeypatch):
        import server.a2a as a2a

        published: list = []
        monkeypatch.setattr(a2a._event_bus, "publish", lambda t, d=None: published.append((t, d)))
        a2a._a2a_progress("chat-session-1", "task-9", {"phase": "input_required", "prompt": "Approve the merge?"})
        # The park first announces the session's paused transition (ADR 0130 S2) — one
        # `session.changed` naming the parked task — then the HITL bus frame. The
        # transition carries a wall-clock `updated_at`, so match it field-by-field.
        assert [t for t, _ in published] == ["session.changed", "turn.input_required"]
        paused = published[0][1]
        assert (paused["session_id"], paused["status"], paused["live_task_id"]) == (
            "chat-session-1",
            "paused",
            "task-9",
        )
        assert published[1] == (
            "turn.input_required",
            {"task_id": "task-9", "context_id": "chat-session-1", "prompt": "Approve the merge?"},
        )

    def test_input_required_prompt_clipped(self, monkeypatch):
        import server.a2a as a2a

        published: list = []
        monkeypatch.setattr(a2a._event_bus, "publish", lambda t, d=None: published.append((t, d)))
        a2a._a2a_progress("s", "t", {"phase": "input_required", "prompt": "x" * 1000})
        # The paused `session.changed` leads (ADR 0130 S2); the clipped prompt rides the
        # HITL frame that follows it.
        assert [t for t, _ in published] == ["session.changed", "turn.input_required"]
        assert len(published[1][1]["prompt"]) == 300

    def test_background_input_required_publishes_and_skips_job_plumbing(self, monkeypatch):
        import server.a2a as a2a
        from runtime.state import STATE

        monkeypatch.setattr(STATE, "background_mgr", None, raising=False)
        published: list = []
        monkeypatch.setattr(a2a._event_bus, "publish", lambda t, d=None: published.append((t, d)))
        a2a._a2a_progress("background:j1", "t1", {"phase": "input_required", "prompt": "?"})
        # Publishes the pause (even with no background manager) and does NOT fall
        # through into the background.progress tool-frame shape.
        assert [t for t, _ in published] == ["turn.input_required"]

    def test_resumed_turn_started_publishes_turn_resumed(self, monkeypatch):
        import server.a2a as a2a

        published: list = []
        monkeypatch.setattr(a2a._event_bus, "publish", lambda t, d=None: published.append((t, d)))
        a2a._a2a_progress("chat-session-1", "task-9", {"phase": "turn_started", "resumed": True})
        assert published == [("turn.resumed", {"task_id": "task-9", "context_id": "chat-session-1"})]

    def test_fresh_turn_started_stays_silent_for_live_context(self, monkeypatch):
        import server.a2a as a2a

        published: list = []
        monkeypatch.setattr(a2a._event_bus, "publish", lambda t, d=None: published.append((t, d)))
        a2a._a2a_progress("chat-session-1", "task-9", {"phase": "turn_started", "resumed": False})
        assert published == []

    def test_resumed_background_turn_started_still_records_task_id(self, tmp_path, monkeypatch):
        import server.a2a as a2a
        from runtime.state import STATE

        mgr = _manager(tmp_path)
        jid = mgr.store.create(
            agent_name="a", origin_session="s1", subagent_type="researcher", description="d", prompt="p"
        )
        monkeypatch.setattr(STATE, "background_mgr", mgr, raising=False)
        published: list = []
        monkeypatch.setattr(a2a._event_bus, "publish", lambda t, d=None: published.append((t, d)))
        a2a._a2a_progress(f"background:{jid}", "task-42", {"phase": "turn_started", "resumed": True})
        # Both effects: the resume marker publishes AND the job row still gets its handle.
        assert [t for t, _ in published] == ["turn.resumed"]
        assert mgr.store.get(jid).a2a_task_id == "task-42"


# ── drain into the spawning chat turn (server/chat.py) ───────────────────────


class TestDrainIntoChat:
    def test_drain_renders_task_notification(self, tmp_path, monkeypatch):
        from runtime.state import STATE
        from server.chat import _drain_background_messages

        mgr = _manager(tmp_path)
        jid = mgr.store.create(
            agent_name="a",
            origin_session="sess-X",
            subagent_type="researcher",
            description="research ships",
            prompt="p",
        )
        mgr.store.mark_complete(jid, "completed", "Ships: A, B, C")
        monkeypatch.setattr(STATE, "background_mgr", mgr, raising=False)

        msgs = _drain_background_messages("sess-X")
        assert len(msgs) == 1
        body = msgs[0].content
        assert "<task-notification>" in body
        assert jid in body
        assert "research ships" in body
        assert "<status>completed</status>" in body
        assert "Ships: A, B, C" in body
        # exactly-once: a second drain yields nothing
        assert _drain_background_messages("sess-X") == []

    def test_drain_noop_without_manager(self, monkeypatch):
        from runtime.state import STATE
        from server.chat import _drain_background_messages

        monkeypatch.setattr(STATE, "background_mgr", None, raising=False)
        assert _drain_background_messages("any") == []

    def test_drain_truncates_huge_result(self, tmp_path, monkeypatch):
        from runtime.state import STATE
        from server.chat import _BG_RESULT_CAP, _drain_background_messages

        mgr = _manager(tmp_path)
        jid = mgr.store.create(
            agent_name="a",
            origin_session="sess-Y",
            subagent_type="researcher",
            description="d",
            prompt="p",
        )
        mgr.store.mark_complete(jid, "completed", "x" * (_BG_RESULT_CAP + 5000))
        monkeypatch.setattr(STATE, "background_mgr", mgr, raising=False)
        body = _drain_background_messages("sess-Y")[0].content
        assert "truncated to" in body
        assert len(body) < _BG_RESULT_CAP + 2000

    def test_delegate_results_drain_as_authored_room_messages_in_completion_order(self, tmp_path, monkeypatch):
        from runtime.state import STATE
        from server.chat import _drain_background

        mgr = _manager(tmp_path)
        proto = mgr.store.create(
            agent_name="a",
            origin_session="room-1",
            subagent_type="delegate",
            description="delegate → proto",
            prompt="p",
            deterministic=True,
            result_author="proto",
        )
        reviewer = mgr.store.create(
            agent_name="a",
            origin_session="room-1",
            subagent_type="delegate",
            description="delegate → reviewer",
            prompt="p",
            deterministic=True,
            result_author="reviewer",
        )
        # Completion order, deliberately opposite dispatch/create order.
        mgr.store.mark_complete(reviewer, "completed", "reviewed", now=datetime(2026, 1, 1, tzinfo=UTC))
        mgr.store.mark_complete(proto, "completed", "patched", now=datetime(2026, 1, 2, tzinfo=UTC))
        monkeypatch.setattr(STATE, "background_mgr", mgr, raising=False)

        messages, replies = _drain_background("room-1")

        assert [(reply["id"], reply["author"], reply["text"]) for reply in replies] == [
            (reviewer, "reviewer", "reviewed"),
            (proto, "proto", "patched"),
        ]
        assert [message.additional_kwargs["room"]["from"] for message in messages] == [
            "reviewer",
            "proto",
        ]
        assert all("<room-message" in message.content for message in messages)
        assert all("<task-notification>" not in message.content for message in messages)
        assert mgr.store.get(proto).result_author == "proto"

    @pytest.mark.asyncio
    async def test_turn_emits_authored_replies_before_lead_graph_runs(self, tmp_path, monkeypatch):
        import runtime.state as rs
        from server.chat import _run_turn_stream

        mgr = _manager(tmp_path)
        jid = mgr.store.create(
            agent_name="a",
            origin_session="room-2",
            subagent_type="delegate",
            description="delegate → proto",
            prompt="p",
            deterministic=True,
            result_author="proto",
        )
        mgr.store.mark_complete(jid, "completed", "delegate answer")

        class _EmptyGraph:
            async def astream_events(self, graph_input, **kwargs):
                # The authored envelope is already in the graph input when execution
                # begins, so the lead can synthesize against the exact same message.
                room = graph_input["messages"][0]
                assert room.additional_kwargs["room"] == {"from": "proto"}
                assert "delegate answer" in room.content
                if False:
                    yield None

        monkeypatch.setattr(rs.STATE, "background_mgr", mgr, raising=False)
        monkeypatch.setattr(rs.STATE, "graph", _EmptyGraph(), raising=False)
        frames = [frame async for frame in _run_turn_stream("resume", "room-2", {"configurable": {"thread_id": "t"}})]

        assert frames[0] == (
            "room_reply",
            {"id": jid, "author": "proto", "from": "assistant", "text": "delegate answer", "ok": True},
        )
        assert frames[-1] == ("__raw__", "")


# ── the `task` tool captures the spawning session (bd-3v0) ────────────────────
# A chat-originated `task(run_in_background=True)` must stamp the turn's
# session_id as origin_session, or the completion can never drain back to the
# spawning chat (server.chat._drain_background_messages matches origin_session).
# Regression for the contextvar-empty-in-tool-body class — origin_session was
# read from tracing.current_session_id(), which is empty in a tool body; it now
# comes from injected graph state. Drives a REAL graph so a monkeypatch can't
# mask it.


class _ToolFake(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


class _RecordingBG:
    def __init__(self):
        self.seen_origin = "__unset__"
        self.seen_incognito = None
        self.seen_batch_id = "__unset__"

    async def spawn(
        self, *, origin_session, subagent_type, description, prompt, origin_incognito=False, batch_id=None, **_kw
    ):
        self.seen_origin = origin_session
        self.seen_incognito = origin_incognito
        self.seen_batch_id = batch_id
        return "bg-test-1"


@pytest.mark.asyncio
async def test_background_task_stamps_the_turn_session_as_origin(monkeypatch):
    from unittest.mock import patch

    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.memory import MemorySaver

    from graph.config import LangGraphConfig

    task_call = AIMessage(
        id="turn-single-1",  # #1766: the emitting turn's id becomes the job's batch_id
        content="",
        tool_calls=[
            {
                "name": "task",
                "args": {
                    "description": "deep dive",
                    "prompt": "go research",
                    "subagent_type": "researcher",
                    "run_in_background": True,
                },
                "id": "c1",
                "type": "tool_call",
            }
        ],
    )
    fake = _ToolFake(messages=iter([task_call, AIMessage(content="started, carrying on")]))
    bg = _RecordingBG()
    with patch("graph.agent.create_llm", lambda *a, **k: fake):
        from graph.agent import create_agent_graph

        graph = create_agent_graph(
            LangGraphConfig(),
            include_subagents=True,
            background_mgr=bg,
            checkpointer=MemorySaver(),
        )
    await graph.ainvoke(
        {"messages": [HumanMessage("kick off background research")], "session_id": "sess-BG"},
        config={"configurable": {"thread_id": "t1"}},
    )
    assert bg.seen_origin == "sess-BG"
    # A lone task carries the emitting turn's id as its batch_id (#1766) — the store then
    # sees batch_size 1 → the unchanged singleton push-resume.
    assert bg.seen_batch_id == "turn-single-1"


# ── task_batch(run_in_background=True) stamps the session + spawns every spec ──
# The batch background path reads origin_session from injected graph state (same
# contextvar-empty-in-tool-body class as the single task). Drive a REAL graph so a
# monkeypatch can't mask it.


class _RecordingBatchBG:
    def __init__(self):
        self.spawns: list[dict] = []

    async def spawn(
        self, *, origin_session, subagent_type, description, prompt, origin_incognito=False, batch_id=None, **_kw
    ):
        self.spawns.append(
            {
                "origin": origin_session,
                "subagent_type": subagent_type,
                "description": description,
                "batch_id": batch_id,
            }
        )
        return f"bg-{len(self.spawns)}"


@pytest.mark.asyncio
async def test_background_batch_stamps_session_and_spawns_all(monkeypatch):
    from unittest.mock import patch

    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.memory import MemorySaver

    from graph.config import LangGraphConfig

    batch_call = AIMessage(
        id="turn-batch-1",  # #1766: shared by every spec's job as the fan-out batch key
        content="",
        tool_calls=[
            {
                "name": "task_batch",
                "args": {
                    "tasks": [
                        {"description": "topic a", "prompt": "research a"},
                        {"description": "topic b", "prompt": "research b", "subagent_type": "researcher"},
                    ],
                    "run_in_background": True,
                },
                "id": "c1",
                "type": "tool_call",
            }
        ],
    )
    fake = _ToolFake(messages=iter([batch_call, AIMessage(content="all three kicked off, moving on")]))
    bg = _RecordingBatchBG()
    with patch("graph.agent.create_llm", lambda *a, **k: fake):
        from graph.agent import create_agent_graph

        graph = create_agent_graph(
            LangGraphConfig(),
            include_subagents=True,
            background_mgr=bg,
            checkpointer=MemorySaver(),
        )
    await graph.ainvoke(
        {"messages": [HumanMessage("research these in the background")], "session_id": "sess-BB"},
        config={"configurable": {"thread_id": "t1"}},
    )
    assert len(bg.spawns) == 2
    assert {s["origin"] for s in bg.spawns} == {"sess-BB"}
    assert {s["description"] for s in bg.spawns} == {"topic a", "topic b"}
    # Every spec's job shares ONE batch_id — the emitting turn's id (#1766) — so their
    # completions coalesce into a single push-resume.
    assert {s["batch_id"] for s in bg.spawns} == {"turn-batch-1"}


# ── Restart recovery (#6032) ─────────────────────────────────────────────────


def _restart_background(tmp_path, monkeypatch):
    from runtime.state import STATE
    from server import stores

    monkeypatch.setattr(stores, "_agent_store_db", lambda _: tmp_path / "background" / "jobs.db")
    monkeypatch.setattr(stores, "_BACKGROUND_REDELIVERY_DONE", False)
    mgr = stores._build_background_manager(None)
    monkeypatch.setattr(STATE, "background_mgr", mgr)
    return mgr


@pytest.mark.parametrize("mid_tool, decision", [(False, False), (True, False), (False, True)])
async def test_restart_resumes_checkpoint_once_and_delivers_to_origin(tmp_path, monkeypatch, mid_tool, decision):
    from a2a.server.context import ServerCallContext
    from a2a.types import a2a_pb2
    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import START, MessagesState, StateGraph
    from langgraph.types import interrupt

    from a2a_impl import stores
    from graph.decisions import DecisionStore
    from graph.middleware.request_context import current_request_metadata
    from runtime.state import STATE
    from server import a2a
    from server.chat import _drain_background_messages
    from server.interrupted_turns import INTERRUPTED_TOOL_RESULT, InterruptedTurnRecovery

    store = _store(tmp_path)
    jid = store.create(
        agent_name="a", origin_session="chat", subagent_type="researcher", description="dig",
        prompt="go", origin_fence=["lookup"],
    )
    store.set_a2a_task_id(jid, "local-task")
    question = "Which environment should I check?"
    if decision:
        monkeypatch.setattr(STATE, "decision_store", DecisionStore(tmp_path / "decisions.db"))
    steps = []

    def prepare(state):
        steps.append("prepare")
        if mid_tool:
            call = {"name": "lookup", "args": {}, "id": "pending"}
            return {"messages": [AIMessage(content="", tool_calls=[call])]}
        return {}

    def answer(state):
        steps.append("answer")
        assert current_request_metadata()["subagent_fence"] == ["lookup"]
        if mid_tool:
            assert state["messages"][-1].content == INTERRUPTED_TOOL_RESULT
        if decision:
            interrupt({"kind": "decision", "question": question, "options": ["staging", "prod"]})
        return {"messages": [AIMessage(content="found it")]}

    builder = StateGraph(MessagesState)
    builder.add_node("prepare", prepare)
    builder.add_node("answer", answer)
    builder.add_edge(START, "prepare")
    if mid_tool:
        builder.add_node("tools", lambda state: pytest.fail("replayed an uncertain call"))
        builder.add_edge("prepare", "tools")
        builder.add_edge("tools", "answer")
    else:
        builder.add_edge("prepare", "answer")
    saver = InMemorySaver()
    config = {"configurable": {"thread_id": f"a2a:background:{jid}"}}
    first = builder.compile(checkpointer=saver, interrupt_before=["tools" if mid_tool else "answer"])
    await first.ainvoke({"messages": [HumanMessage(content="go")]}, config)
    monkeypatch.setattr(STATE, "graph", builder.compile(checkpointer=saver))
    tasks = stores.ReasoningCoalescingTaskStore(stores.make_sqlite_engine(str(tmp_path / "tasks.db")))
    push = stores.ValidatingPushNotificationConfigStore(stores.make_sqlite_engine(str(tmp_path / "push.db")))
    monkeypatch.setattr(STATE, "a2a_task_engine", tasks.engine)
    delivered = []

    def drain(mgr, job):
        delivered.extend(m.content for m in _drain_background_messages(job.origin_session))

    monkeypatch.setattr(a2a, "_spawn_background_resume", drain)
    try:
        ctx = ServerCallContext()
        await tasks.initialize()
        await tasks.save(a2a_pb2.Task(
            id="local-task", context_id=f"background:{jid}",
            status=a2a_pb2.TaskStatus(state=a2a_pb2.TASK_STATE_WORKING),
        ), ctx)
        mgr = _restart_background(tmp_path, monkeypatch)
        assert await stores.initialize_a2a_stores(
            tasks, push, spare_task_ids=mgr.interrupted_task_handles()
        ) == {"local-task"}
        mgr.start_recovery(InterruptedTurnRecovery(), None)
        await asyncio.gather(*mgr._fire_tasks)
        assert steps == ["prepare", "answer"]
        task = await tasks.get("local-task", ctx)
        job = store.get(jid)
        assert len(delivered) == 1
        if decision:
            assert task.status.state == a2a_pb2.TASK_STATE_INPUT_REQUIRED
            assert job.status == "failed" and job.error == question
            assert question in delivered[0]
        else:
            assert task.status.state == a2a_pb2.TASK_STATE_COMPLETED
            assert job.status == "completed"
            assert "found it" in delivered[0]
        assert _drain_background_messages("chat") == []
    finally:
        stores.mark_restart_spared_tasks(())
        await tasks.engine.dispose()
        await push.engine.dispose()


@pytest.mark.parametrize("reply_id, interruptions", [
    ("peer-task", 0), ("peer-task", 2), ("wrong-task", 0), (None, 0),
])
async def test_restart_only_collects_the_accepted_peer_task(tmp_path, monkeypatch, reply_id, interruptions):
    from unittest.mock import AsyncMock

    import httpx

    from plugins.delegates import late
    from plugins.delegates.registry import DelegateRegistry
    from server import a2a
    from server.chat import _drain_background

    store = _store(tmp_path)
    jid = store.create(agent_name="a", origin_session="chat", subagent_type="delegate", description="ask",
                       prompt="do it", deterministic=True, result_author="peer")
    store.set_peer_identity(jid, "peer-task", "sent-once")
    url = "https://peer.example/a2a"
    roster = DelegateRegistry([{"type": "a2a", "name": "peer", "url": url}])
    monkeypatch.setattr(roster, "dispatch", AsyncMock())
    calls = []

    async def post(self, url, headers, json):
        calls.append((url, json["method"], json["params"].get("id")))
        if len(calls) <= interruptions:
            raise asyncio.CancelledError  # process stopped during GetTask
        if reply_id is None:
            return _FakeResponse(200, body={"error": {"code": -32001}})
        task = {"id": reply_id, "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"parts": [{"text": "published once"}]}]}
        return _FakeResponse(200, body={"result": {"task": task}})

    delivered = []
    monkeypatch.setattr(a2a, "_spawn_background_resume", lambda mgr, job: delivered.extend(_drain_background(job.origin_session)[1]))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr("security.policy.check_url", lambda url: None)
    monkeypatch.setattr(late, "_FIRST_POLL_S", 0)
    for _ in range(interruptions):
        mgr = _restart_background(tmp_path, monkeypatch)
        mgr.start_recovery(None, roster)
        await asyncio.gather(*mgr._fire_tasks, return_exceptions=True)
        assert store.get(jid).status == "running"
        assert not store.get(jid).resume_attempted
        assert not delivered
    mgr = _restart_background(tmp_path, monkeypatch)
    mgr.start_recovery(None, roster)
    await asyncio.gather(*mgr._fire_tasks)
    roster.dispatch.assert_not_called()
    assert calls == [(url, "GetTask", "peer-task")] * (interruptions + 1)
    assert len(delivered) == 1 and delivered[0]["author"] == "peer"
    if reply_id == "peer-task":
        assert store.get(jid).status == "completed"
        assert delivered[0]["text"] == "published once"
    else:
        assert store.get(jid).status == "failed"
        assert "published once" not in delivered[0]["text"]


@pytest.mark.parametrize("path", ["redelivery", "fast_failure", "still_offline", "read_timeout"])
async def test_restart_retries_only_unaccepted_idle_chat_pushes(tmp_path, monkeypatch, path):
    from unittest.mock import AsyncMock

    import httpx

    from background.store import INTERRUPTED_RESULT
    from server import a2a, stores
    from server.chat import _drain_background_messages

    store = _store(tmp_path)
    # Two jobs exercise the grouped boot push. A missing checkpoint takes the
    # terminal hook's singleton path as soon as recovery starts.
    jobs = [
        store.create(agent_name="a", origin_session="chat", subagent_type="researcher",
                     description="dig", prompt="go", deterministic=path != "fast_failure")
        for _ in range(2 if path == "redelivery" else 1)
    ]
    pushes, delivered = [], []

    async def post(self, url, headers, json):
        msg = json["params"]["message"]
        pushes.append(msg["contextId"])
        if path == "read_timeout":
            raise httpx.ReadTimeout("request already sent")
        if len(pushes) == 1 or path == "still_offline":
            raise httpx.ConnectError("All connection attempts failed")
        delivered.extend(m.content for m in _drain_background_messages(msg["contextId"]))
        return _FakeResponse(200)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(a2a, "_BG_WAKE_TASKS", set())
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    mgr = _restart_background(tmp_path, monkeypatch)
    if path == "fast_failure":
        recovery = AsyncMock()
        recovery.resume_background.return_value = False
        mgr.start_recovery(recovery, None)
        await asyncio.gather(*mgr._fire_tasks)
        await asyncio.gather(*a2a._BG_WAKE_TASKS)
    else:
        assert await stores.redeliver_undelivered_background() == 1

    if path in ("still_offline", "read_timeout"):
        if path == "read_timeout":
            assert pushes == ["chat"]
        else:
            assert len(pushes) > 1
            assert 0 < sum(call.args[0] for call in sleep.await_args_list) <= 10
        assert store.get(jobs[0]).delivery == "undelivered"
    else:
        assert pushes == ["chat", "chat"]
        assert len(delivered) == len(jobs)
        assert all(INTERRUPTED_RESULT in text for text in delivered)
        assert all(store.get(jid).notified for jid in jobs)


@pytest.mark.parametrize("checkpoint", ["missing", "unreadable", "stale"])
async def test_restart_without_checkpoint_reports_interruption_but_skips_canceled_jobs(tmp_path, monkeypatch, checkpoint):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from langchain_core.messages import HumanMessage

    from background.store import INTERRUPTED_ERROR, INTERRUPTED_RESULT
    from runtime.state import STATE
    from server import a2a, stores
    from server.chat import _drain_background_messages
    from server.interrupted_turns import InterruptedTurnRecovery

    store = _store(tmp_path)
    args = dict(agent_name="a", origin_session="chat", subagent_type="researcher", description="dig", prompt="go")
    interrupted = store.create(**args)
    stopped = store.create(**args)
    peer = store.create(**args, deterministic=True, result_author="peer")
    store.set_peer_identity(peer, "accepted")
    for jid in (stopped, peer):
        store.mark_complete(jid, "canceled", "Canceled.")

    graph = AsyncMock()
    graph.aget_state.return_value = None
    if checkpoint == "unreadable":
        graph.aget_state.side_effect = RuntimeError("read failed")
    elif checkpoint == "stale":
        graph.aget_state.return_value = SimpleNamespace(values={"messages": [HumanMessage(content="another turn")]})
    monkeypatch.setattr(STATE, "graph", graph)
    delegates = AsyncMock()
    delivered = []

    def drain(mgr, job):
        delivered.extend(m.content for m in _drain_background_messages(job.origin_session))

    monkeypatch.setattr(a2a, "_spawn_background_resume", drain)
    mgr = _restart_background(tmp_path, monkeypatch)
    assert await stores.redeliver_undelivered_background() == 0
    mgr.start_recovery(InterruptedTurnRecovery(), delegates)
    await asyncio.gather(*mgr._fire_tasks)
    assert store.get(interrupted).error == INTERRUPTED_ERROR
    assert len(delivered) == 1 and INTERRUPTED_RESULT in delivered[0]
    assert all(store.get(jid).status == "canceled" for jid in (stopped, peer))
    graph.aget_state.assert_awaited_once()
    graph.ainvoke.assert_not_called()
    delegates.collect_background_task.assert_not_called()


async def test_restart_during_recovery_cannot_start_a_second_drive(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from background.store import INTERRUPTED_RESULT
    from server import stores

    store = _store(tmp_path)
    jid = store.create(agent_name="a", origin_session="chat", subagent_type="researcher", description="dig", prompt="go")
    recovery = AsyncMock()
    observed = []

    async def crash(job):
        observed.append(_store(tmp_path).get(job.id).resume_attempted)
        raise asyncio.CancelledError

    recovery.resume_background.side_effect = crash
    first = _restart_background(tmp_path, monkeypatch)
    first.start_recovery(recovery, None)
    await asyncio.gather(*first._fire_tasks, return_exceptions=True)
    assert observed == [True] and store.get(jid).status == "running"

    second = _restart_background(tmp_path, monkeypatch)
    second.start_recovery(recovery, None)
    await asyncio.gather(*second._fire_tasks)
    assert observed == [True]
    assert store.get(jid).status == "failed"
    delivered = []

    async def push(session, jobs):
        delivered.extend(job.result for job in second.store.drain_pending(session))
        return True

    monkeypatch.setattr(second, "resume_origin_session", push)
    assert await stores.redeliver_undelivered_background() == 1
    assert delivered == [INTERRUPTED_RESULT]
