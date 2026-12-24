"""Tests for ``scheduler.local.LocalScheduler``.

The polling-loop firing path is covered by stubbing ``httpx.AsyncClient``
so a unit test doesn't need a running A2A endpoint. Multi-agent
isolation, missed-fire recovery, and reschedule-vs-delete behaviour
all get explicit cases — they're the parts most likely to regress.
"""

from __future__ import annotations

import asyncio
import errno
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scheduler.interface import is_cron, parse_iso_to_utc
from scheduler.local import LocalScheduler, _compute_next_fire


# ── helpers ─────────────────────────────────────────────────────────────────


def _make_scheduler(tmp_path: Path, agent: str = "gina-test", **kw) -> LocalScheduler:
    return LocalScheduler(
        agent_name=agent,
        invoke_url="http://127.0.0.1:7870",
        api_key="k",
        bearer_token="b",
        db_dir=tmp_path,
        **kw,
    )


async def _wait_until(pred, timeout: float = 5.0) -> None:
    """Poll ``pred`` until true (or fail loudly at the deadline) instead of
    sleeping a fixed guess at how long the polling loop needs."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not pred():
        if loop.time() > deadline:
            raise AssertionError("condition not met before the deadline")
        await asyncio.sleep(0.01)


def _fast_poll(monkeypatch) -> None:
    """Tick the poll loop every 50ms instead of the production 1s."""
    import scheduler.local as sl

    monkeypatch.setattr(sl, "_POLL_INTERVAL_S", 0.05)


def _settled(s: LocalScheduler) -> bool:
    return not s._inflight_ids and not s._fire_tasks


class _FakeResponse:
    def __init__(self, status_code: int = 200, text: str = "", payload: dict | None = None):
        self.status_code = status_code
        self.text = text
        # A2A answers 200 for a turn that FAILED — the outcome is in the body (#3376),
        # so the fire path reads this. Defaults to a completed task so every existing
        # test keeps meaning "this fire succeeded".
        self._payload = payload if payload is not None else {"result": {"status": {"state": "TASK_STATE_COMPLETED"}}}

    def json(self):
        return self._payload


class _FakeClient:
    """Stubs ``httpx.AsyncClient`` so a unit test exercises ``_fire`` without a live A2A."""

    def __init__(self, response, raise_exc=None, **_kw):
        self._response = response
        self._raise = raise_exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def post(self, url, headers=None, json=None):
        if self._raise:
            raise self._raise
        return self._response


_FUTURE_ISO = "2099-01-01T00:00:00+00:00"


# ── interface helpers ──────────────────────────────────────────────────────


class TestIsCron:
    def test_cron_5_field(self):
        assert is_cron("0 9 * * *") is True

    def test_cron_with_ranges(self):
        assert is_cron("0 9 * * 1-5") is True

    @pytest.mark.parametrize("cron", ["0 9 * * TUE", "0 9 * * THU", "0 9 * * SAT", "0 9 * OCT *", "0 9 * * MON-SAT"])
    def test_cron_naming_a_day_or_month_with_a_t(self, cron):
        # #5901: a bare "T" used to read as an ISO datetime.
        assert is_cron(cron) is True

    def test_iso_with_t(self):
        assert is_cron("2026-04-28T15:00:00") is False
        assert is_cron("2026-12-01T09:00:00Z") is False

    def test_iso_with_space(self):
        assert is_cron("2026-04-28 15:00:00") is False

    def test_iso_with_offset(self):
        assert is_cron("2026-04-28T15:00:00+00:00") is False

    def test_garbage(self):
        assert is_cron("not a schedule") is False
        assert is_cron("0 9 *") is False  # 3 fields, not 5

    def test_seven_fields_rejected(self):
        # 7-field cron (with seconds + year) is not standard 5-field;
        # the current detector accepts only exactly 5.
        assert is_cron("0 0 12 * * MON 2026") is False


class TestParseIso:
    def test_naive_treated_as_utc(self):
        dt = parse_iso_to_utc("2026-04-28T15:00:00")
        assert dt.tzinfo == UTC
        assert dt.hour == 15

    def test_offset_normalized(self):
        dt = parse_iso_to_utc("2026-04-28T15:00:00-05:00")
        assert dt.tzinfo == UTC
        assert dt.hour == 20  # 15 EST → 20 UTC

    def test_malformed_raises(self):
        with pytest.raises(ValueError, match=r"Invalid isoformat|could not convert"):
            parse_iso_to_utc("not an iso string")


# ── add / list / cancel ─────────────────────────────────────────────────────


class TestAddJob:
    def test_cron_job_on_a_named_weekday(self, tmp_path):
        # #5901: "every Tuesday at 9" schedules a recurring job, not a failed one-off.
        job = _make_scheduler(tmp_path).add_job("hi", "0 9 * * TUE")
        assert job.next_fire is not None
        assert datetime.fromisoformat(job.next_fire).weekday() == 1

    def test_cron_job(self, tmp_path):
        s = _make_scheduler(tmp_path)
        job = s.add_job("hi", "0 9 * * *")
        assert job.agent_name == "gina-test"
        assert job.prompt == "hi"
        assert job.next_fire is not None
        assert "T" in job.next_fire  # ISO

    def test_iso_one_shot(self, tmp_path):
        s = _make_scheduler(tmp_path)
        future = "2099-01-01T00:00:00"
        job = s.add_job("hi", future)
        # Naive ISO should be normalized to UTC
        assert job.next_fire.startswith("2099-01-01T00:00:00")

    def test_empty_prompt_rejected(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match=r"prompt is required"):
            s.add_job("   ", "0 9 * * *")

    def test_malformed_schedule_rejected(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match=r"Invalid isoformat|could not convert"):
            s.add_job("hi", "not-a-real-schedule")

    def test_user_id_preserved(self, tmp_path):
        s = _make_scheduler(tmp_path)
        job = s.add_job("hi", "0 9 * * *", job_id="my-custom-id")
        assert job.id == "my-custom-id"

    def test_duplicate_id_rejected(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s.add_job("hi", "0 9 * * *", job_id="dup")
        with pytest.raises(ValueError, match="already exists"):
            s.add_job("again", "0 9 * * *", job_id="dup")

    def test_auto_id_has_agent_prefix(self, tmp_path):
        s = _make_scheduler(tmp_path, agent="ginavision")
        job = s.add_job("hi", "0 9 * * *")
        assert job.id.startswith("ginavision-")

    def test_origin_session_persisted_and_read_back(self, tmp_path):
        # #2990 r1/r8: origin_session (where a fire's RESULT is delivered) survives a
        # DB round-trip via add_job → list_jobs and the get_job single-row read.
        s = _make_scheduler(tmp_path)
        s.add_job("sweep", "0 9 * * *", job_id="j-origin", origin_session="chat-42")
        assert s.list_jobs()[0].origin_session == "chat-42"
        assert s.get_job("j-origin").origin_session == "chat-42"

    def test_origin_session_defaults_none(self, tmp_path):
        # r6: a schedule created without a chat carries no origin_session.
        s = _make_scheduler(tmp_path)
        s.add_job("sweep", "0 9 * * *", job_id="j-noorigin")
        assert s.get_job("j-noorigin").origin_session is None

    def test_get_job_missing_returns_none(self, tmp_path):
        s = _make_scheduler(tmp_path)
        assert s.get_job("nope") is None

    def test_origin_session_column_migrates_onto_a_legacy_db(self, tmp_path):
        # A jobs.db created before #2990 (no origin_session column) must gain it via the
        # lightweight ALTER on init — a pre-existing row reads back origin_session=None
        # rather than crashing the row mapper.
        db_dir = tmp_path / "legacy"
        db_dir.mkdir()
        path = db_dir / "gina-test" / "jobs.db"
        path.parent.mkdir(parents=True)
        legacy = sqlite3.connect(str(path))
        legacy.execute(
            "CREATE TABLE jobs (id TEXT PRIMARY KEY, prompt TEXT NOT NULL, schedule TEXT NOT NULL, "
            "agent_name TEXT NOT NULL, next_fire TEXT NOT NULL, last_fire TEXT, "
            "enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)"
        )
        legacy.execute(
            "INSERT INTO jobs (id, prompt, schedule, agent_name, next_fire, created_at) "
            "VALUES ('old', 'p', '0 9 * * *', 'gina-test', ?, ?)",
            (_FUTURE_ISO, datetime.now(UTC).isoformat()),
        )
        legacy.commit()
        legacy.close()
        # Init runs the migration; the pre-existing row now has the column, defaulted None.
        s = _make_scheduler(db_dir)
        assert s.get_job("old").origin_session is None
        # …and a new job can store one.
        s.add_job("new", "0 9 * * *", job_id="new", origin_session="chat-9")
        assert s.get_job("new").origin_session == "chat-9"


class TestListAndCancel:
    def test_list_filters_by_agent(self, tmp_path):
        gp = _make_scheduler(tmp_path, agent="gina-personal")
        gw = _make_scheduler(tmp_path, agent="gina-work")
        gp.add_job("p1", "0 9 * * *")
        gp.add_job("p2", "0 10 * * *")
        gw.add_job("w1", "0 9 * * *")
        assert len(gp.list_jobs()) == 2
        assert len(gw.list_jobs()) == 1
        assert gp.list_jobs()[0].agent_name == "gina-personal"

    def test_cancel_returns_true_on_hit(self, tmp_path):
        s = _make_scheduler(tmp_path)
        job = s.add_job("hi", "0 9 * * *")
        assert s.cancel_job(job.id) is True
        assert s.list_jobs() == []

    def test_cancel_returns_false_on_miss(self, tmp_path):
        s = _make_scheduler(tmp_path)
        assert s.cancel_job("does-not-exist") is False

    def test_cross_agent_cancel_blocked(self, tmp_path):
        gp = _make_scheduler(tmp_path, agent="gina-personal")
        gw = _make_scheduler(tmp_path, agent="gina-work")
        gw_job = gw.add_job("w1", "0 9 * * *")
        # gp tries to cancel gw's job — must fail silently (no row deleted)
        assert gp.cancel_job(gw_job.id) is False
        assert len(gw.list_jobs()) == 1

    def test_list_jobs_strict_reads_same_rows_as_list_jobs(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s.add_job("sweep", "0 9 * * *", job_id="j-strict", origin_session="chat-7")
        strict = s.list_jobs_strict()
        assert [j.id for j in strict] == ["j-strict"]
        assert strict[0].origin_session == "chat-7"

    def test_list_jobs_strict_raises_where_list_jobs_swallows(self, tmp_path, monkeypatch):
        # A scheduler DB read failure: list_jobs() fails quiet to [] (its UI/console
        # callers tolerate a hiccup), but list_jobs_strict() RAISES so the stall driver
        # test (tasks.stall) treats a hiccup as "driven" rather than a false "no pending
        # job" that could nudge a task that is in fact being driven (ADR 0129 D9).
        s = _make_scheduler(tmp_path)
        s.add_job("sweep", "0 9 * * *", job_id="j-boom")

        class _BoomConn:
            def execute(self, *a, **k):
                raise sqlite3.DatabaseError("database disk image is malformed")

            def close(self):
                pass

        monkeypatch.setattr(s, "_connect", lambda: _BoomConn())
        assert s.list_jobs() == []
        with pytest.raises(sqlite3.DatabaseError):
            s.list_jobs_strict()


class TestUpdateJob:
    def test_in_place_update_keeps_id_and_recomputes_next_fire(self, tmp_path):
        s = _make_scheduler(tmp_path)
        job = s.add_job("old prompt", "0 9 * * *", job_id="j1")
        before = job.next_fire
        out = s.update_job("j1", "new prompt", "0 17 * * 1-5", timezone="America/Chicago")
        assert out.id == "j1"  # same job, not a new one
        assert out.prompt == "new prompt"
        assert out.schedule == "0 17 * * 1-5"
        assert out.timezone == "America/Chicago"
        assert out.next_fire != before  # recomputed from the new schedule
        # Exactly one job remains (in-place, not cancel+re-add into a new row).
        jobs = s.list_jobs()
        assert len(jobs) == 1 and jobs[0].id == "j1" and jobs[0].prompt == "new prompt"

    def test_update_missing_job_raises(self, tmp_path):
        s = _make_scheduler(tmp_path)
        with pytest.raises(ValueError, match="no job"):
            s.update_job("nope", "p", "0 9 * * *")

    def test_update_rejects_empty_prompt_and_bad_schedule_without_mutating(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s.add_job("keep", "0 9 * * *", job_id="j1")
        with pytest.raises(ValueError, match="prompt is required"):
            s.update_job("j1", "  ", "0 10 * * *")
        with pytest.raises(ValueError, match="Invalid isoformat|could not convert"):
            s.update_job("j1", "p", "not-a-schedule")
        # The original is untouched after either rejection.
        assert s.list_jobs()[0].prompt == "keep" and s.list_jobs()[0].schedule == "0 9 * * *"

    def test_cross_agent_update_blocked(self, tmp_path):
        gp = _make_scheduler(tmp_path, agent="gina-personal")
        gw = _make_scheduler(tmp_path, agent="gina-work")
        gw_job = gw.add_job("w1", "0 9 * * *")
        with pytest.raises(ValueError, match="no job"):
            gp.update_job(gw_job.id, "hijack", "0 0 * * *")
        assert gw.list_jobs()[0].prompt == "w1"  # gw's job unchanged


class TestSetEnabled:
    """Pause/Resume for the Work view (#4955 §4.3 Q8). Pausing flips ``enabled`` so a
    due tick skips the job; resuming a cron job recomputes ``next_fire`` from now so a
    job paused across missed slots fires once at its next slot, not every missed run."""

    @pytest.mark.asyncio
    async def test_pause_stops_a_due_job_from_firing(self, tmp_path, monkeypatch):
        """r1: ``set_enabled(id, False)`` stores enabled=0 and a due tick never POSTs it."""
        import httpx

        _fast_poll(monkeypatch)
        s = _make_scheduler(tmp_path)
        past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        s.add_job("PAUSED-ME", past, job_id="paused")  # one-shot already due

        out = s.set_enabled("paused", False)
        assert out.enabled is False
        assert s.get_job("paused").enabled is False  # stored enabled=0
        # The claim query (``WHERE enabled = 1``) no longer sees it.
        assert s._claim_due_jobs(datetime.now(UTC)) == []

        fired: list[int] = []

        class _FireCounting(_FakeClient):
            async def post(self, url, headers=None, json=None):
                fired.append(1)
                return await super().post(url, headers=headers, json=json)

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FireCounting(_FakeResponse(200)))
        await s.start()
        await asyncio.sleep(0.3)  # several 50ms ticks elapse — a paused job must stay put
        await s.stop()

        assert fired == []  # the disabled job never fired
        assert s.get_job("paused") is not None  # still present, just paused

    def test_resume_cron_recomputes_next_fire(self, tmp_path):
        """r2: resuming a cron job stores enabled=1 and sets next_fire to the next run
        after now, discarding the stale slot it was paused on."""
        s = _make_scheduler(tmp_path)
        s.add_job("daily digest", "0 9 * * *", job_id="cron")
        s.set_enabled("cron", False)
        # Simulate a week paused: next_fire is long in the past.
        db = sqlite3.connect(str(s.path))
        stale = (datetime.now(UTC) - timedelta(days=7)).isoformat()
        db.execute("UPDATE jobs SET next_fire = ? WHERE id = ?", (stale, "cron"))
        db.commit()
        db.close()

        out = s.set_enabled("cron", True)
        assert out.enabled is True
        nf = datetime.fromisoformat(out.next_fire)
        assert nf > datetime.now(UTC)  # the next run after now, not the stale slot
        assert out.next_fire != stale
        assert nf.hour == 9  # still the 09:00 (UTC) cron slot
        assert s.get_job("cron").next_fire == out.next_fire  # persisted

    def test_resume_cron_honours_the_jobs_timezone(self, tmp_path):
        """The recompute carries the job's own timezone, like update_job's."""
        from zoneinfo import ZoneInfo

        s = _make_scheduler(tmp_path)
        s.add_job("noon in chicago", "0 12 * * *", job_id="tz", timezone="America/Chicago")
        s.set_enabled("tz", False)
        out = s.set_enabled("tz", True)
        nf_local = datetime.fromisoformat(out.next_fire).astimezone(ZoneInfo("America/Chicago"))
        assert nf_local.hour == 12 and nf_local.minute == 0

    def test_resume_past_due_one_shot_keeps_its_next_fire(self, tmp_path):
        """A one-shot whose time already passed is kept as-is on resume — the next tick
        fires it, same as any past-due one-shot (no recompute, nothing to recompute to)."""
        s = _make_scheduler(tmp_path)
        past = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
        s.add_job("one and done", past, job_id="os")
        before = s.get_job("os").next_fire
        s.set_enabled("os", False)

        out = s.set_enabled("os", True)
        assert out.enabled is True
        assert out.next_fire == before  # unchanged
        # Enabled again ⇒ a due tick claims it.
        assert [j.id for j in s._claim_due_jobs(datetime.now(UTC))] == ["os"]

    def test_unknown_id_raises_and_changes_nothing(self, tmp_path):
        """r3: an unknown id raises ValueError (like update_job) and touches no row."""
        s = _make_scheduler(tmp_path)
        s.add_job("keep", "0 9 * * *", job_id="real")
        with pytest.raises(ValueError, match="no job"):
            s.set_enabled("nope", False)
        assert s.get_job("real").enabled is True  # untouched
        assert len(s.list_jobs()) == 1

    def test_cross_agent_set_enabled_blocked(self, tmp_path):
        s_gp = _make_scheduler(tmp_path, agent="gina-personal")
        s_gw = _make_scheduler(tmp_path, agent="gina-work")
        gw_job = s_gw.add_job("w1", "0 9 * * *")
        with pytest.raises(ValueError, match="no job"):
            s_gp.set_enabled(gw_job.id, False)
        assert s_gw.get_job(gw_job.id).enabled is True  # gw's job untouched

    def test_enabled_round_trips_through_as_dict(self, tmp_path):
        """r4: the toggled flag survives the DB round-trip and Job.as_dict() reports it."""
        s = _make_scheduler(tmp_path)
        s.add_job("hi", "0 9 * * *", job_id="j")
        assert s.set_enabled("j", False).as_dict()["enabled"] is False
        assert s.get_job("j").as_dict()["enabled"] is False
        assert s.set_enabled("j", True).as_dict()["enabled"] is True


# ── reschedule / delete behaviour ───────────────────────────────────────────


class TestRescheduleOrDelete:
    def test_one_shot_deleted_after_fire(self, tmp_path):
        s = _make_scheduler(tmp_path)
        # ISO in the past so _claim_due_jobs picks it up
        past = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
        s.add_job("hi", past, job_id="oneshot")
        job = s.list_jobs()[0]
        s._reschedule_or_delete(job, fired_at=datetime.now(UTC))
        assert s.list_jobs() == []

    def test_cron_rescheduled_after_fire(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s.add_job("hi", "0 9 * * *", job_id="cron")
        job = s.list_jobs()[0]
        # Fire at a fixed timestamp — 2026-04-28T10:00:00Z is one hour
        # past the 09:00 cron slot, so the next fire must be exactly
        # 2026-04-29T09:00:00Z.
        fired_at = datetime(2026, 4, 28, 10, 0, 0, tzinfo=UTC)
        s._reschedule_or_delete(job, fired_at=fired_at)
        rescheduled = s.list_jobs()[0]
        assert rescheduled.next_fire == "2026-04-29T09:00:00+00:00"
        assert rescheduled.last_fire == fired_at.isoformat()


class TestFireAndSettle:
    """``_fire_and_settle`` is the one-shot cleanup wrapper around ``_fire`` — it
    deletes the row on a successful fire. But ``_fire`` blocks for the *whole*
    agent turn (the self-POST is synchronous), and a wait-chain resume (#2751)
    can call ``wait`` again from inside that turn, rescheduling this exact job id
    to a new ``next_fire`` before the outer POST returns. The post-fire delete
    must not clobber that reschedule."""

    @pytest.mark.asyncio
    async def test_one_shot_deleted_after_clean_fire(self, tmp_path, monkeypatch):
        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))
        s = _make_scheduler(tmp_path)
        past = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
        job = s.add_job("hi", past, job_id="wait:chat-1")

        await s._fire_and_settle(job, cron=False)

        assert s.list_jobs() == []

    @pytest.mark.asyncio
    async def test_wait_rescheduled_mid_fire_survives_the_post_fire_delete(self, tmp_path, monkeypatch):
        import httpx

        s = _make_scheduler(tmp_path)
        past = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
        job = s.add_job("retry after rate limit", past, job_id="wait:chat-1", context_id="chat-1")

        class _SupersedingClient(_FakeClient):
            """Stands in for the self-POST — while the (synchronous, from the
            scheduler's view) agent turn is "running", the turn calls `wait`
            again for the same session, which cancels + re-adds this exact
            job id (the real `wait` tool's supersede path)."""

            async def post(self, url, headers=None, json=None):
                s.cancel_job("wait:chat-1")
                s.add_job("rate limit cleared, retry", _FUTURE_ISO, job_id="wait:chat-1", context_id="chat-1")
                return await super().post(url, headers=headers, json=json)

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _SupersedingClient(_FakeResponse(200)))

        await s._fire_and_settle(job, cron=False)

        jobs = s.list_jobs()
        assert [j.id for j in jobs] == ["wait:chat-1"]  # the reschedule, not deleted
        assert jobs[0].prompt == "rate limit cleared, retry"
        assert jobs[0].next_fire == _FUTURE_ISO


class TestMissedFireRecovery:
    def test_stale_oneshot_dropped(self, tmp_path):
        s = _make_scheduler(tmp_path)
        # ISO from 2 days ago — outside the 24h window
        stale = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        s.add_job("hi", stale, job_id="stale")
        s._recover_missed_fires()
        assert s.list_jobs() == []

    def test_stale_cron_rolled_forward(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s.add_job("hi", "0 9 * * *", job_id="cron-stale")
        # Manually rewrite next_fire to 2 days ago (outside window)
        db = sqlite3.connect(str(s.path))
        old = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        db.execute("UPDATE jobs SET next_fire = ? WHERE id = ?", (old, "cron-stale"))
        db.commit()
        db.close()
        s._recover_missed_fires()
        rolled = s.list_jobs()[0]
        assert rolled.next_fire > datetime.now(UTC).isoformat()

    def test_recent_missed_fire_kept(self, tmp_path):
        s = _make_scheduler(tmp_path)
        # 5 minutes ago — inside the 24h window, should still fire
        recent = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        s.add_job("hi", recent, job_id="recent")
        s._recover_missed_fires()
        # Job still exists with next_fire in the past — polling will fire it
        jobs = s.list_jobs()
        assert len(jobs) == 1
        assert jobs[0].next_fire < datetime.now(UTC).isoformat()


# ── #1767: turn-lifecycle events around the self-POST ───────────────────────


class TestFireTurnEvents:
    """A scheduled/watch fire holds the connection open for the WHOLE turn, so the
    console is otherwise blind to it. ``_fire`` brackets the self-POST with
    ``turn.started`` / ``turn.finished`` (#1767) so the console can render its typing
    indicator, labelled by trigger, during the agent's longest turns."""

    @pytest.mark.asyncio
    async def test_scheduler_finish_carries_the_task_id_it_fired(self, tmp_path, monkeypatch):
        """``turn.finished`` must name the turn that ended (#3446): a console holding a
        DIFFERENT live turn's control keeps it, instead of clearing whichever one it had —
        which is what dropped an operator's queued interjection."""
        import httpx

        payload = {"result": {"id": "task-99", "status": {"state": "TASK_STATE_COMPLETED"}}}
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200, payload=payload)))
        events: list = []
        s = _make_scheduler(tmp_path, event_publish=lambda t, d: events.append((t, d)))
        job = s.add_job("sweep the inbox", _FUTURE_ISO, job_id="job-1", context_id="chat-42")

        assert await s._fire(job) is True

        assert next(d for (t, d) in events if t == "turn.finished")["task_id"] == "task-99"
        # The fire publishes `turn.started` before the task exists, so it carries no id.
        assert "task_id" not in next(d for (t, d) in events if t == "turn.started")

    @pytest.mark.asyncio
    async def test_scheduler_fire_emits_started_then_finished(self, tmp_path, monkeypatch):
        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))
        events: list = []
        s = _make_scheduler(tmp_path, event_publish=lambda t, d: events.append((t, d)))
        job = s.add_job("sweep the inbox", _FUTURE_ISO, job_id="job-1", context_id="chat-42")

        ok = await s._fire(job)

        assert ok is True
        turn = [(t, d) for (t, d) in events if t.startswith("turn.")]
        assert [t for (t, _) in turn] == ["turn.started", "turn.finished"]
        for _t, d in turn:
            assert d["session_id"] == "chat-42"  # the fire's context (a wait/run_in_session resume)
            assert d["origin"] == "scheduler"
            assert d["trigger"] == "job-1"
        assert turn[-1][1]["ok"] is True

    @pytest.mark.asyncio
    async def test_watch_reaction_fire_tags_watch_origin(self, tmp_path, monkeypatch):
        """A watch reaction (ADR 0067) enqueues a one-shot with a ``watch-<id>`` job id
        via sdk.run_in_session — the origin metadata lets the console label the indicator
        as a watch trigger rather than a plain schedule.

        The bus origin is the plain ``watch`` token, matching the ``origin`` this same fire
        puts on the A2A message metadata. They used to disagree — the bus got the raw
        ``watch-<id>`` job id — and only the console's pattern-match over both spellings
        hid it. The per-watch id is still carried, on ``trigger``."""
        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))
        events: list = []
        s = _make_scheduler(tmp_path, event_publish=lambda t, d: events.append((t, d)))
        job = s.add_job("check on it", _FUTURE_ISO, job_id="watch-abc123", context_id="chat-9")

        await s._fire(job)

        turn = [(t, d) for (t, d) in events if t.startswith("turn.")]
        assert [t for (t, _) in turn] == ["turn.started", "turn.finished"]
        for _t, d in turn:  # both ends of the bracket, not just the start
            assert d["origin"] == "watch"
            assert d["session_id"] == "chat-9"
            assert d["trigger"] == "watch-abc123"

    @pytest.mark.asyncio
    async def test_goal_run_fire_keeps_scheduler_origin_and_goal_wake(self, tmp_path, monkeypatch):
        """A headless goal drive turn (``goal-run:<session>``, graph.goals.types) stays a
        ``scheduler`` origin — every server origin set keys off that — while its job id rides
        ``trigger`` so the console can stream it as a goal run. Its wake header says it's
        driving a goal, not a generic scheduled run."""
        import httpx

        posted: list = []

        class _Capture(_FakeClient):
            async def post(self, url, headers=None, json=None):
                posted.append(json)
                return self._response

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _Capture(_FakeResponse(200)))
        events: list = []
        s = _make_scheduler(tmp_path, event_publish=lambda t, d: events.append((t, d)))
        job = s.add_job(
            "Resume working toward your active goal now.", _FUTURE_ISO, job_id="goal-run:chat-3", context_id="chat-3"
        )

        await s._fire(job)

        started = next(d for (t, d) in events if t == "turn.started")
        assert started["origin"] == "scheduler" and started["trigger"] == "goal-run:chat-3"
        msg = posted[0]["params"]["message"]
        assert msg["metadata"]["origin"] == "scheduler"
        assert msg["parts"][0]["text"].startswith("[Autonomous wake — driving your active goal.")

    @pytest.mark.asyncio
    async def test_fire_without_context_uses_job_session(self, tmp_path, monkeypatch):
        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))
        events: list = []
        s = _make_scheduler(tmp_path, event_publish=lambda t, d: events.append((t, d)))
        job = s.add_job("daily digest", "0 9 * * *", job_id="cron-1")  # no context_id

        await s._fire(job)

        started = next(d for (t, d) in events if t == "turn.started")
        assert started["session_id"] == job.context_id
        assert job.context_id.startswith("job:")

    @pytest.mark.asyncio
    async def test_fire_finishes_even_on_http_error(self, tmp_path, monkeypatch):
        """A non-2xx fire must still emit ``turn.finished`` (ok=False) — a hanging
        ``turn.started`` would spin the console's indicator forever."""
        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(500, "boom")))
        events: list = []
        s = _make_scheduler(tmp_path, event_publish=lambda t, d: events.append((t, d)))
        job = s.add_job("sweep", _FUTURE_ISO, job_id="job-err", context_id="chat-1")

        ok = await s._fire(job)

        assert ok is False
        topics = [t for (t, _) in events if t.startswith("turn.")]
        assert topics == ["turn.started", "turn.finished"]
        finished = next(d for (t, d) in events if t == "turn.finished")
        assert finished["ok"] is False


# ── compute_next_fire ───────────────────────────────────────────────────────


class TestComputeNextFire:
    def test_cron_returns_iso_utc(self):
        result = _compute_next_fire("0 9 * * *")
        # Parses cleanly as ISO
        dt = datetime.fromisoformat(result)
        assert dt.tzinfo is not None

    def test_cron_after_anchor(self):
        anchor = datetime(2026, 4, 27, 8, 0, 0, tzinfo=UTC)
        result = _compute_next_fire("0 9 * * *", after=anchor)
        # 9am UTC on 2026-04-27
        dt = datetime.fromisoformat(result)
        assert dt.year == 2026 and dt.month == 4 and dt.day == 27 and dt.hour == 9

    def test_iso_passthrough(self):
        result = _compute_next_fire("2026-12-25T00:00:00")
        assert result.startswith("2026-12-25T00:00:00")


# ── start / stop loop ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_start_stop_idempotent(tmp_path):
    s = _make_scheduler(tmp_path)
    await s.start()
    await s.start()  # second call is a no-op, not an error
    assert s._task is not None
    await s.stop()
    await s.stop()  # second call is a no-op, not an error
    assert s._task is None


@pytest.mark.asyncio
async def test_start_retries_owner_lock_then_polls(tmp_path):
    """A jobs.db lock held at boot (a restart/redeploy overlap) must NOT
    permanently skip the scheduler. start() schedules a background retry and
    begins polling once the lock frees — instead of staying off until a reload."""
    import scheduler.local as sl

    s = _make_scheduler(tmp_path)
    s._LOCK_RETRY_SECONDS = 0.05  # don't wait the real 15s
    key = str(s.path)
    sl._LOCKED_PATHS.add(key)  # simulate another live instance owning the jobs.db
    try:
        await s.start()
        assert s._task is not None  # scheduled a retry — did NOT give up
        assert s._lock_fd is None  # not acquired yet (still held)

        sl._LOCKED_PATHS.discard(key)  # the other instance exits → lock frees
        for _ in range(60):  # let the background retry acquire it
            if s._lock_fd is not None:
                break
            await asyncio.sleep(0.05)
        assert s._lock_fd is not None  # acquired after waiting → now polling
    finally:
        sl._LOCKED_PATHS.discard(key)  # process-global: never leak the fake owner on failure
        await s.stop()


@pytest.mark.asyncio
async def test_fire_defers_quietly_when_agent_not_reachable(tmp_path, monkeypatch, caplog):
    """bd-3vp: a connection error to our own /a2a (Uvicorn not accepting yet during
    startup catch-up) is an expected, self-healing condition — _fire returns False
    and logs concisely, not a scary 'fire exception' traceback."""
    import httpx

    s = _make_scheduler(tmp_path)
    job = s.add_job("X", (datetime.now(UTC) - timedelta(seconds=1)).isoformat(), job_id="jx")

    class _Refused:
        def __init__(self, *_a, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def post(self, *_a, **_kw):
            raise httpx.ConnectError("connection refused") from ConnectionRefusedError(errno.ECONNREFUSED, "refused")

    monkeypatch.setattr(httpx, "AsyncClient", _Refused)

    with caplog.at_level("INFO"):
        ok = await s._fire(job)
    assert ok is False
    msgs = " ".join(r.getMessage() for r in caplog.records)
    assert "deferring fire" in msgs
    assert "fire exception" not in msgs  # no error-level traceback for a not-ready server


@pytest.mark.asyncio
async def test_due_job_fires(tmp_path, monkeypatch):
    """End-to-end: an ISO job in the past gets picked up, POSTs to /a2a, and
    publishes `scheduler.fired` on the bus (ADR 0051)."""
    _fast_poll(monkeypatch)
    events: list = []
    s = _make_scheduler(tmp_path, event_publish=lambda topic, data: events.append((topic, data)))
    # Schedule for 1 second ago so the first tick claims it
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    s.add_job("FIRED-ME", past, job_id="firetest")

    fired: list[dict] = []

    class _FakeResponse:
        status_code = 200
        text = "ok"

        def json(self):
            return {"result": {"status": {"state": "TASK_STATE_COMPLETED"}}}

    class _FakeClient:
        def __init__(self, *_a, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def post(self, url, headers=None, json=None):
            fired.append({"url": url, "json": json})
            return _FakeResponse()

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)

    await s.start()
    await _wait_until(lambda: fired and _settled(s))
    await s.stop()

    assert any("FIRED-ME" in str(c["json"]) for c in fired)
    # One-shot was deleted after firing
    assert s.list_jobs() == []

    # Fires route into a durable job session (ADR 0129), with provenance. A2A 1.0: contextId +
    # metadata live on the message (#477).
    call = next(c for c in fired if "FIRED-ME" in str(c["json"]))
    msg = call["json"]["params"]["message"]
    assert msg["contextId"].startswith("job:")
    assert msg["metadata"]["origin"] == "scheduler"

    bus = [d for (t, d) in events if t == "scheduler.fired"]
    assert bus and bus[0]["job_id"] == "firetest"
    assert bus[0]["prompt"] == "FIRED-ME"


@pytest.mark.asyncio
async def test_fire_failure_leaves_job_in_place(tmp_path, monkeypatch):
    """A 5xx HTTP response from /a2a must NOT delete the job.

    Regression guard for the round-2 review finding: previously,
    _tick() called _reschedule_or_delete in finally, which silently
    consumed one-shot jobs on transient failures. Now the job stays
    until delivery actually succeeds.
    """
    _fast_poll(monkeypatch)
    s = _make_scheduler(tmp_path)
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    s.add_job("DURABLE", past, job_id="firetest")
    posts: list[int] = []

    class _FakeResponse:
        status_code = 503
        text = "service unavailable"

    class _FakeClient:
        def __init__(self, *_a, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def post(self, url, headers=None, json=None):
            posts.append(1)
            return _FakeResponse()

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)

    await s.start()
    await _wait_until(lambda: posts and _settled(s))  # the failed fire has settled
    await s.stop()

    # Job survives the failed fire, will be retried on the next tick.
    assert len(s.list_jobs()) == 1
    assert s.list_jobs()[0].id == "firetest"


@pytest.mark.asyncio
async def test_fire_returns_bool(tmp_path, monkeypatch):
    """``_fire`` is the success/failure signal feeding the
    reschedule decision in ``_tick``. Lock the contract."""
    s = _make_scheduler(tmp_path)
    job = s.add_job("hi", "0 9 * * *", job_id="x")

    class _OkResponse:
        status_code = 200
        text = "ok"

        def json(self):
            return {"result": {"status": {"state": "TASK_STATE_COMPLETED"}}}

    class _ErrResponse:
        status_code = 500
        text = "boom"

    class _FakeClient:
        def __init__(self, response):
            self._response = response

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def post(self, *_a, **_kw):
            return self._response

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_OkResponse()))
    assert await s._fire(job) is True

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_ErrResponse()))
    assert await s._fire(job) is False


# ── backend selection: the bundled LocalScheduler is the only backend ────────


def test_build_scheduler_returns_local(monkeypatch):
    """The scheduler is always the bundled LocalScheduler (the remote Workstacean
    backend was removed). Stale SCHEDULER_BACKEND/WORKSTACEAN_* env vars are ignored."""
    import server
    from graph.config import LangGraphConfig
    from scheduler import LocalScheduler

    cfg = LangGraphConfig()  # scheduler_enabled defaults True
    monkeypatch.delenv("SCHEDULER_DISABLED", raising=False)
    # Leftover Workstacean env from an old deploy must not change anything.
    monkeypatch.setenv("SCHEDULER_BACKEND", "workstacean")
    monkeypatch.setenv("WORKSTACEAN_API_BASE", "https://example.com")
    monkeypatch.setenv("WORKSTACEAN_API_KEY", "k")

    assert isinstance(server._build_scheduler(cfg), LocalScheduler)


def test_build_scheduler_disabled_returns_none(monkeypatch):
    import server
    from graph.config import LangGraphConfig

    cfg = LangGraphConfig()
    monkeypatch.setenv("SCHEDULER_DISABLED", "1")
    assert server._build_scheduler(cfg) is None


# ── A2A 1.0 loopback wire shape (#477) ───────────────────────────────────────


class _CaptureClient:
    """Stub for httpx.AsyncClient that records the single POST _fire makes."""

    def __init__(self):
        self.url = self.headers = self.json = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        self.url, self.headers, self.json = url, headers, json
        return _FakeResponse()


@pytest.mark.asyncio
async def test_fire_emits_a2a_1_0_wire_shape(tmp_path, monkeypatch):
    """_fire must POST the A2A 1.0 shape (the sidecar's a2a-sdk 1.1 handler
    rejects 0.3): A2A-Version header, SendMessage, ROLE_USER, parts:[{text}],
    contextId + metadata ON the message. Regresses #477."""
    import httpx

    cap = _CaptureClient()
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: cap)

    s = _make_scheduler(tmp_path)
    job = s.add_job("do the thing", "0 9 * * *")
    assert await s._fire(job) is True

    assert cap.headers["A2A-Version"] == "1.0"
    assert cap.url.endswith("/a2a")

    body = cap.json
    assert body["method"] == "SendMessage"  # not 0.3 "message/send"
    assert "contextId" not in body["params"]  # moved onto the message
    msg = body["params"]["message"]
    assert msg["role"] == "ROLE_USER"  # not "user"
    # A2A 1.0 part shape ({text}, not {kind:text}); the prompt now carries a wake-framing
    # header (ADR 0079) so the agent orients on why it's awake, then the original prompt.
    assert len(msg["parts"]) == 1 and set(msg["parts"][0]) == {"text"}
    assert msg["parts"][0]["text"].endswith("do the thing")
    assert "Autonomous wake — scheduled run" in msg["parts"][0]["text"]
    # #5786: the plain scheduled-run header keeps its prefix, stays one bracketed header,
    # and tells the agent the job prompt is its only standing instruction and to re-check
    # the source of truth before reporting anything as still open.
    text = msg["parts"][0]["text"]
    header, _, rest = text.partition("\n\n")
    assert header.startswith("[Autonomous wake — scheduled run.")
    assert header.endswith("then:]") and header.count("]") == 1
    assert rest == "do the thing"
    assert "The job prompt below is your only standing instruction" in header
    assert "notes from earlier runs are history, not rules" in header
    assert "Do the job once, then give your final answer" in header
    assert "Before reporting an item as still open or unchanged, re-check its source of truth" in header
    assert msg["contextId"] == job.context_id
    assert msg["metadata"]["scheduler_job_id"] == job.id
    assert msg["metadata"]["origin"] == "scheduler"


@pytest.mark.asyncio
async def test_self_improvement_fire_preserves_slash_command(tmp_path, monkeypatch):
    """The bounded reviewer command must stay at byte zero through scheduler wake framing."""
    import httpx

    cap = _CaptureClient()
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: cap)
    scheduler = _make_scheduler(tmp_path)
    job = scheduler.add_job(
        "/self-improve\nreview data",
        "0 9 * * *",
        job_id="self-improvement-session-42-1",
        context_id="session-42",
    )
    assert await scheduler._fire(job) is True
    assert cap.json["params"]["message"]["parts"][0]["text"] == "/self-improve\nreview data"


@pytest.mark.asyncio
async def test_schedule_task_dedupes_identical_jobs(tmp_path):
    """schedule_task must not create a second job identical to an active one
    (same prompt + schedule) — the common cause of scheduled-task spam."""
    from tools.lg_tools import _build_scheduler_tools

    sched = _make_scheduler(tmp_path)
    tools = {t.name: t for t in _build_scheduler_tools(sched)}
    schedule = tools["schedule_task"]

    r1 = await schedule.ainvoke({"prompt": "summarize logs", "when": "0 * * * *"})
    assert "Scheduled job" in r1
    r2 = await schedule.ainvoke({"prompt": "summarize logs", "when": "0 * * * *"})
    assert "Already scheduled" in r2 and "duplicate" in r2
    assert len(sched.list_jobs()) == 1

    # A different schedule for the same prompt is NOT a duplicate.
    r3 = await schedule.ainvoke({"prompt": "summarize logs", "when": "0 9 * * *"})
    assert "Scheduled job" in r3
    assert len(sched.list_jobs()) == 2


@pytest.mark.asyncio
async def test_slow_fire_not_refired_while_in_flight(tmp_path, monkeypatch):
    """A scheduled turn that runs longer than the poll interval must fire ONCE.

    message/send blocks until the turn is terminal, so a multi-tick turn would
    otherwise be re-claimed every tick and fire repeatedly (the duplicate
    scheduled-turn / spam bug). The in-flight guard prevents re-claiming.
    """
    _fast_poll(monkeypatch)
    s = _make_scheduler(tmp_path)
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    s.add_job("SLOW", past, job_id="slow")  # one-shot, already due

    calls: list[int] = []

    class _SlowClient:
        def __init__(self, *_a, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append(1)
            await asyncio.sleep(0.3)  # turn spans ~6 (50ms) poll ticks

            class _R:
                status_code = 200
                text = "ok"

                def json(self):
                    return {"result": {"status": {"state": "TASK_STATE_COMPLETED"}}}

            return _R()

    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _SlowClient)

    await s.start()
    await _wait_until(lambda: calls and _settled(s))  # several ticks elapse during the single slow turn
    await asyncio.sleep(0.15)  # a few more ticks after it lands: still nothing to re-claim
    await s.stop()

    assert len(calls) == 1  # fired once, not once-per-tick
    assert s.list_jobs() == []  # one-shot deleted after the turn finally landed


def test_per_job_timezone_evaluates_cron_in_that_zone(tmp_path):
    """A cron with a timezone fires at local wall-clock time, stored as UTC."""
    from zoneinfo import ZoneInfo

    s = _make_scheduler(tmp_path)
    job = s.add_job("noon in chicago", "0 12 * * *", job_id="tz", timezone="America/Chicago")
    assert job.timezone == "America/Chicago"
    # next_fire is stored UTC; converted back to Chicago it must be 12:00 local.
    nf_local = datetime.fromisoformat(job.next_fire).astimezone(ZoneInfo("America/Chicago"))
    assert nf_local.hour == 12 and nf_local.minute == 0
    # Round-trips through the DB.
    assert s.list_jobs()[0].timezone == "America/Chicago"


def test_invalid_timezone_raises(tmp_path):
    s = _make_scheduler(tmp_path)
    with pytest.raises(ValueError, match="invalid timezone"):
        s.add_job("x", "0 9 * * *", job_id="bad", timezone="Mars/Phobos")


def test_no_timezone_defaults_to_utc(tmp_path):
    from zoneinfo import ZoneInfo

    s = _make_scheduler(tmp_path)
    job = s.add_job("noon utc", "0 12 * * *", job_id="utc")
    assert job.timezone is None
    nf_utc = datetime.fromisoformat(job.next_fire).astimezone(ZoneInfo("UTC"))
    assert nf_utc.hour == 12


# ── context_id / same-session resume (ADR 0053) ──────────────────────────────


class _CapClient:
    """Captures the JSON body of the single POST the scheduler fires."""

    posted: dict = {}

    def __init__(self, **_kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def post(self, _url, headers=None, json=None):  # noqa: A002
        _CapClient.posted = json or {}

        class _R:
            status_code = 200
            text = "ok"

            def json(self):
                return {"result": {"status": {"state": "TASK_STATE_COMPLETED"}}}

        return _R()


class TestContextId:
    def test_add_job_round_trips_context_id(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s.add_job("resume", "2099-01-01T00:00:00+00:00", job_id="j", context_id="chat-abc")
        assert s.list_jobs()[0].context_id == "chat-abc"

    def test_context_id_defaults_to_job_owner(self, tmp_path):
        s = _make_scheduler(tmp_path)
        s.add_job("plain", "2099-01-01T00:00:00+00:00", job_id="j")
        assert s.list_jobs()[0].context_id.startswith("job:")

    def test_migrates_pre_context_id_db(self, tmp_path):
        # Simulate a store created before the context_id column existed: rebuild
        # the table with the old shape, then a fresh instance runs the lazy
        # ALTER-TABLE migration on init.
        s = _make_scheduler(tmp_path)
        old_schema = (
            "DROP TABLE jobs;"
            "CREATE TABLE jobs (id TEXT PRIMARY KEY, prompt TEXT NOT NULL, "
            "schedule TEXT NOT NULL, agent_name TEXT NOT NULL, next_fire TEXT NOT NULL, "
            "last_fire TEXT, enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, "
            "timezone TEXT);"
        )
        db = sqlite3.connect(str(s.path))
        db.executescript(old_schema)
        db.execute(
            "INSERT INTO jobs (id, prompt, schedule, agent_name, next_fire, enabled, created_at) "
            "VALUES ('old', 'p', '0 9 * * *', 'gina-test', '2099-01-01T00:00:00+00:00', 1, "
            "'2026-01-01T00:00:00+00:00')"
        )
        db.commit()
        db.close()

        s2 = _make_scheduler(tmp_path)
        jobs = s2.list_jobs()
        assert len(jobs) == 1 and jobs[0].context_id.startswith("job:")
        s2.add_job("new", "2099-01-02T00:00:00+00:00", job_id="new", context_id="chat-x")
        got = {j.id: j for j in s2.list_jobs()}
        assert got["new"].context_id == "chat-x"

    @pytest.mark.asyncio
    async def test_fire_routes_to_job_context_id(self, tmp_path, monkeypatch):
        import httpx

        s = _make_scheduler(tmp_path)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _CapClient())

        soon = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
        scoped = s.add_job("resume me", soon, job_id="scoped", context_id="chat-abc")
        assert await s._fire(scoped) is True
        assert _CapClient.posted["params"]["message"]["contextId"] == "chat-abc"

        plain = s.add_job("plain", soon, job_id="plain")
        await s._fire(plain)
        assert _CapClient.posted["params"]["message"]["contextId"] == plain.context_id


class TestRenameDoesNotOrphanJobs:
    """#2382 — the scheduler was keyed TWICE by the agent's editable display name: the
    jobs.db path segment, and an `agent_name` column every query filters on. Renaming an
    agent therefore pointed it at a brand-new empty database AND, even aimed back at the
    right file, would have shown an empty schedule. Nothing was deleted — a real member here
    ended up with `scheduler/myagent/` sitting beside `scheduler/protoEngineer/`."""

    def _instance_scheduler(self, root: Path, agent: str, monkeypatch) -> LocalScheduler:
        """A scheduler on the DEFAULT per-instance path (no db_dir override)."""
        import scheduler.local as sl

        monkeypatch.setattr(
            "infra.paths.instance_paths",
            lambda: type("P", (), {"store": lambda _s, n: root / n})(),
        )
        assert sl._resolve_db_path  # the path under test
        return LocalScheduler(agent_name=agent, invoke_url="http://127.0.0.1:7870", db_dir=None)

    def test_a_rename_keeps_the_same_store_and_the_jobs_in_it(self, tmp_path, monkeypatch):
        before = self._instance_scheduler(tmp_path, "traderAgent", monkeypatch)
        before.add_job("weekly margin review", "0 9 * * 1")
        assert before.path == tmp_path / "scheduler" / "agent" / "jobs.db"

        # Rename the agent → same store, and the job is still listed (it was written under
        # the old name, so the row re-key is what makes it visible).
        after = self._instance_scheduler(tmp_path, "merchantAgent", monkeypatch)
        assert after.path == before.path
        jobs = after.list_jobs()
        assert [j.prompt for j in jobs] == ["weekly margin review"]
        assert jobs[0].agent_name == "merchantAgent"

    def test_an_existing_name_keyed_store_is_adopted_in_place(self, tmp_path, monkeypatch):
        """Existing installs keep their schedule: the private dir can only hold THIS agent's
        store, so a lone name-keyed one is it — used as-is, no move."""
        legacy = tmp_path / "scheduler" / "protoEngineer"
        legacy.mkdir(parents=True)
        (tmp_path / "scheduler" / "myagent").mkdir()  # empty leftover from an earlier rename
        seeded = LocalScheduler(
            agent_name="protoEngineer", invoke_url="http://127.0.0.1:7870", db_dir=tmp_path / "scheduler"
        )
        seeded.add_job("nightly sweep", "0 2 * * *")
        assert seeded.path == legacy / "jobs.db"

        # A fresh boot on the fixed code adopts it — the empty dir must not make it ambiguous.
        s = self._instance_scheduler(tmp_path, "protoEngineer", monkeypatch)
        assert s.path == legacy / "jobs.db"
        assert [j.prompt for j in s.list_jobs()] == ["nightly sweep"]

    def test_two_real_stores_start_clean_and_say_so(self, tmp_path, monkeypatch, caplog):
        """Guessing between two schedules would silently resurrect (or bury) the wrong one."""
        for name in ("traderAgent", "merchantBot"):
            LocalScheduler(agent_name=name, invoke_url="http://127.0.0.1:7870", db_dir=tmp_path / "scheduler").add_job(
                f"{name} job", "0 9 * * *"
            )

        with caplog.at_level("WARNING"):
            s = self._instance_scheduler(tmp_path, "merchantAgent", monkeypatch)
        assert s.path == tmp_path / "scheduler" / "agent" / "jobs.db"
        assert s.list_jobs() == []
        assert "traderAgent" in caplog.text and "merchantBot" in caplog.text

    def test_a_configured_dir_stays_namespaced_by_name(self, tmp_path):
        """SCHEDULER_DB_DIR / db_dir may be shared by several agents on purpose — a constant
        segment there would have them all open one jobs.db."""
        a = LocalScheduler(agent_name="one", invoke_url="http://x", db_dir=tmp_path)
        b = LocalScheduler(agent_name="two", invoke_url="http://x", db_dir=tmp_path)
        assert a.path == tmp_path / "one" / "jobs.db"
        assert b.path == tmp_path / "two" / "jobs.db"

    def test_rows_written_under_an_old_name_are_adopted(self, tmp_path):
        """The row half of the bug, isolated from the path half: every query filters
        `WHERE agent_name = ?`, so rows stored under a previous display name are invisible
        even when the store path is already correct. Uses a configured dir so the path is
        held constant and only the re-key is under test."""
        db_dir = tmp_path / "shared"
        seeded = LocalScheduler(agent_name="traderAgent", invoke_url="http://x", db_dir=db_dir)
        job = seeded.add_job("weekly margin review", "0 9 * * 1")

        # Same file, opened by the renamed agent (the path segment is the old name on disk).
        renamed = LocalScheduler(agent_name="merchantAgent", invoke_url="http://x", db_dir=db_dir)
        renamed.path = seeded.path
        renamed._init_db()

        assert [j.prompt for j in renamed.list_jobs()] == ["weekly margin review"]
        # …and addressable, not merely listed: cancel filters on agent_name too.
        assert renamed.cancel_job(job.id) is True


# ── Fire outcome + backoff (#3376) ──────────────────────────────────────────
# A fire used to be judged on its HTTP status alone, but A2A answers 200 for a
# turn that FAILED. A real job ran broken for six days logging "fired job …"
# every time, and nothing anywhere disagreed.


def _failed_body(text: str = "No module named 'observability.audit'") -> dict:
    """The shape a genuinely failed turn comes back as — taken from a real
    a2a-tasks row, not invented."""
    return {
        "result": {
            "status": {
                "state": "TASK_STATE_FAILED",
                "message": {"role": "ROLE_AGENT", "parts": [{"text": f"**Error:** {text}"}]},
            }
        }
    }


class TestA2ATurnFailure:
    def test_completed_task_is_success(self):
        from scheduler.local import _a2a_turn_failure

        assert _a2a_turn_failure({"result": {"status": {"state": "TASK_STATE_COMPLETED"}}}) == ""

    def test_failed_task_reports_the_agents_own_error_text(self):
        """ "TASK_STATE_FAILED" is not actionable; the error inside it is."""
        from scheduler.local import _a2a_turn_failure

        assert "observability.audit" in _a2a_turn_failure(_failed_body())

    def test_failed_task_without_a_message_falls_back_to_the_state(self):
        from scheduler.local import _a2a_turn_failure

        assert _a2a_turn_failure({"result": {"status": {"state": "TASK_STATE_FAILED"}}}) == "TASK_STATE_FAILED"

    def test_jsonrpc_envelope_error_is_a_failure(self):
        from scheduler.local import _a2a_turn_failure

        assert "boom" in _a2a_turn_failure({"error": {"code": -32000, "message": "boom"}})

    def test_the_a2a_1_0_task_envelope_is_read(self):
        """THE live miss (2026-10-16): the scheduler's ``A2A-Version: 1.0`` SendMessage
        answers ``{"result": {"task": Task}}``. Reading only ``result.status`` judged a
        turn whose model stream died mid-turn a success."""
        from scheduler.local import _a2a_turn_failure

        body = {"result": {"task": _failed_body("ReadError: stream reset")["result"]}}
        assert "stream reset" in _a2a_turn_failure(body)

    def test_a_completed_task_envelope_is_success(self):
        from scheduler.local import _a2a_turn_failure

        assert _a2a_turn_failure({"result": {"task": {"status": {"state": "TASK_STATE_COMPLETED"}}}}) == ""

    def test_a_bare_message_reply_is_success(self):
        """SendMessage's other oneof arm — a direct Message, no task — carries no state."""
        from scheduler.local import _a2a_turn_failure

        assert _a2a_turn_failure({"result": {"message": {"role": "ROLE_AGENT", "parts": [{"text": "hi"}]}}}) == ""

    @pytest.mark.parametrize("body", [None, "", [], {}, {"result": "not-a-dict"}, {"result": {}}])
    def test_unparseable_bodies_count_as_SUCCESS(self, body):
        """This feeds a backoff. Guessing "failed" from an unfamiliar shape would
        throttle healthy jobs, so anything we can't read is treated as fine."""
        from scheduler.local import _a2a_turn_failure

        assert _a2a_turn_failure(body) == ""


class TestFireOutcomeTracking:
    def _job(self, s: LocalScheduler, schedule: str = "0 14 * * *"):
        return s.add_job(prompt="drift check", schedule=schedule)

    def _row(self, s: LocalScheduler, job_id: str):
        db = sqlite3.connect(str(s.path))
        db.row_factory = sqlite3.Row
        try:
            return db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        finally:
            db.close()

    @pytest.mark.asyncio
    async def test_a_200_with_a_failed_task_is_recorded_as_a_failure(self, tmp_path, monkeypatch):
        """THE regression: six broken runs were logged as successes."""
        import httpx

        s = _make_scheduler(tmp_path)
        job = self._job(s)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200, payload=_failed_body())))

        assert await s._fire(job) is True  # still DELIVERED — the POST worked
        row = self._row(s, job.id)
        assert row["consecutive_failures"] == 1
        assert "observability.audit" in row["last_error"]

    @pytest.mark.asyncio
    async def test_a_failed_task_in_the_1_0_envelope_is_recorded_as_a_failure(self, tmp_path, monkeypatch, caplog):
        """The wire shape a real fire gets — the regression above passed only because
        its fixture used the stored-task shape, never what SendMessage returns."""
        import httpx

        s = _make_scheduler(tmp_path)
        job = self._job(s)
        body = {"result": {"task": {"id": "t-1", **_failed_body("ReadError: stream reset")["result"]}}}
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200, payload=body)))

        with caplog.at_level("ERROR", logger="scheduler.local"):
            assert await s._fire(job) is True
        row = self._row(s, job.id)
        assert row["consecutive_failures"] == 1
        assert "stream reset" in row["last_error"]
        assert row["last_ok"] is None
        assert "turn FAILED" in caplog.text

    @pytest.mark.asyncio
    async def test_a_canceled_turn_records_no_outcome(self, tmp_path, monkeypatch):
        """An operator's Stop is not a failure (no backoff after three Stops) and not a
        success (a real failure streak isn't reset): the row is left exactly as it was."""
        import httpx

        s = _make_scheduler(tmp_path)
        job = self._job(s)
        failed = {"result": {"task": {"id": "t-1", **_failed_body("boom")["result"]}}}
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200, payload=failed)))
        assert await s._fire(job) is True
        before = self._row(s, job.id)
        assert before["consecutive_failures"] == 1

        canceled = {"result": {"task": {"id": "t-2", "status": {"state": "TASK_STATE_CANCELED"}}}}
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200, payload=canceled)))
        for _ in range(3):
            assert await s._fire(job) is True
        after = self._row(s, job.id)
        assert after["consecutive_failures"] == 1
        assert after["last_error"] == before["last_error"]
        assert after["last_ok"] is None

    @pytest.mark.asyncio
    async def test_success_resets_the_streak(self, tmp_path, monkeypatch):
        """A job that recovers is immediately back on its normal cadence."""
        import httpx

        s = _make_scheduler(tmp_path)
        job = self._job(s)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200, payload=_failed_body())))
        await s._fire(job)
        await s._fire(job)
        assert self._row(s, job.id)["consecutive_failures"] == 2

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))
        await s._fire(job)
        row = self._row(s, job.id)
        assert row["consecutive_failures"] == 0
        assert row["last_error"] is None
        assert row["last_ok"]

    @pytest.mark.asyncio
    async def test_backoff_pushes_the_next_fire_out_after_a_streak(self, tmp_path, monkeypatch):
        """Past the threshold a broken job stops burning a whole turn every day."""
        import httpx

        from scheduler.local import BACKOFF_AFTER_FAILURES

        s = _make_scheduler(tmp_path)
        job = self._job(s, schedule="0 14 * * *")
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200, payload=_failed_body())))

        for _ in range(BACKOFF_AFTER_FAILURES - 1):
            await s._fire(job)
        before = self._row(s, job.id)["next_fire"]

        await s._fire(job)  # crosses the threshold
        after = self._row(s, job.id)["next_fire"]
        assert parse_iso_to_utc(after) > parse_iso_to_utc(before), "the streak must delay the next fire"

    @pytest.mark.asyncio
    async def test_backoff_is_capped(self, tmp_path, monkeypatch):
        """A long outage must not drift a daily job into firing once a year — and a
        job that quietly stops retrying is its own kind of silent failure."""
        import httpx

        from scheduler.local import MAX_BACKOFF_SLOTS

        s = _make_scheduler(tmp_path)
        job = self._job(s, schedule="0 14 * * *")
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200, payload=_failed_body())))

        # Drive the streak far past the cap, then measure ONE more step. The cap bounds a
        # SINGLE backoff, so a single step is the only thing that can demonstrate it.
        for _ in range(25):
            job = s.get_job(job.id) or job
            await s._fire(job)

        before = parse_iso_to_utc(self._row(s, job.id)["next_fire"])
        job = s.get_job(job.id) or job
        await s._fire(job)
        step = parse_iso_to_utc(self._row(s, job.id)["next_fire"]) - before

        # Daily cron ⇒ one slot is one day. Both bounds matter and neither is free:
        # without `min(..., MAX_BACKOFF_SLOTS)` the 26th failure would advance
        # 2**23 days, and a job that stops moving has quietly stopped retrying.
        assert step.days <= MAX_BACKOFF_SLOTS, f"backoff ran away: {step}"
        assert step > timedelta(0), "a backed-off job must still retry"

        # (The previous version asserted a CUMULATIVE gap against `MAX_BACKOFF_SLOTS * 25`
        # — the per-call bound times the loop count — which restates the loop and holds
        # however large the cap is. It could not fail, so it protected nothing.)

    @pytest.mark.asyncio
    async def test_a_failing_job_is_never_disabled(self, tmp_path, monkeypatch):
        """Backoff, not a circuit breaker: the failure that motivated this was a
        transient backend outage, and silently switching off a job the operator
        depends on is worse than a slow retry."""
        import httpx

        s = _make_scheduler(tmp_path)
        job = self._job(s)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200, payload=_failed_body())))
        for _ in range(10):
            job = s.get_job(job.id) or job
            await s._fire(job)

        row = self._row(s, job.id)
        assert row is not None, "the job must still exist"
        assert bool(row["enabled"]) is True


class TestBackoffFromPostClaimNextFire:
    """#3381: a cron row is advanced to its next slot at CLAIM time (``_tick`` calls
    ``_reschedule_or_delete`` before firing), so the failure backoff must base its delay
    on the PERSISTED post-claim ``next_fire`` — not the stale pre-claim snapshot the fire
    carries. Basing it on the snapshot made the first eligible backoff a no-op (it
    recomputed the slot the claim had already scheduled) and every later delay one slot
    short, so the deferred-slot count never matched the log.

    These cases drive the production sequence claim → reschedule → fire → settle against a
    persisted DB row. The ``#3376`` backoff tests above call ``_fire(job)`` in isolation,
    which skips the claim-time advance and so can never surface this timing bug.
    """

    HOURLY = "0 * * * *"  # top of every hour ⇒ one slot == one hour

    def _row(self, s: LocalScheduler, job_id: str):
        db = sqlite3.connect(str(s.path))
        db.row_factory = sqlite3.Row
        try:
            return db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        finally:
            db.close()

    def _pin_next_fire(self, s: LocalScheduler, job_id: str, when: datetime) -> None:
        db = sqlite3.connect(str(s.path))
        try:
            db.execute("UPDATE jobs SET next_fire = ? WHERE id = ?", (when.isoformat(), job_id))
            db.commit()
        finally:
            db.close()

    async def _claim_fire_settle(self, s: LocalScheduler, now: datetime) -> None:
        """One production tick at a fixed ``now``: claim due jobs, advance cron rows at
        claim time, then fire + settle — exactly what ``_tick`` does, minus the poll
        loop's wall clock and off-loop task spawn (awaited inline so the settle lands)."""
        for job in s._claim_due_jobs(now):
            s._inflight_ids.add(job.id)
            cron = is_cron(job.schedule)
            message_id = s._claim_occurrence(job, advance_at=now)
            assert message_id
            s._claimed_messages[job.id] = message_id
            await s._fire_and_settle(job, cron)

    @pytest.mark.asyncio
    async def test_streak_defers_the_exact_logged_slots_beyond_the_claimed_slot(self, tmp_path, monkeypatch):
        """The 3rd consecutive failure (first past ``BACKOFF_AFTER_FAILURES``) must defer
        ONE slot beyond the already-claimed next slot, and the 4th must defer TWO."""
        import httpx

        from scheduler.local import BACKOFF_AFTER_FAILURES

        # The hour-by-hour timeline below assumes the 3rd fire is the first to back off.
        assert BACKOFF_AFTER_FAILURES == 3

        s = _make_scheduler(tmp_path)
        s.add_job("hourly sweep", self.HOURLY, job_id="hb")
        # Pin the row to a known slot so every claim timestamp below is deterministic.
        self._pin_next_fire(s, "hb", datetime(2026, 1, 1, 0, 0, tzinfo=UTC))
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200, payload=_failed_body())))

        # Rounds 1 & 2 fail below the threshold — no backoff, so each claim just rolls the
        # row to the next hourly slot (00:00 → 01:00 → 02:00).
        await self._claim_fire_settle(s, datetime(2026, 1, 1, 0, 0, tzinfo=UTC))
        await self._claim_fire_settle(s, datetime(2026, 1, 1, 1, 0, tzinfo=UTC))
        assert self._row(s, "hb")["consecutive_failures"] == 2
        assert self._row(s, "hb")["next_fire"] == "2026-01-01T02:00:00+00:00"

        # Round 3: claim at 02:00 advances the row to 03:00 (the already-claimed next slot),
        # then the fire fails with streak 3 ⇒ 1 backoff slot. The delay must land BEYOND
        # 03:00, at 04:00 — the stale-base bug recomputed 03:00 and deferred nothing.
        await self._claim_fire_settle(s, datetime(2026, 1, 1, 2, 0, tzinfo=UTC))
        row = self._row(s, "hb")
        assert row["consecutive_failures"] == 3
        assert row["next_fire"] == "2026-01-01T04:00:00+00:00", "1-slot backoff must defer past the claimed slot"

        # Round 4: claim at 04:00 advances to 05:00, fire fails with streak 4 ⇒ 2 backoff
        # slots. Deferring the EXACT logged count past the claimed slot lands at 07:00.
        await self._claim_fire_settle(s, datetime(2026, 1, 1, 4, 0, tzinfo=UTC))
        row = self._row(s, "hb")
        assert row["consecutive_failures"] == 4
        assert row["next_fire"] == "2026-01-01T07:00:00+00:00", "2-slot backoff must defer exactly two slots"

    @pytest.mark.asyncio
    async def test_successful_cron_claim_advances_exactly_one_slot(self, tmp_path, monkeypatch):
        """A cron fire that SUCCEEDS still lands on the ordinary next slot — the backoff
        path (and its post-claim base) must not touch a healthy job's cadence."""
        import httpx

        s = _make_scheduler(tmp_path)
        s.add_job("hourly sweep", self.HOURLY, job_id="ok")
        self._pin_next_fire(s, "ok", datetime(2026, 1, 1, 0, 0, tzinfo=UTC))
        # Default payload is a COMPLETED task ⇒ a successful turn.
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))

        await self._claim_fire_settle(s, datetime(2026, 1, 1, 0, 0, tzinfo=UTC))

        row = self._row(s, "ok")
        assert row["consecutive_failures"] == 0
        assert row["next_fire"] == "2026-01-01T01:00:00+00:00"  # one slot, no backoff

    @pytest.mark.asyncio
    async def test_one_shot_deleted_through_the_claim_path(self, tmp_path, monkeypatch):
        """One-shot behaviour is untouched by the cron backoff fix: a delivered one-shot
        is deleted through the same claim → fire → settle path — no reschedule, no
        backoff (the ``is_cron`` guard keeps the post-claim base out of the one-shot
        path entirely)."""
        import httpx

        s = _make_scheduler(tmp_path)
        past = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        s.add_job("one and done", past.isoformat(), job_id="os")
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(_FakeResponse(200)))

        await self._claim_fire_settle(s, datetime(2026, 1, 1, 0, 0, tzinfo=UTC))

        assert self._row(s, "os") is None  # fired once, removed


@pytest.mark.asyncio
@pytest.mark.parametrize("cron", [False, True])
async def test_accepted_timeout_quarantines_across_ticks_and_restart(tmp_path, monkeypatch, cron):
    """The receiver keeps running after its unary caller loses the response."""
    import httpx

    events = []
    s = _make_scheduler(tmp_path, event_publish=lambda t, d: events.append((t, d)))
    past = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()
    job = s.add_job("slow accepted turn", "* * * * *" if cron else past, job_id="slow")
    with s._connect() as db:
        db.execute("UPDATE jobs SET next_fire = ? WHERE id = ?", (past, job.id))
    accepted = []
    receiver_done = asyncio.Event()

    async def receiver():
        await receiver_done.wait()

    running = []

    class AcceptedClient(_FakeClient):
        async def post(self, url, headers=None, json=None):
            accepted.append(json["params"]["message"]["messageId"])
            running.append(asyncio.create_task(receiver()))
            with s._connect() as db:
                claim = db.execute("SELECT * FROM occurrences").fetchone()
                assert claim["message_id"] == accepted[-1]
                assert claim["next_fire"] == past
                assert claim["state"] == "claimed"
            raise httpx.ReadTimeout("accepted but response took too long")

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: AcceptedClient(None))
    try:
        await s._tick()
        await asyncio.gather(*s._fire_tasks)
        assert not running[0].done()
        for _ in range(3):
            await s._tick()
        restarted = _make_scheduler(tmp_path)
        restarted._recover_missed_fires()
        # Even cron's next slot remains fenced by its unresolved predecessor.
        assert restarted._claim_due_jobs(datetime.now(UTC) + timedelta(days=2)) == []
        await restarted._tick()
        assert len(accepted) == 1
        stored = restarted.get_job(job.id)
        assert stored.last_error == "delivery unknown; not automatically retried"
        assert stored.consecutive_failures == stored.fire_count == 0
        assert stored.last_ok is None
        assert "turn.finished" not in [t for t, _ in events]
        with restarted._connect() as db:
            assert db.execute("SELECT state FROM occurrences").fetchone()["state"] == "unknown"
    finally:
        receiver_done.set()
        await asyncio.gather(*running)


@pytest.mark.asyncio
async def test_claim_persistence_failure_prevents_send(tmp_path, monkeypatch):
    import httpx

    s = _make_scheduler(tmp_path)
    s.add_job("must not send", (datetime.now(UTC) - timedelta(seconds=1)).isoformat())
    with s._connect() as db:
        db.execute("CREATE TRIGGER reject_claim BEFORE INSERT ON occurrences "
                   "BEGIN SELECT RAISE(ABORT, 'disk unavailable'); END")
    calls = []
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: calls.append(kw))
    await s._tick()
    assert not s._fire_tasks
    assert calls == []
    assert s.list_jobs()[0].last_error is None


@pytest.mark.asyncio
@pytest.mark.platform_sensitive
@pytest.mark.parametrize("error_code,winerror", [
    (errno.ECONNREFUSED, None), (10061, None),
    (errno.EINVAL, 10061), (errno.EINVAL, 1225),
])
async def test_connection_refusal_retries_same_message_identity(tmp_path, monkeypatch, error_code, winerror):
    import httpx

    s = _make_scheduler(tmp_path)
    job = s.add_job("retry", (datetime.now(UTC) - timedelta(seconds=1)).isoformat())
    messages = []

    class RefusedThenOK(_FakeClient):
        async def post(self, url, headers=None, json=None):
            messages.append(json["params"]["message"]["messageId"])
            if len(messages) == 1:
                # Model both Winsock and proactor ConnectEx on every host.
                cause = OSError(error_code, "refused")
                if winerror is not None:
                    cause.winerror = winerror
                raise httpx.ConnectError("refused") from cause
            return _FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: RefusedThenOK(None))
    await s._tick()
    await asyncio.gather(*s._fire_tasks)
    assert s.get_job(job.id).last_error is None
    with s._connect() as db:
        assert db.execute("SELECT state FROM occurrences").fetchone()["state"] == "retryable"
    await s._tick()
    await asyncio.gather(*s._fire_tasks)
    assert len(messages) == 2 and messages[0] == messages[1]
    assert s.get_job(job.id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["update", "replace", "cancel"])
@pytest.mark.parametrize("failed", [False, True])
async def test_late_result_does_not_modify_new_wait_occurrence(tmp_path, monkeypatch, replacement, failed):
    import httpx

    s = _make_scheduler(tmp_path)
    job = s.add_job("old", (datetime.now(UTC) - timedelta(seconds=1)).isoformat(), job_id="wait:chat")
    entered, release = asyncio.Event(), asyncio.Event()

    class SlowClient(_FakeClient):
        async def post(self, *args, **kwargs):
            entered.set()
            await release.wait()
            return _FakeResponse(payload=_failed_body("late failure") if failed else None)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: SlowClient(None))
    await s._tick()
    await entered.wait()
    if replacement == "update":
        s.update_job(job.id, "new", _FUTURE_ISO)
    else:
        s.cancel_job(job.id)
        if replacement == "replace":
            s.add_job("new", _FUTURE_ISO, job_id=job.id)
    before = s.get_job(job.id)
    release.set()
    await asyncio.gather(*s._fire_tasks)
    assert s.get_job(job.id) == before


@pytest.mark.asyncio
@pytest.mark.platform_sensitive
@pytest.mark.parametrize("error", ["connect", "connect_timeout", "read", "write",
                                  "invalid", "windows_timeout"])
async def test_unproven_transport_errors_are_not_retryable(tmp_path, monkeypatch, error):
    import httpx

    errors = {"connect": httpx.ConnectError, "connect_timeout": httpx.ConnectTimeout,
              "read": httpx.ReadTimeout, "write": httpx.WriteError}
    s = _make_scheduler(tmp_path)
    job = s.add_job("uncertain", (datetime.now(UTC) - timedelta(seconds=1)).isoformat())
    if error in {"invalid", "windows_timeout"}:
        cause = OSError(errno.EINVAL, "connection refused")
        if error == "windows_timeout":
            cause.winerror = 10060  # WSAETIMEDOUT is not proof of refusal.
        exc = httpx.ConnectError("connection refused")
        exc.__cause__ = cause
    else:
        exc = errors[error]("lost")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(None, raise_exc=exc))
    await s._tick()
    await asyncio.gather(*s._fire_tasks)
    assert s._claim_due_jobs(datetime.now(UTC)) == []
    assert s.get_job(job.id).last_error == "delivery unknown; not automatically retried"


@pytest.mark.asyncio
@pytest.mark.platform_sensitive
async def test_real_connection_refusal_is_retryable(tmp_path):
    """Exercise httpx/httpcore/anyio's real exception chain, not just a stub."""
    import socket

    # Reserve then close a loopback port: a still-bound, non-listening socket
    # can blackhole SYNs on macOS, which is correctly unknown rather than refused.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    s = _make_scheduler(tmp_path)
    s._invoke_url = f"http://127.0.0.1:{port}"
    # Windows can take several seconds to report a refused loopback connect.
    # A two-second deadline tests ConnectTimeout instead of ECONNREFUSED there.
    s._fire_timeout_s = 15
    job = s.add_job("refused", (datetime.now(UTC) - timedelta(seconds=1)).isoformat())
    await s._tick()
    await asyncio.gather(*s._fire_tasks)
    assert s.get_job(job.id).last_error is None
    with s._connect() as db:
        assert db.execute("SELECT state FROM occurrences").fetchone()["state"] == "retryable"
    assert [j.id for j in s._claim_due_jobs(datetime.now(UTC))] == [job.id]


@pytest.mark.asyncio
@pytest.mark.platform_sensitive
async def test_real_accepted_read_timeout_stays_quarantined_after_restart(tmp_path):
    """An HTTP receiver can keep running after the unary client's deadline."""
    accepted = []
    handlers = set()
    release = asyncio.Event()

    async def receive(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = next(int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n")
                          if line.lower().startswith(b"content-length:"))
            accepted.append(await reader.readexactly(length))
            await release.wait()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(receive, "127.0.0.1", 0)
    try:
        s = _make_scheduler(tmp_path)
        s._invoke_url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        s._fire_timeout_s = 0.5
        job = s.add_job("accepted", (datetime.now(UTC) - timedelta(seconds=1)).isoformat())
        await s._tick()
        await asyncio.gather(*s._fire_tasks)
        assert len(accepted) == 1
        assert handlers  # The receiver is still running after the client timed out.
        restarted = _make_scheduler(tmp_path)
        restarted._invoke_url = s._invoke_url
        for scheduler in (s, restarted):
            scheduler._recover_missed_fires()
            for _ in range(3):
                await scheduler._tick()
            assert not scheduler._fire_tasks
            stored = scheduler.get_job(job.id)
            assert stored.last_error == "delivery unknown; not automatically retried"
            assert stored.fire_count == stored.consecutive_failures == 0
            assert stored.last_ok is None
            with scheduler._connect() as db:
                assert db.execute("SELECT state FROM occurrences").fetchone()["state"] == "unknown"
        assert len(accepted) == 1
    finally:
        server.close()
        release.set()
        await asyncio.gather(*handlers)
        await server.wait_closed()


@pytest.mark.asyncio
async def test_local_dispatch_cancellation_leaves_unknown_claim(tmp_path, monkeypatch):
    import httpx

    events = []
    s = _make_scheduler(tmp_path, event_publish=lambda t, d: events.append(t))
    job = s.add_job("cancel client", (datetime.now(UTC) - timedelta(seconds=1)).isoformat())
    entered = asyncio.Event()

    class PendingClient(_FakeClient):
        async def post(self, *args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: PendingClient(None))
    await s._tick()
    await entered.wait()
    task = next(iter(s._fire_tasks))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert s.get_job(job.id).last_error == "delivery unknown; not automatically retried"
    assert s._claim_due_jobs(datetime.now(UTC)) == []
    assert "turn.finished" not in events
    assert s.cancel_job(job.id)
    assert s.get_job(job.id) is None


@pytest.mark.asyncio
async def test_late_cron_success_cannot_expire_replacement(tmp_path, monkeypatch):
    import httpx

    s = _make_scheduler(tmp_path)
    job = s.add_job("old", "* * * * *", job_id="replace-cron", max_fires=1)
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    with s._connect() as db:
        db.execute("UPDATE jobs SET next_fire = ? WHERE id = ?", (past, job.id))
    replacement = []

    class ReplacingClient(_FakeClient):
        async def post(self, *args, **kwargs):
            s.cancel_job(job.id)
            replacement.append(s.add_job("new", "* * * * *", job_id=job.id, max_fires=1))
            return _FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: ReplacingClient(None))
    await s._tick()
    await asyncio.gather(*s._fire_tasks)
    assert s.get_job(job.id) == replacement[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["claimed", "unknown"])
async def test_resume_cannot_bypass_unresolved_cron_generation(tmp_path, monkeypatch, state):
    import httpx

    s = _make_scheduler(tmp_path)
    past = datetime.now(UTC) - timedelta(days=4)
    job = s.add_job("uncertain cron", "* * * * *", job_id="resume")
    with s._connect() as db:
        db.execute("UPDATE jobs SET next_fire = ? WHERE id = ?", (past.isoformat(), job.id))
    job = s.get_job(job.id)
    assert s._claim_occurrence(job, advance_at=past)
    if state == "unknown":
        s._finish_dispatch(job, state)
    s.set_enabled(job.id, False)
    # Resume beyond BOTH timestamps in the original claim, while still overdue.
    resumed_slot = (past + timedelta(days=1)).isoformat()
    monkeypatch.setattr("scheduler.local._compute_next_fire", lambda *a, **kw: resumed_slot)
    resumed = s.set_enabled(job.id, True)
    assert resumed.next_fire == resumed_slot
    calls = []
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: calls.append(kw))
    for scheduler in (s, _make_scheduler(tmp_path)):
        scheduler._recover_missed_fires()
        assert scheduler.get_job(job.id) == resumed
        assert scheduler._claim_due_jobs(datetime.now(UTC)) == []
        assert scheduler._claim_occurrence(resumed) is None
        for _ in range(3):
            await scheduler._tick()
        assert scheduler.get_job(job.id).last_error == "delivery unknown; not automatically retried"
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["claimed", "unknown", "retryable", "settled"])
async def test_recreated_same_slot_has_independent_claim_and_settlement(tmp_path, monkeypatch, state):
    import httpx

    s = _make_scheduler(tmp_path)
    slot = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    old = s.add_job("old", slot, job_id="wait:same-slot")
    old_message = s._claim_occurrence(old)
    s._finish_dispatch(old, state)
    assert s.cancel_job(old.id)
    replacement = s.add_job("replacement", slot, job_id=old.id)
    assert replacement.created_at != old.created_at
    s = _make_scheduler(tmp_path)
    messages = []

    class ReplacementClient(_FakeClient):
        async def post(self, url, headers=None, json=None):
            messages.append(json["params"]["message"]["messageId"])
            before = s.get_job(old.id)
            # A late response for the canceled generation cannot settle this send.
            s._record_fire_outcome(old, failure="late failure")
            s._finish_dispatch(old, "settled")
            assert s.get_job(old.id) == before
            with s._connect() as db:
                claim = db.execute("SELECT * FROM occurrences WHERE created_at = ?",
                                   (replacement.created_at,)).fetchone()
                assert claim["state"] == "claimed"
            return _FakeResponse()

    if state in ("claimed", "unknown"):
        # The predecessor's claim carries no task handle, so it can never be
        # reconciled: it stays quarantined in its own, now orphaned, owner while
        # the replacement runs under a FRESH owner (ADR 0129 D6) — inheriting the
        # stuck owner would park every cancel-and-recreate behind it forever. An
        # ACCEPTED predecessor (persisted handle) DOES capture the replacement
        # behind the same owner until reconciliation settles it — covered by
        # test_job_session_migration.test_accepted_predecessor_captures_replacement_behind_same_owner.
        assert replacement.context_id != old.context_id
        assert replacement.context_id.startswith("job:")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: ReplacementClient(None))
    await s._tick()
    await asyncio.gather(*s._fire_tasks)
    assert len(messages) == 1
    assert messages[0] != old_message
    assert s.get_job(old.id) is None
    with s._connect() as db:
        claims = db.execute("SELECT * FROM occurrences ORDER BY created_at").fetchall()
        assert len(claims) == 2
        assert [c["message_id"] for c in claims] == [old_message, messages[0]]
        assert all(c["state"] == "settled" for c in claims)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("max_fires", [1, 2])
async def test_cron_resume_during_turn_preserves_settlement(tmp_path, monkeypatch, failed, max_fires):
    import httpx

    s = _make_scheduler(tmp_path)
    job = s.add_job("running cron", "* * * * *", max_fires=max_fires)
    with s._connect() as db:
        db.execute("UPDATE jobs SET next_fire = ? WHERE id = ?",
                   ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(), job.id))
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    class SlowClient(_FakeClient):
        async def post(self, *args, **kwargs):
            calls.append(1)
            entered.set()
            await release.wait()
            return _FakeResponse(payload=_failed_body("turn failed") if failed else None)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: SlowClient(None))
    await s._tick()
    await entered.wait()
    try:
        # Force resume to move beyond the post-claim slot without a wall-clock wait.
        for days in (1, 2):
            slot = (datetime.now(UTC) + timedelta(days=days)).isoformat()
            monkeypatch.setattr("scheduler.local._compute_next_fire", lambda *a, **kw: slot)
            s.set_enabled(job.id, False)
            assert s.set_enabled(job.id, True).next_fire == slot
        await s._tick()
        assert calls == [1]
    finally:
        release.set()
        await asyncio.gather(*s._fire_tasks)
    stored = s.get_job(job.id)
    if max_fires == 1:
        assert stored is None
    else:
        assert stored.fire_count == 1
        assert stored.next_fire == slot
        assert stored.consecutive_failures == int(failed)
        assert stored.last_error == ("**Error:** turn failed" if failed else None)
        assert bool(stored.last_ok) is not failed
    with s._connect() as db:
        assert db.execute("SELECT state FROM occurrences").fetchone()["state"] == "settled"
    await s._tick()
    assert calls == [1]


@pytest.mark.parametrize("expression", ["* 23/6 * * *", "59/15 23/6 * * *"])
def test_load_warns_once_per_ambiguous_job_without_changing_it(tmp_path, caplog, expression):
    scheduler = _make_scheduler(tmp_path)
    job = scheduler.add_job("legacy", "* 23/6 * * *", job_id="legacy-max-step")
    scheduler.add_job("valid", "23/6 * * * *", job_id="valid-minute-step")
    # Include paused jobs and multiple offending terms, still one warning per job.
    with sqlite3.connect(scheduler.path) as db:
        db.execute("UPDATE jobs SET schedule = ?, enabled = 0 WHERE id = ?", (expression, job.id))
        before = db.execute("SELECT * FROM jobs ORDER BY id").fetchall()
    caplog.clear()
    with caplog.at_level("WARNING", logger="scheduler.local"):
        loaded = _make_scheduler(tmp_path)
    warnings = [r for r in caplog.records if "ambiguous in cron" in r.message]
    assert len(warnings) == 1
    assert warnings[0].levelname == "WARNING"
    assert job.id in warnings[0].message
    assert "`*/6` for every 6 hours" in warnings[0].message
    assert "`23` for hour 23 only" in warnings[0].message
    with sqlite3.connect(loaded.path) as db:
        assert db.execute("SELECT * FROM jobs ORDER BY id").fetchall() == before
