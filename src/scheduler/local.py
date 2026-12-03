"""LocalScheduler — bundled sqlite + asyncio backend.

The scheduler backend. Every protoAgent instance gets a private ``jobs.db``
namespaced by ``AGENT_NAME`` so spinning up gina-personal alongside gina-work
doesn't cross-fire prompts.

Architecture:

- A ``jobs`` table — ``id``, ``prompt``, ``schedule``, ``next_fire``,
  ``agent_name``, ``last_fire``, ``enabled``, ``created_at``, plus the
  auto-expiry columns ``ttl`` / ``max_fires`` / ``fire_count`` (#2992).
- An ``occurrences`` ledger commits a stable message identity before send.
  Unresolved claims quarantine delivery across ticks and restart (ADR 0051).
- Polling coroutine runs on FastAPI's startup hook (``server.py``)
  and ticks once per ``_POLL_INTERVAL_S`` (1s default). Cheap because
  sqlite reads with an indexed ``next_fire`` filter cost microseconds.
- Firing = HTTP POST to the running agent's own ``/a2a`` endpoint as
  a ``SendMessage`` with ``returnImmediately`` and durable ``GetTask`` polls.
  Going through HTTP rather than calling into the
  graph directly gets us free parity with real callers — same audit
  log, same cost-v1 capture, same auth path.
- One-shot ISO schedules are deleted after firing. Cron schedules
  reschedule via croniter.
- On startup: any job whose ``next_fire`` is in the past but within a
  24h window fires immediately ("missed fires" recovery). Older missed
  fires are rescheduled forward without firing — better than waking the
  agent to a flood of stale prompts after a long downtime.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import errno
import json
import logging
import os
import sqlite3
import uuid
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode

from croniter import croniter

from a2a_impl.wire import task_id_from_response
from events import ACTIVITY_CONTEXT
from infra import keep_awake, job_sessions
from infra.sqlite_locks import file_lock
from scheduler.cron_validation import cron_ambiguity_problem
from scheduler.interface import Job, is_cron, job_expires_at, parse_iso_to_utc, parse_ttl
from observability.sqlite_migrate import add_missing_columns

log = logging.getLogger(__name__)

_POLL_INTERVAL_S = 1.0
_MISSED_FIRE_WINDOW_S = 24 * 60 * 60  # 24h
FAILURE_NOTICE_AFTER = 3  # Fixed urgency threshold (ADR 0135 D11).


# Owner-lock interlock (ADR 0004): one live instance owns a given jobs.db. Two
# instances sharing it would both poll and race to claim due jobs (a fired job
# vanishes from the other's view). The in-process set catches same-process /
# test collisions; fcntl.flock catches separate processes on a shared filesystem.
_LOCKED_PATHS: set[str] = set()


def _acquire_jobs_lock(path: Path):
    """Try to take the exclusive owner-lock for ``path``'s jobs.db.

    Returns the held lock file object on success, or ``None`` if another live
    instance already owns it (caller should log + skip starting the scheduler).
    """
    key = str(path)
    if key in _LOCKED_PATHS:
        return None
    try:
        import fcntl

        try:
            fd = open(key + ".lock", "w", encoding="utf-8")
        except OSError as exc:
            # A missing, read-only or permission-denied lock directory must not crash
            # scheduler startup with a traceback. Report "not acquired" (as for a held
            # lock) so the caller defers and start()'s background lock-retry can try
            # again, and name the path + error so the cause is visible in the log.
            log.warning(
                "[scheduler] could not open owner-lock file %s (%s) — treating as not acquired",
                key + ".lock",
                exc,
            )
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fd.close()
            return None
    except ImportError:  # pragma: no cover - non-POSIX; fall back to in-proc guard
        fd = None
    _LOCKED_PATHS.add(key)
    return fd if fd is not None else _InProcLock(key)


class _InProcLock:
    """Marker returned when fcntl is unavailable — release just drops the path."""

    def __init__(self, key: str):
        self._key = key

    def close(self):
        pass


def _release_jobs_lock(path: Path, fd) -> None:
    _LOCKED_PATHS.discard(str(path))
    try:
        if fd is not None:
            fd.close()
    except Exception:  # noqa: BLE001
        pass


#: Segment for this agent's jobs.db inside its OWN instance-private scheduler dir. A
#: constant, because that dir is already the scope — see ``_resolve_db_path``.
_AGENT_SEGMENT = "agent"


def _resolve_db_path(db_dir: str | Path | None, agent_name: str) -> Path:
    """Pick a writable jobs.db path for this agent.

    A **configured** dir (``SCHEDULER_DB_DIR`` / ``db_dir``) may deliberately be shared by
    several agents, so there the path stays namespaced by agent name. ``agent_name`` is
    sanitized to a single path segment first — operators set it via env or YAML, and defence
    in depth against a value like ``../etc/passwd`` or ``/tmp/elsewhere`` is cheap and
    prevents an exotic typo from putting a sqlite file outside the configured dir.

    The **default** dir is ``instance_root/scheduler``, already private to this instance, so
    the segment there is a constant. It used to be the agent's editable display name, which
    meant renaming an agent silently pointed it at a brand-new empty jobs.db and every
    scheduled job vanished from the console (nothing deleted — the old dir sits right beside
    the new one, e.g. ``scheduler/myagent/`` next to ``scheduler/protoEngineer/``).

    One-time adoption for existing installs: when the constant segment has no jobs.db yet but
    exactly one sibling dir does, that store IS this agent's under its old name, so it's used
    in place — no move, no copy. Empty leftover dirs from an earlier rename don't count, so
    the common "renamed once, before any jobs existed" case still resolves cleanly. Two or
    more real stores is genuinely ambiguous, so it starts fresh at the constant segment and
    names them in the log rather than guessing whose schedule is current.
    """
    override = os.environ.get("SCHEDULER_DB_DIR") or db_dir
    if override:
        base = Path(str(override)).expanduser() / _safe_segment(agent_name)
        base.mkdir(parents=True, exist_ok=True)
        return base / "jobs.db"

    from infra.paths import instance_paths

    root = instance_paths().store("scheduler")
    base = root / _AGENT_SEGMENT
    if not (base / "jobs.db").exists() and root.is_dir():
        legacy = sorted(d for d in root.iterdir() if d.name != _AGENT_SEGMENT and (d / "jobs.db").exists())
        if len(legacy) == 1:
            log.info("[scheduler] using this agent's existing store %s/jobs.db (name-keyed, pre-#2382)", legacy[0].name)
            base = legacy[0]
        elif legacy:
            log.warning(
                "[scheduler] %d name-keyed job stores in %s (%s) — an earlier rename left more "
                "than one and nothing on disk says which is current, so starting fresh at %s/ "
                "rather than guessing. To keep one, rename its dir to %s while the agent is stopped.",
                len(legacy),
                root,
                ", ".join(d.name for d in legacy),
                _AGENT_SEGMENT,
                _AGENT_SEGMENT,
            )
    base.mkdir(parents=True, exist_ok=True)
    return base / "jobs.db"


def _safe_segment(name: str) -> str:
    """Reduce ``name`` to a single safe path segment.

    Replaces path separators, ``..``, and absolute-path prefixes with
    underscores; falls back to ``"default"`` when nothing usable
    remains. Preserves the common slug shape (``gina-personal``,
    ``ginavision``) without surprises.
    """
    if not name:
        return "default"
    cleaned = name.replace("/", "_").replace("\\", "_").replace("..", "_")
    cleaned = cleaned.lstrip(".").strip()
    return cleaned or "default"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# ── Fire outcome (#3376) ──────────────────────────────────────────────────────
# A fire used to be judged solely on its HTTP status. But the A2A endpoint answers
# 200 for a turn that FAILED — the failure rides in the body as a failed task state
# — so a job whose every run died looked perfectly healthy. One ran broken for six
# days, logging "fired job …" each time, and nothing anywhere said otherwise.
#
# The scheduler must not import `server`, so the response is read here rather than
# through `server.a2a`'s helpers (import contract: scheduler never reaches up into
# the server bootstrap).
_A2A_FAILED_STATES = {"TASK_STATE_FAILED", "TASK_STATE_REJECTED", "FAILED", "REJECTED"}
# A CANCELED turn is neither a success nor a failure: it is almost always the operator
# pressing Stop (or a restart cutting a turn short). Counting it as a failure would
# back a job off because someone stopped it three times; counting it as a success
# would reset a real failure streak. It records no outcome at all.
_A2A_CANCELED_STATES = {"TASK_STATE_CANCELED", "CANCELED", "CANCELLED"}


def _a2a_turn_canceled(payload: object) -> bool:
    """True when this A2A response reports the turn was CANCELED (see above)."""
    if not isinstance(payload, dict) or payload.get("error"):
        return False
    result = payload.get("result")
    if not isinstance(result, dict):
        return False
    task = result.get("task")
    if isinstance(task, dict):
        result = task
    status = result.get("status")
    if not isinstance(status, dict):
        return False
    return str(status.get("state") or "").upper() in _A2A_CANCELED_STATES


# Start backing off only after a job has failed this many times in a row. Two is
# noise (a restart mid-turn, a gateway blip); three is a pattern.
BACKOFF_AFTER_FAILURES = 3
# Never skip more than this many scheduled slots, however long the streak — an
# hourly job must not drift into firing once a fortnight, and a job that quietly
# stops retrying is its own kind of silent failure.
MAX_BACKOFF_SLOTS = 16


def _a2a_turn_failure(payload: object) -> str:
    """The failure this A2A response reports, or ``""`` when the turn succeeded.

    Reads the JSON-RPC envelope error first, then the task's terminal state. A
    body we can't parse is treated as SUCCESS: this feeds a backoff, and guessing
    "failed" from an unfamiliar shape would throttle healthy jobs.
    """
    if not isinstance(payload, dict):
        return ""
    err = payload.get("error")
    if err:
        if isinstance(err, dict):
            return str(err.get("message") or err)[:500]
        return str(err)[:500]
    result = payload.get("result")
    if not isinstance(result, dict):
        return ""
    # A2A 1.0 SendMessage answers ``{"result": {"task": Task}}`` (a oneof with a bare
    # ``message``) — the shape the scheduler's own ``A2A-Version: 1.0`` POST gets. Reading
    # only ``result.status`` (the stored-task / v0.3 shape) missed EVERY failed fire: a
    # turn whose model stream died mid-turn came back TASK_STATE_FAILED under
    # ``result.task`` and was recorded as a success. Accept both, like
    # ``a2a_impl.wire.task_id_from_response``.
    task = result.get("task")
    if isinstance(task, dict):
        result = task
    status = result.get("status")
    if not isinstance(status, dict):
        return ""
    state = str(status.get("state") or "")
    if state.upper() not in _A2A_FAILED_STATES:
        return ""
    # Prefer the agent's own error text over the bare state name — "No module named
    # 'observability.audit'" is actionable, "TASK_STATE_FAILED" is not.
    message = status.get("message")
    if isinstance(message, dict):
        for part in message.get("parts") or []:
            if isinstance(part, dict) and part.get("text"):
                return str(part["text"])[:500]
    return state


def _compute_next_fire(
    schedule: str,
    *,
    after: datetime | None = None,
    tz: str | None = None,
) -> str:
    """Resolve a schedule string to the next ISO (UTC) timestamp it fires.

    ``after`` controls when "next" starts — current time by default;
    pass an explicit reference when rescheduling a cron job after a
    fire so successive fires don't drift. ``tz`` (IANA name) evaluates a
    cron expression in that timezone — so ``"0 9 * * *"`` means 9am local,
    handling DST — then normalizes the result to UTC for storage. Ignored
    for one-shot ISO schedules (those carry their own offset).
    """
    after = after or datetime.now(UTC)
    if not isinstance(schedule, str):
        raise ValueError(f"invalid schedule {schedule!r}: expected a cron expression or ISO-8601 datetime string")
    if tz is not None and not isinstance(tz, str):
        raise ValueError(f"invalid timezone {tz!r}: expected an IANA name like 'America/Chicago'")
    if is_cron(schedule):
        base = after
        if tz:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

            try:
                base = after.astimezone(ZoneInfo(tz))
            except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
                raise ValueError(f"invalid timezone {tz!r}: {exc}") from exc
        kind, compute = "cron expression", lambda: croniter(schedule, base).get_next(datetime).astimezone(UTC)
    else:
        kind, compute = "ISO-8601 datetime", lambda: parse_iso_to_utc(schedule)
    # The documented contract is ValueError for any malformed schedule (#3943): every
    # caller — the schedule tools, the REST routes, the SDK — catches exactly that. The
    # parsers mostly comply (croniter's errors subclass ValueError), but not always: an
    # ISO time whose UTC conversion leaves datetime's range raises OverflowError, and
    # a parser upgrade can add others. Normalise them here, the one place every
    # add/update/reschedule computes a fire time, so a bad schedule is a 400 and an
    # "Error:" tool result — never a 500 or a crashed tool call.
    try:
        return compute().isoformat()
    except ValueError as exc:
        raise ValueError(f"invalid schedule {schedule!r} ({kind}): {exc}") from exc
    except Exception as exc:  # noqa: BLE001 — normalised to the contract's ValueError
        raise ValueError(f"invalid schedule {schedule!r} ({kind}): {type(exc).__name__}: {exc}") from exc


_DELIVERY_UNKNOWN = "delivery unknown; not automatically retried"

# Unresolved dispatch claims: 'claimed' (intent committed; the send's outcome is
# unproven), 'unknown' (sent; acceptance or outcome unknown) and 'running' (ACCEPTED —
# a task handle exists — but the turn outlived the bounded fire wait). A running
# occurrence is not an error and not a delivery unknown: nothing was lost, the handle
# is retained, and reconciliation settles it when its task ends. All three quarantine
# their owner (D6 — the next slot waits) and survive a restart for D7 classification.
_UNRESOLVED_STATES_SQL = "'claimed', 'unknown', 'running'"

# Run history (ADR 0135 D8): the ``occurrences`` ledger is the ONLY history source.
# ``list_runs`` reads it bounded — a caller's limit is clamped into this range.
RUN_HISTORY_DEFAULT_LIMIT = 50
RUN_HISTORY_MAX_LIMIT = 200

# ADR 0129 D7: occurrence dispositions for a dispatch a restart interrupted. Neither is
# 'settled' — 'interrupted' records a skipped recurring occurrence (the next slot runs
# normally); 'interrupted_needs_operator' holds the row for the S7 Needs-you decision
# (Resume / Re-run / Drop). Both unblock the owner for NEW work but are never resent.
_D7_DISPOSED_STATES = ("interrupted", "interrupted_needs_operator")

_D7_DISPOSED_STATES_SQL = ", ".join(f"'{s}'" for s in _D7_DISPOSED_STATES)

# A continuation generation whose own occurrence was restart-disposed is parked, not
# outstanding: its jobs row survives only as the S7 operator's handle (_claim_due_jobs
# can never re-claim it — the disposed occurrence sits at the row's own next_fire and
# is not 'retryable'), so it must not hold the owner's root job or any new independent
# fire out. The owner-serialization queries below subtract these rows; 'settled'
# continuations delete their jobs row outright, so only the D7 states need this.
_D7_PARKED_CONTINUATION_SQL = (
    "NOT EXISTS (SELECT 1 FROM occurrences d WHERE d.job_id = j.id "
    f"AND d.created_at = j.created_at AND d.state IN ({_D7_DISPOSED_STATES_SQL}))"
)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    prompt      TEXT NOT NULL,
    schedule    TEXT NOT NULL,
    agent_name  TEXT NOT NULL,
    next_fire   TEXT NOT NULL,
    last_fire   TEXT,
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL,
    timezone    TEXT,
    context_id  TEXT,
    origin_session TEXT,
    result_destination TEXT NOT NULL DEFAULT 'origin',
    ttl         TEXT,
    max_fires   INTEGER,
    fire_count  INTEGER NOT NULL DEFAULT 0,
    -- Outcome tracking (#3376). `fire_count` counts DELIVERIES; these count
    -- whether the turn actually worked. A job whose every run fails looked
    -- perfectly healthy before this: the fire path checked only the HTTP status,
    -- and a failed turn answers 200 with a failed task in the body.
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    last_ok     TEXT,
    -- The creating turn's tool fence (JSON list; NULL/'[]' = unfenced) — the fire
    -- carries it so a job a fenced turn scheduled runs fenced.
    fence       TEXT,
    expiry_notice_sent INTEGER NOT NULL DEFAULT 0,
    followup_backoff_until REAL,
    followup_backoff_kind TEXT
);

-- No foreign key: cancellation must not erase evidence of an unresolved send.
CREATE TABLE IF NOT EXISTS occurrences (
    job_id TEXT NOT NULL,
    next_fire TEXT NOT NULL,
    message_id TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expected_next TEXT NOT NULL,
    previous_error TEXT,
    PRIMARY KEY (job_id, next_fire, created_at)
);

-- Persistent even when the last one-shot job is deleted. Only the scheduler
-- owner initializes this record; external producers must verify it.
CREATE TABLE IF NOT EXISTS scheduler_owner (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    agent_name TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_next_fire   ON jobs(next_fire);
CREATE INDEX IF NOT EXISTS idx_jobs_agent_name  ON jobs(agent_name);
"""


class LocalScheduler:
    """Sqlite-backed scheduler with an asyncio polling loop.

    Construct once at server startup, ``await scheduler.start()`` to
    spawn the polling task, ``await scheduler.stop()`` on shutdown.
    The agent-facing tools call ``add_job`` / ``cancel_job`` /
    ``list_jobs`` synchronously.

    External job producers should set ``adopt_existing_jobs=False``: a store
    without a matching persistent owner then raises instead of renaming jobs.
    """

    name = "local"

    # How often start() retries the jobs.db owner-lock when it's held at boot (a
    # transient restart/redeploy overlap) before it can begin polling.
    _LOCK_RETRY_SECONDS = 15.0

    def __init__(
        self,
        agent_name: str,
        *,
        invoke_url: str,
        api_key: str | None = None,
        bearer_token: str | None = None,
        db_dir: str | Path | None = None,
        event_publish=None,
        adopt_existing_jobs: bool = True,
        watch_store=None,
        notify=None,
    ):
        self._notify = notify  # Injected typed owner-notice delivery seam.
        self._watch_store = watch_store
        self.agent_name = agent_name
        self._invoke_url = invoke_url.rstrip("/")
        self._api_key = api_key or ""
        self._bearer = bearer_token or ""
        # (topic, data) -> None — the server's event bus, so a console sees a
        # ``scheduler.fired`` event when a cron/one-shot job dispatches (ADR 0051). Optional.
        self._publish = event_publish
        self.path = _resolve_db_path(db_dir, agent_name)
        # The shared per-file write lock (#5122): a second in-process connection waiting
        # on BEGIN IMMEDIATE can lose SQLite's busy-handler poll to a holder that commits
        # and re-begins at once, and raise "database is locked" after busy_timeout. This
        # blocking lock queues same-process write transactions on this jobs.db instead;
        # busy_timeout still covers other processes. Distinct from the fcntl owner-lock
        # (ADR 0004) above, which arbitrates which instance *polls* the store.
        self._lock = file_lock(self.path)
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._lock_fd = None  # owner-lock fd (ADR 0004) held while polling
        # In-flight fires (job ids) + their background tasks. We await the task
        # until it reaches a terminal state, so a fire can take as long
        # as the turn — we run it off the poll loop and guard against re-claiming a
        # job that's still firing (the cause of duplicate scheduled turns).
        self._claimed_messages: dict[str, str] = {}
        self._inflight_ids: set[str] = set()
        self._fire_tasks: set[asyncio.Task] = set()
        self._reconcile_task: asyncio.Task | None = None
        # ADR 0129 D7: accepted task handles a restart interrupted (noted by the
        # server after boot reconciliation spared them) + the duck-typed recovery
        # seam that owns checkpoint classification/resume (the scheduler must not
        # import server, so it only ever calls through this object).
        self._interrupted_task_ids: set[str] = set()
        self._interrupted_recovery = None
        # Fire timeout must comfortably exceed a real turn (web research + subagents
        # can run minutes); too-short here false-fails long turns into a re-fire loop.
        try:
            self._fire_timeout_s = float(os.environ.get("SCHEDULER_FIRE_TIMEOUT_S", "600"))
        except ValueError:
            self._fire_timeout_s = 600.0
        self._adopt_existing_jobs = adopt_existing_jobs
        self._init_db(adopt_existing_jobs=adopt_existing_jobs)
        if adopt_existing_jobs:
            self._warn_ambiguous_cron_jobs()
            from scheduler import followup_backoff

            try:
                followup_backoff._register_store(self)
            except sqlite3.DatabaseError:
                log.exception("[scheduler] could not load follow-up backoffs at %s", self.path)

    def _warn_ambiguous_cron_jobs(self) -> None:
        try:
            with closing(self._connect()) as db:
                for row in db.execute("SELECT id, schedule FROM jobs"):
                    if problem := cron_ambiguity_problem(row["schedule"]):
                        log.warning("[scheduler] stored job %s: %s", row["id"], problem)
        except sqlite3.DatabaseError:
            log.exception("[scheduler] could not inspect stored cron expressions at %s", self.path)

    # ── DB plumbing ─────────────────────────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.path))
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")  # wait (don't error) on lock contention
        try:
            db.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError as exc:
            # Best-effort: an unwritable or corrupt file skips WAL here and fails
            # where the caller actually reads/writes, inside its own error handling.
            log.debug("[scheduler] WAL skipped: %s", exc)
        return db

    def _check_owner(self, db: sqlite3.Connection) -> None:
        """Require server-established ownership, including for empty stores."""
        try:
            owner = db.execute("SELECT agent_name FROM scheduler_owner WHERE id = 1").fetchone()
        except sqlite3.DatabaseError as exc:
            raise ValueError("scheduler owner is uninitialized; start the target instance first") from exc
        if owner is None:
            raise ValueError("scheduler owner is uninitialized; start the target instance first")
        if owner["agent_name"] != self.agent_name:
            raise ValueError("scheduler store belongs to a different agent; check target identity")
        mismatch = db.execute(
            "SELECT 1 FROM jobs WHERE agent_name IS NOT ? LIMIT 1",
            (self.agent_name,),
        ).fetchone()
        if mismatch:
            raise ValueError("scheduler store belongs to a different agent; check target identity")

    def _init_db(self, *, adopt_existing_jobs: bool = True) -> None:
        self._migration_pending = False
        self._schema_ready = False
        if not adopt_existing_jobs:
            # Producers never run DDL (below): mark the schema settled so add_job's
            # self-heal doesn't try to initialize someone else's store.
            self._schema_ready = True
            self._initialize_db(adopt_existing_jobs=False)
            return
        migration_lock = _acquire_jobs_lock(self.path)
        if migration_lock is None:
            # A live old scheduler must drain before routing can change — but a
            # held lock at construction is the normal restart/redeploy overlap,
            # not an error. Raising here made `agent_init` (which wraps the
            # constructor in `except Exception`) run scheduler-less until the
            # NEXT restart, bypassing start()'s designed background lock-retry
            # (`_await_lock_then_poll`). Defer the IDENTITY migration to the
            # moment this process wins the owner-lock instead; until then the
            # live owner's routing stays exactly as it left it. The ADDITIVE
            # schema (new tables/columns) still applies now — the pre-ADR-0129
            # constructor always ran schema setup during this overlap too — so
            # every enqueue (schedule_task / wait / run_in_session / a watch
            # reaction) keeps working while the lock is contended instead of
            # failing against a missing job_sessions table after its caller
            # already cancelled the job it was replacing.
            self._migration_pending = True
            log.warning(
                "[scheduler] jobs.db at %s is owned by another live instance — deferring "
                "the identity migration until the owner-lock is acquired (enqueue stays "
                "available)",
                self.path,
            )
            self._ensure_additive_schema()
            return
        try:
            self._initialize_db(adopt_existing_jobs=True)
        finally:
            _release_jobs_lock(self.path, migration_lock)

    def _complete_deferred_migration(self) -> None:
        """Run the identity migration a lock-contended constructor deferred.

        Called with the owner-lock HELD (the old dispatch writer has drained),
        before any polling or missed-fire recovery touches the store. Database
        errors log and leave the scheduler polling — claims against a store that
        somehow still isn't migrated fail closed per query, which beats running
        the whole agent scheduler-less."""
        if not self._migration_pending:
            return
        try:
            self._initialize_db(adopt_existing_jobs=True)
            self._migration_pending = False
        except Exception:  # noqa: BLE001 — unrouted rows stay held; polling must not die
            log.exception("[scheduler] deferred schema/identity migration failed at %s", self.path)

    def _initialize_db(self, *, adopt_existing_jobs: bool) -> None:
        if not adopt_existing_jobs:
            # Producers never initialize or migrate a store. A wrong name can
            # resolve to a separate, empty database under SCHEDULER_DB_DIR.
            if not self.path.is_file():
                raise ValueError("scheduler owner is uninitialized; start the target instance first")
            db = self._connect()
            try:
                self._check_owner(db)
            finally:
                db.close()
            return
        with self._lock:
            db = self._connect()
            try:
                self._apply_additive_schema(db)
                self._schema_ready = True
                db.execute("BEGIN IMMEDIATE")
                job_sessions.migrate(db)
                # Re-key rows written under a previous display name (#2382). Every jobs.db is
                # single-agent by construction — the path carries either the constant segment or
                # the agent's own name segment — so every row in THIS file is ours, whatever name
                # it was stored under. Without this the path fix alone isn't enough: `get`, `list_jobs`,
                # `update` and `delete` all filter `WHERE agent_name = ?`, so a renamed agent would
                # open the right database and still see an empty schedule.
                try:
                    if adopt_existing_jobs:
                        n = db.execute(
                            "UPDATE jobs SET agent_name = ? WHERE agent_name IS NOT ?",
                            (self.agent_name, self.agent_name),
                        ).rowcount
                        if n:
                            log.info("[scheduler] adopted %d job(s) written under a previous agent name", n)
                except sqlite3.DatabaseError:
                    log.exception("[scheduler] re-keying jobs to %r failed at %s", self.agent_name, self.path)
                db.execute(
                    "INSERT OR REPLACE INTO scheduler_owner (id, agent_name) VALUES (1, ?)",
                    (self.agent_name,),
                )
                db.commit()
            except sqlite3.DatabaseError:
                # Non-fatal, as before ADR 0129: an unreadable/locked store logs and
                # leaves the scheduler constructed (later reads/claims fail closed per
                # query) instead of bubbling out of the constructor, which agent_init
                # converts into running scheduler-less until the next restart.
                with suppress(sqlite3.DatabaseError):
                    db.rollback()
                log.exception("[scheduler] schema init failed at %s", self.path)
            except BaseException:
                # A crash mid-migration must roll back routing and owner assignment as
                # one transaction before propagating (idempotent recovery re-runs it).
                with suppress(sqlite3.DatabaseError):
                    db.rollback()
                raise
            finally:
                db.close()

    def _apply_additive_schema(self, db: sqlite3.Connection) -> None:
        """Create missing tables/columns — DDL only, no routing rewrite.

        Safe while another live instance owns dispatch: it changes nothing the old
        process reads or writes (explicit-column INSERTs and ``SELECT *`` are
        unaffected by added columns/tables), which is exactly the schema setup the
        pre-ADR-0129 constructor always ran during a restart/redeploy overlap. The
        identity migration (``job_sessions.migrate``) is the part that must wait
        for the owner-lock."""
        db.executescript(_SCHEMA)
        # Preserve canceled generations when a replacement uses the same slot.
        keys = {r["name"] for r in db.execute("PRAGMA table_info(occurrences)") if r["pk"]}
        if "created_at" not in keys:
            db.execute("BEGIN IMMEDIATE")
            db.execute("ALTER TABLE occurrences RENAME TO occurrences_previous")
            ledger_schema = _SCHEMA.split("CREATE TABLE IF NOT EXISTS occurrences", 1)[1].split(";", 1)[0]
            db.execute("CREATE TABLE occurrences" + ledger_schema)
            db.execute("INSERT INTO occurrences SELECT * FROM occurrences_previous")
            db.execute("DROP TABLE occurrences_previous")
            db.commit()
        add_missing_columns(db, "occurrences", (
            ("task_id", "TEXT"), ("job_snapshot", "TEXT"),
            ("task_state", "TEXT"), ("diagnostic", "TEXT"),
            # ADR 0129 D7: automatic restart-resumes taken for this occurrence,
            # counted in the same transaction that claims the resume. At most one —
            # a second interruption goes to the operator instead of looping.
            ("auto_resumes", "INTEGER NOT NULL DEFAULT 0"),
            # Run history timing (#5543): when the fire was SENT, when the occurrence
            # settled, and whether a completed run posted its result card (1), had
            # nothing to report (0), or that is unknown (NULL). Rows written before
            # these columns existed read NULL for all three.
            ("started_at", "TEXT"), ("ended_at", "TEXT"), ("reported", "INTEGER"),
        ))
        # Additive migrations for stores created before each column existed. Only the
        # missing ones are ALTERed, and a failed ALTER raises: a lock timeout used to
        # pass as "column already present" and leave the store without it.
        add_missing_columns(
            db,
            "jobs",
            (
                ("followup_backoff_until", "REAL"),
                ("followup_backoff_kind", "TEXT"),  # #5859 waiting | idle
                ("expiry_notice_sent", "INTEGER NOT NULL DEFAULT 0"),
                ("timezone", "TEXT"),  # per-job timezone
                ("context_id", "TEXT"),  # ADR 0053 same-session resume
                ("origin_session", "TEXT"),  # #2990 deliver-result-to-origin-chat
                ("result_destination", "TEXT NOT NULL DEFAULT 'origin'"),
                ("ttl", "TEXT"),  # #2992 auto-expiry
                ("max_fires", "INTEGER"),
                ("fire_count", "INTEGER NOT NULL DEFAULT 0"),
                ("consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),  # #3376 outcomes
                ("last_error", "TEXT"),
                ("last_ok", "TEXT"),
                ("execution_hold", "TEXT"),
                ("fence", "TEXT"),  # the creating turn's tool fence (existing rows → unfenced)
            ),
        )
        job_sessions.ensure_schema(db)
        db.commit()

    def _ensure_additive_schema(self) -> None:
        """Best-effort additive DDL outside ``_initialize_db`` — for a constructor
        that deferred to a live owner, or a store that was briefly unreadable.
        Enqueue must not depend on migration timing: the wait tool and
        ``run_in_session`` cancel the job they replace BEFORE calling ``add_job``,
        so an add_job that fails on a missing ``job_sessions`` table loses the
        superseded job. Failure logs and leaves ``_schema_ready`` unset, so the
        next enqueue retries (fail closed per query, as before ADR 0129)."""
        if self._schema_ready:
            return
        with self._lock:
            db = self._connect()
            try:
                self._apply_additive_schema(db)
                self._schema_ready = True
            except sqlite3.DatabaseError:
                log.exception("[scheduler] additive schema setup failed at %s", self.path)
            finally:
                db.close()

    # ── public API (matches SchedulerBackend) ───────────────────────────────

    def add_job(
        self,
        prompt: str,
        schedule: str,
        *,
        job_id: str | None = None,
        timezone: str | None = None,
        context_id: str | None = None,
        origin_session: str | None = None,
        ttl: str | None = None,
        max_fires: int | None = None,
        restore_state: Job | None = None,
        enqueue_key: str | None = None,
        result_destination: Literal["origin", "home"] = "origin",
    ) -> Job:
        if not prompt or not prompt.strip():
            raise ValueError("scheduler: prompt is required")
        # Computes in `timezone` for cron (raises ValueError for a bad tz or schedule).
        next_fire = _compute_next_fire(schedule, tz=timezone)
        # Validate the TTL up front (raises ValueError for nonsense like "abc")
        # but store the original text — the expiry check re-parses against
        # created_at at fire time.
        if ttl is not None:
            parse_ttl(ttl)
        if max_fires is not None:
            max_fires = int(max_fires)
            if max_fires < 1:
                raise ValueError(f"scheduler: max_fires must be >= 1, got {max_fires}")

        job = Job(
            id=job_id or self._generate_id(),
            prompt=prompt,
            schedule=schedule,
            agent_name=self.agent_name,
            next_fire=next_fire,
            timezone=timezone,
            context_id=context_id,
            origin_session=origin_session,
            result_destination=result_destination,
            ttl=ttl,
            max_fires=max_fires,
            # The creating turn's tool fence, read from the calling tool's scope: a
            # `wait` resume, a scheduled one-shot, a watch reaction or a goal hook
            # enqueued by a fenced turn fires fenced (``[]`` outside a turn).
            fence=_creating_fence(),
        )
        if restore_state is not None:
            # Apply before INSERT so polling never sees fresh-job defaults for
            # a restored paused or fenced job, even briefly.
            for field in (
                "fence", "enabled", "created_at", "next_fire", "last_fire",
                "fire_count", "consecutive_failures", "last_error", "last_ok", "expiry_notice_sent", "result_destination",
            ):
                setattr(job, field, getattr(restore_state, field))
        if job.result_destination not in ("origin", "home"):
            raise ValueError('scheduler: result_destination must be "origin" or "home"')
        if not self._schema_ready:
            # The constructor deferred to a live owner (or the store was briefly
            # unreadable): make sure job_sessions/execution_hold exist before
            # resolve touches them — the identity migration itself still waits
            # for the owner-lock.
            self._ensure_additive_schema()
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                if not self._adopt_existing_jobs:
                    # Serialize verification and insertion against owner changes.
                    self._check_owner(db)
                if enqueue_key is not None:
                    receipt = db.execute(
                        "SELECT job_snapshot FROM job_enqueue_receipts WHERE enqueue_key = ?",
                        (enqueue_key,),
                    ).fetchone()
                    if receipt:
                        return Job(**json.loads(receipt[0]))
                    # Preserve run_in_session's pending replacement semantics, atomically
                    # with the receipt. Accepted occurrences remain in their own ledger.
                    if job_id:
                        db.execute("DELETE FROM jobs WHERE id = ? AND agent_name = ?",
                                   (job_id, self.agent_name))
                job.context_id, job.execution_hold = job_sessions.resolve(
                    db, job.as_dict(), context_held=self._context_execution_held
                )
                db.execute(
                    "INSERT INTO jobs (id, prompt, schedule, agent_name, next_fire, "
                    "last_fire, enabled, created_at, timezone, context_id, origin_session, result_destination, "
                    "ttl, max_fires, fire_count, fence, consecutive_failures, last_error, last_ok, execution_hold, expiry_notice_sent) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        job.id,
                        job.prompt,
                        job.schedule,
                        job.agent_name,
                        job.next_fire,
                        job.last_fire,
                        int(job.enabled),
                        job.created_at,
                        job.timezone,
                        job.context_id,
                        job.origin_session,
                        job.result_destination,
                        job.ttl,
                        job.max_fires,
                        job.fire_count,
                        json.dumps(job.fence),
                        job.consecutive_failures,
                        job.last_error,
                        job.last_ok,
                        job.execution_hold,
                        int(job.expiry_notice_sent),
                    ),
                )
                if enqueue_key is not None:
                    db.execute(
                        "INSERT INTO job_enqueue_receipts (enqueue_key, job_snapshot) VALUES (?, ?)",
                        (enqueue_key, json.dumps(job.as_dict())),
                    )
                db.commit()
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"job id {job.id!r} already exists") from exc
            except sqlite3.DatabaseError as exc:
                # Keep the documented ValueError contract (#3943) even for a store-level
                # failure: every caller — the schedule/wait tools, the REST routes, the
                # SDK's run_in_session — handles ValueError; a raw OperationalError
                # escaped them (and run_in_session's hook callers) uncaught.
                raise ValueError(f"scheduler store unavailable: {exc}") from exc
            finally:
                db.close()
        return job

    def cancel_job(self, job_id: str) -> bool:
        with self._lock:
            db = self._connect()
            try:
                cur = db.execute(
                    "DELETE FROM jobs WHERE id = ? AND agent_name = ?",
                    (job_id, self.agent_name),
                )
                db.commit()
                return cur.rowcount > 0
            except sqlite3.DatabaseError as exc:
                log.warning("[scheduler] cancel_job failed: %s", exc)
                return False
            finally:
                db.close()

    def update_job(
        self,
        job_id: str,
        prompt: str,
        schedule: str,
        *,
        timezone: str | None = None,
    ) -> Job:
        if not prompt or not prompt.strip():
            raise ValueError("scheduler: prompt is required")
        # Validate + recompute the next fire from the new schedule (raises on a bad
        # cron/tz) BEFORE touching the row, so a malformed edit leaves the job intact.
        next_fire = _compute_next_fire(schedule, tz=timezone)
        with self._lock:
            db = self._connect()
            try:
                cur = db.execute(
                    "UPDATE jobs SET prompt = ?, schedule = ?, timezone = ?, next_fire = ?, followup_backoff_until = NULL, followup_backoff_kind = NULL WHERE id = ? AND agent_name = ?",
                    (prompt, schedule, timezone, next_fire, job_id, self.agent_name),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"no job {job_id!r} to update")
                db.commit()
                row = db.execute(
                    "SELECT * FROM jobs WHERE id = ? AND agent_name = ?",
                    (job_id, self.agent_name),
                ).fetchone()
            finally:
                db.close()
        # Clear the registry after releasing the store lock: write-through acquires it.
        try:
            from scheduler import followup_backoff

            followup_backoff.clear(job_id, row["created_at"])
            followup_backoff.mark_streak_restart(job_id, row["created_at"])
        except Exception:  # noqa: BLE001 — a registry hiccup never fails the edit
            log.exception("[scheduler] could not clear follow-up backoff on edit of %s", job_id)
        return _row_to_job(row)

    def set_enabled(self, job_id: str, enabled: bool) -> Job:
        """Pause (``enabled=False``) or resume (``enabled=True``) a job in place.

        Only the ``enabled`` flag changes while paused — the row stays put, so
        ``_claim_due_jobs`` (``WHERE enabled = 1``) simply skips it. Resuming a cron
        job recomputes ``next_fire`` from now via ``_compute_next_fire`` so a job
        paused across a week of slots fires once at its next slot instead of
        replaying every missed run on the first tick. A one-shot whose time has
        already passed is left untouched — the next tick fires it, same as a normal
        past-due one-shot. Unknown id raises ``ValueError`` (like ``update_job``);
        returns the updated ``Job``."""
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT * FROM jobs WHERE id = ? AND agent_name = ?",
                    (job_id, self.agent_name),
                ).fetchone()
                if row is None:
                    raise ValueError(f"no job {job_id!r} to set_enabled")
                if enabled and is_cron(row["schedule"]):
                    # Recompute from now so a job paused for a week doesn't fire every
                    # missed slot at once when it resumes (raises on a hand-edited bad
                    # schedule — caught like update_job's recompute, before the write).
                    next_fire = _compute_next_fire(row["schedule"], tz=row["timezone"] if "timezone" in row.keys() else None)
                    db.execute(
                        "UPDATE jobs SET enabled = ?, next_fire = ? WHERE id = ? AND agent_name = ?",
                        (int(enabled), next_fire, job_id, self.agent_name),
                    )
                    # Resume moves the slot, not the running occurrence's ownership.
                    # Carry only claims that still owned the row before this move;
                    # an explicit schedule edit must keep fencing off late results.
                    db.execute(
                        "UPDATE occurrences SET expected_next = ? WHERE job_id = ? "
                        "AND created_at = ? AND expected_next = ?",
                        (next_fire, job_id, row["created_at"], row["next_fire"]),
                    )
                else:
                    # Pausing (any schedule) or resuming a one-shot: only flip the flag.
                    # A past-due one-shot keeps its next_fire so the next tick fires it.
                    db.execute(
                        "UPDATE jobs SET enabled = ? WHERE id = ? AND agent_name = ?",
                        (int(enabled), job_id, self.agent_name),
                    )
                db.commit()
                updated = db.execute(
                    "SELECT * FROM jobs WHERE id = ? AND agent_name = ?",
                    (job_id, self.agent_name),
                ).fetchone()
                return _row_to_job(updated)
            finally:
                db.close()

    def list_jobs(self) -> list[Job]:
        db = self._connect()
        try:
            rows = db.execute(
                "SELECT * FROM jobs WHERE agent_name = ? ORDER BY next_fire ASC",
                (self.agent_name,),
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            log.warning("[scheduler] list_jobs failed: %s", exc)
            return []
        finally:
            db.close()
        return [_row_to_job(r) for r in rows]

    def list_jobs_strict(self) -> list[Job]:
        """Like :meth:`list_jobs`, but a DB read failure RAISES instead of being read
        as an empty job list. The stall driver test (``tasks.stall``, ADR 0129 D9)
        reads jobs through this so a scheduler DB hiccup counts as *driven*: the
        swallowed ``[]`` that :meth:`list_jobs` returns on a hiccup would otherwise
        look like "no pending job" and could nudge a task that is in fact being driven
        (fail-quiet — never nudge a task on missing evidence)."""
        db = self._connect()
        try:
            rows = db.execute(
                "SELECT * FROM jobs WHERE agent_name = ? ORDER BY next_fire ASC",
                (self.agent_name,),
            ).fetchall()
        finally:
            db.close()
        return [_row_to_job(r) for r in rows]

    def execution_session_pins(self) -> set[str] | None:
        """``job:`` execution sessions this store still holds unresolved work for
        (ADR 0129): a live scheduling row — a recurring job between fires, a pending
        one-shot, a wait/watch continuation — or a claimed/unknown/running occurrence. The
        retention sweep (``server/maintenance_loops.py``) must not retire these
        sessions' checkpoint threads. ``None`` means the ledger could not be read —
        the caller must treat EVERY job session as pinned rather than drop one whose
        pin it merely failed to see (ADR 0129: no policy may drop unresolved work)."""
        db = self._connect()
        try:
            return job_sessions.pinned_contexts(db)
        except sqlite3.DatabaseError as exc:
            log.warning("[scheduler] execution_session_pins failed: %s", exc)
            return None
        finally:
            db.close()

    def unresolved_task_handles(self) -> set[str]:
        """Task handles of unsettled accepted dispatch claims (ADR 0129 D7): the a2a
        tasks this store still owns work for. Boot reconciliation spares these from
        blanket restart failure so :meth:`note_interrupted_tasks` +
        ``_recover_interrupted_turns`` can classify each from its checkpoint instead.
        A read failure returns the empty set — nothing is then spared, which is
        exactly today's fail-on-boot behavior (fail closed, never resume blind)."""
        db = self._connect()
        try:
            rows = db.execute(
                "SELECT DISTINCT task_id FROM occurrences "
                f"WHERE state IN ({_UNRESOLVED_STATES_SQL}) AND task_id IS NOT NULL"
            ).fetchall()
            return {r["task_id"] for r in rows}
        except sqlite3.DatabaseError as exc:
            log.warning("[scheduler] unresolved_task_handles failed: %s", exc)
            return set()
        finally:
            db.close()

    def note_interrupted_tasks(self, task_ids, *, recovery=None) -> None:
        """Record which spared accepted tasks a restart actually interrupted (ADR 0129
        D7), plus the server-owned recovery seam (classify / resume / seal_dangling /
        fail_task). ``start()`` disposes them — under each occurrence's existing
        claim, before the owner admits a new independent fire (D6)."""
        self._interrupted_task_ids = {str(t) for t in task_ids if t}
        self._interrupted_recovery = recovery

    def origin_for_context(self, context_id: str) -> str:
        """Read execution provenance, never authorization; unknown/error returns empty.

        Match the generation too: execution mappings outlive deleted jobs, and a
        replacement with the same id must not supply an old execution's origin.
        """
        try:
            db = self._connect()
            try:
                row = db.execute(
                    "SELECT j.origin_session FROM job_sessions s JOIN jobs j "
                    "ON j.id = s.job_id AND j.created_at = s.created_at "
                    "WHERE s.context_id = ? AND j.agent_name = ? "
                    "ORDER BY s.created_at ASC LIMIT 1",
                    (context_id, self.agent_name),
                ).fetchone()
                return (row["origin_session"] or "") if row is not None else ""
            finally:
                db.close()
        except Exception:
            return ""

    def get_job(self, job_id: str) -> Job | None:
        """Fetch a single job by id (namespaced by agent), or ``None`` if absent.

        The result-delivery hook (#2990) uses this to read a fired job's
        ``origin_session`` + ``fire_count`` at terminal time — one indexed row
        read rather than scanning ``list_jobs``."""
        db = self._connect()
        try:
            row = db.execute(
                "SELECT * FROM jobs WHERE id = ? AND agent_name = ?",
                (job_id, self.agent_name),
            ).fetchone()
        except sqlite3.DatabaseError as exc:
            log.warning("[scheduler] get_job failed: %s", exc)
            return None
        finally:
            db.close()
        return _row_to_job(row) if row else None

    def list_runs(
        self, job_id: str, limit: int = RUN_HISTORY_DEFAULT_LIMIT, before: str | None = None
    ) -> list[dict[str, Any]]:
        """A job's past runs, newest first, read from the ``occurrences`` ledger
        (ADR 0135 D8 — the one run-history source; there is no second store).

        One entry per claimed fire slot, across every generation of ``job_id`` — the
        ledger outlives its job (a finished one-shot deletes its row, a cancel keeps
        the evidence), so history stays readable after the job is gone. ``limit`` is
        clamped to ``1..RUN_HISTORY_MAX_LIMIT``. ``before`` is an opaque cursor from
        :meth:`list_runs_page`: only runs strictly older than that position are
        returned, so a client can page past the limit. A cursor that does not decode
        is a ``ValueError``. Each run carries:

        - ``scheduled_for`` — the slot the run was claimed for (ISO, the run's time);
        - ``state`` — the ledger's dispatch state (``claimed`` / ``running`` /
          ``unknown`` / ``retryable`` / ``settled`` / ``interrupted`` /
          ``interrupted_needs_operator``) and ``task_state`` — the turn's terminal
          A2A state once known (``completed`` / ``failed`` / ``canceled`` / …);
        - ``ok`` — ``True`` / ``False`` for a settled run whose outcome the ledger
          recorded, else ``None`` (still unresolved, canceled, dropped, or settled
          before the ledger kept outcomes);
        - ``error`` — the run's failure or unresolved-delivery diagnostic, ``None``
          for a run that succeeded or is simply still running;
        - ``started_at`` / ``ended_at`` — when the fire was sent and when the
          occurrence settled (ISO UTC), ``None`` until each happens, and
          ``duration_s`` — their difference in seconds, ``None`` unless both are set;
        - ``reported`` — ``True`` when a completed run posted its result card to its
          chat, ``False`` when it completed with nothing to report (an empty answer,
          a ``NO_UPDATE`` reply, a repeat of its last card), else ``None`` (not
          settled, not completed, no chat to report to, or not recorded).

        Rows written before the ledger kept times read ``None`` for all four.

        Read-only. Unlike :meth:`list_jobs`, a DB read failure RAISES: an empty list
        would read as "this job never ran" (or as an unknown job at the API)."""
        return self.list_runs_page(job_id, limit, before)["runs"]

    def list_runs_page(
        self, job_id: str, limit: int = RUN_HISTORY_DEFAULT_LIMIT, before: str | None = None
    ) -> dict[str, Any]:
        """One page of :meth:`list_runs` plus the cursor for the next: ``{"runs",
        "next_cursor"}``.

        ``next_cursor`` is the position of the last returned run when the page came
        back full (as many runs as the clamped ``limit``), else ``None``. Pass it back
        as ``before`` for the next older page. A full page does not prove there are
        more runs, so the page after it can be empty. The cursor is opaque: it encodes
        the last row's place in the ledger order, and holds across runs that share a
        ``scheduled_for``. Raises ``ValueError`` for a cursor that does not decode."""
        try:
            bound = int(limit)
        except (TypeError, ValueError):
            bound = RUN_HISTORY_DEFAULT_LIMIT
        bound = max(1, min(bound, RUN_HISTORY_MAX_LIMIT))
        where, params = "", [job_id, self.agent_name]
        if before is not None:
            # Strictly older in the ORDER BY below; the three columns are never NULL.
            where = "AND (o.next_fire, o.created_at, o.rowid) < (?, ?, ?) "
            params.extend(_decode_run_cursor(before))
        db = self._connect()
        try:
            # Agent isolation mirrors ``get_job``: the ledger has no agent column, so a
            # run is hidden only when a live job of that id belongs to ANOTHER agent.
            rows = db.execute(
                "SELECT o.job_id, o.next_fire, o.created_at, o.state, o.task_state, "
                "o.diagnostic, o.task_id, o.message_id, o.started_at, o.ended_at, o.reported, "
                "o.rowid AS ledger_rowid "
                "FROM occurrences o "
                "WHERE o.job_id = ? AND NOT EXISTS (SELECT 1 FROM jobs j "
                "WHERE j.id = o.job_id AND j.agent_name != ?) "
                + where
                + "ORDER BY o.next_fire DESC, o.created_at DESC, o.rowid DESC LIMIT ?",
                (*params, bound),
            ).fetchall()
        finally:
            db.close()
        next_cursor = None
        if len(rows) == bound:
            last = rows[-1]
            next_cursor = _encode_run_cursor(last["next_fire"], last["created_at"], last["ledger_rowid"])
        return {"runs": [_row_to_run(r) for r in rows], "next_cursor": next_cursor}

    async def start(self) -> None:
        if self._task is not None:
            return
        # Owner-lock interlock (ADR 0004): refuse to poll a jobs.db another live
        # instance owns, rather than silently racing it. Loud error + skip the
        # scheduler (the rest of the agent still serves normally).
        self._lock_fd = _acquire_jobs_lock(self.path)
        if self._lock_fd is None:
            # The jobs.db is owned by another live instance RIGHT NOW. Don't give
            # up permanently — a brief overlap is common (a restart/redeploy where
            # the old process freed the port but is still draining an in-flight
            # turn keeps holding the flock). Retry in the background until it's
            # free, then start polling, so a contended boot self-heals in seconds
            # instead of staying scheduler-less until the next config reload. A
            # genuinely co-located instance just keeps waiting harmlessly.
            log.warning(
                "[scheduler] jobs.db at %s is owned by another instance — retrying "
                "every %.0fs in the background until it's free (if this persists, run "
                "each instance with a distinct PROTOAGENT_INSTANCE).",
                self.path,
                self._LOCK_RETRY_SECONDS,
            )
            self._stopping = False
            self._task = asyncio.create_task(self._await_lock_then_poll(), name="scheduler.local.lockwait")
            return
        self._stopping = False
        self._complete_deferred_migration()
        self._start_interrupted_recovery()
        self._recover_missed_fires()
        self._task = asyncio.create_task(self._poll_loop(), name="scheduler.local.poll")
        log.info(
            "[scheduler] local backend started: agent=%s db=%s",
            self.agent_name,
            self.path,
        )

    async def _await_lock_then_poll(self) -> None:
        """Retry the owner-lock until acquired (or stopped), then poll. Lets a
        scheduler that booted into a momentary lock contention recover on its own."""
        while not self._stopping:
            await asyncio.sleep(self._LOCK_RETRY_SECONDS)
            if self._stopping:
                return
            fd = _acquire_jobs_lock(self.path)
            if fd is not None:
                self._lock_fd = fd
                log.info(
                    "[scheduler] acquired jobs.db owner-lock after waiting — starting poll loop (agent=%s db=%s)",
                    self.agent_name,
                    self.path,
                )
                self._complete_deferred_migration()
                self._start_interrupted_recovery()
                self._recover_missed_fires()
                await self._poll_loop()
                return

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                # Expected — we just cancelled it.
                pass
            except Exception:  # noqa: BLE001
                # Anything else means the polling loop crashed during
                # shutdown. Log with traceback so we can debug; don't
                # re-raise (caller is in shutdown path, raising would
                # mask the original shutdown trigger).
                log.exception("[scheduler] polling task raised during stop")
            self._task = None
            log.info("[scheduler] local backend stopped")
        # Let in-flight fires finish briefly, then cancel any stragglers (the turn
        # continues server-side; we just stop awaiting it on shutdown).
        if self._fire_tasks:
            pending = list(self._fire_tasks)
            done, still = await asyncio.wait(pending, timeout=5)
            for t in still:
                t.cancel()
        # Release the owner-lock (ADR 0004) so another instance can take over.
        if self._lock_fd is not None:
            _release_jobs_lock(self.path, self._lock_fd)
            self._lock_fd = None

    # ── polling + firing ────────────────────────────────────────────────────

    async def _poll_loop(self) -> None:
        while not self._stopping:
            try:
                await self._tick()
            except Exception:  # noqa: BLE001
                log.exception("[scheduler] poll tick failed")
            try:
                await asyncio.sleep(_POLL_INTERVAL_S)
            except asyncio.CancelledError:
                return

    async def _tick(self) -> None:
        # Recovery may reach a disconnected receiver; keep it off the cadence
        # loop just like sends, and allow only one recovery pass at a time.
        if self._reconcile_task is None or self._reconcile_task.done():
            claims = self._pending_reconciliation()
            if claims:
                self._reconcile_task = asyncio.create_task(
                    self._reconcile_occurrences(claims), name="scheduler.reconcile")
                self._fire_tasks.add(self._reconcile_task)
                self._reconcile_task.add_done_callback(self._fire_tasks.discard)
        now = datetime.now(UTC)
        due = self._claim_due_jobs(now)
        for job in due:
            if self._followup_backed_off(job, now):
                # ADR 0129 S14 (#5270): skip this due occurrence while the follow-up is
                # backed off — nothing is claimed, fired or counted as a failure, and
                # next_fire is left where it is so the slot simply waits and fires once
                # on the first tick after the backoff elapses.
                continue
            message_id = self._claim_occurrence(job, advance_at=now)
            if not message_id:
                continue
            self._claimed_messages[job.id] = message_id
            # Fire OFF the poll loop: message/send blocks until the turn finishes,
            # which can be minutes — awaiting it here would stall the cadence and
            # (on the old 30s timeout) false-fail long turns into a re-fire storm.
            # Mark in-flight so the next tick won't re-claim a still-firing job.
            self._inflight_ids.add(job.id)
            cron = is_cron(job.schedule)
            # The durable claim already advanced cron atomically. One-shots
            # settle on response; uncertain sends remain quarantined.
            t = asyncio.create_task(self._fire_and_settle(job, cron), name=f"scheduler.fire.{job.id}")
            self._fire_tasks.add(t)
            t.add_done_callback(self._fire_tasks.discard)

    async def _fire_and_settle(self, job: Job, cron: bool) -> None:
        """Run a fire off the poll loop and settle the row when it lands.

        Cron jobs were already advanced at claim time; here we only resolve
        one-shots (delete on success, retry proven delivery failure). Clearing
        the in-memory guard never releases a durable unresolved claim."""
        try:
            with keep_awake.hold(f"scheduled run {job.id}"):
                ok = await self._fire(job)
            with closing(self._connect()) as db, db:
                reconciled = db.execute(
                    "SELECT task_state FROM occurrences WHERE job_id = ? AND next_fire = ? AND created_at = ?",
                    (job.id, job.next_fire, job.created_at),
                ).fetchone()
            if reconciled and reconciled["task_state"] in ("completed", "failed", "rejected", "canceled", "cancelled"):
                return  # Terminal bookkeeping was committed with the occurrence.
            if ok is None:
                return  # Unresolved delivery stays quarantined, including across restart.
            if not cron:
                if ok:
                    # `_fire` blocks for the whole agent turn, which can itself call
                    # `wait` again with this job's own id (a wait-chain resume) — that
                    # reschedules the row to a new `next_fire` before we get here. Scope
                    # the delete to the `next_fire` we actually claimed so we only ever
                    # remove the row we fired, never a fresher reschedule that landed
                    # mid-turn (#2751).
                    if self._delete_job(job.id, next_fire=job.next_fire, created_at=job.created_at):
                        self._publish_job_settled(job.id, "finished")
                else:
                    log.warning(
                        "[scheduler] one-shot fire failed for job %s; leaving for retry",
                        job.id,
                    )
            elif ok:
                # Auto-expiry (#2992): bump fire_count, then cancel the job once it
                # hits max_fires or outlives its TTL. One-shots don't need this —
                # they fire once and are removed above.
                if self._settle_cron_expiry(job):
                    self._publish_job_settled(job.id, "expired")
            else:
                log.warning(
                    "[scheduler] cron fire failed for job %s; will fire next slot",
                    job.id,
                )
        finally:
            self._claimed_messages.pop(job.id, None)
            self._inflight_ids.discard(job.id)

    def _notify_job(self, job: Job, text: str) -> None:
        """Queue an actionable owner notice after commit, outside the store lock."""
        if self._notify is None:
            return
        try:
            self._notify(
                text, f"/app/?{urlencode({'session': job.context_id})}",
                kind="notify", importance="high",
            )
        except Exception:  # noqa: BLE001 — delivery must not disrupt scheduling
            log.exception("[scheduler] could not queue notice for job %s", job.id)

    def _notify_failure(self, job: Job) -> None:
        self._notify_job(
            job,
            f"Scheduled job {job.id} has failed {FAILURE_NOTICE_AFTER} times in a row. "
            "Open its conversation to review the failure and fix the cause, or pause the job in Work.",
        )

    def _record_fire_outcome(self, job: Job, *, failure: str, db: sqlite3.Connection | None = None) -> bool:
        """Record whether the turn worked, and back a failing job off (#3376).

        Success resets the streak — a job that recovers is immediately back on its
        normal cadence, and the operator surface stops flagging it.

        Failure increments it and, past ``BACKOFF_AFTER_FAILURES``, defers the next
        fire past the already-scheduled next slot by skipping scheduled slots
        (doubling, capped at ``MAX_BACKOFF_SLOTS``). The base is the PERSISTED
        post-claim ``next_fire`` (#3381): a cron row is rolled forward one slot at
        claim time, so basing the delay on the stale in-memory pre-claim snapshot
        made the first eligible backoff a no-op and every later delay one slot short.
        The job is never disabled: the failure that prompted this was a transient
        backend outage, and silently switching off a job the operator depends on is
        worse than a slow retry. Backoff stops the daily burn of a whole turn on a
        broken job while keeping it self-healing.

        Best-effort when called alone. A supplied transaction owns commit and
        rollback, so errors propagate to keep occurrence settlement atomic. A true
        return value asks that caller to deliver the failure notice after commit.
        """
        if db is None:
            try:
                with self._lock, closing(self._connect()) as owned_db, owned_db:
                    owned_db.execute("BEGIN IMMEDIATE")
                    notice_due = self._record_fire_outcome(job, failure=failure, db=owned_db)
            except (sqlite3.DatabaseError, ValueError):
                log.exception("[scheduler] could not record the fire outcome for job %s", job.id)
                return False
            if notice_due:
                self._notify_failure(job)
            return notice_due

        notice_due = False
        if not self._owns_occurrence(db, job):
            return notice_due
        # Commit the known result and its dispatch state together: a crash
        # must not leave a quarantined claim with a cleared diagnostic.
        db.execute("UPDATE occurrences SET state = 'settled', ended_at = COALESCE(ended_at, ?) "
                   "WHERE job_id = ? AND next_fire = ? AND created_at = ?",
                   (_utc_now_iso(), job.id, job.next_fire, job.created_at))
        if failure:
            # Keep the failure on the run's own ledger row too (ADR 0135 D8):
            # ``jobs.last_error`` holds only the LATEST outcome, so a fire settled
            # without a task handle would otherwise leave run history with no error.
            db.execute("UPDATE occurrences SET diagnostic = ? WHERE job_id = ? AND next_fire = ? AND created_at = ?",
                       (failure, job.id, job.next_fire, job.created_at))
        if not failure:
            db.execute(
                "UPDATE jobs SET consecutive_failures = 0, last_error = NULL, last_ok = ? WHERE id = ?",
                (datetime.now(UTC).isoformat(), job.id),
            )
            return notice_due
        db.execute(
            "UPDATE jobs SET consecutive_failures = consecutive_failures + 1, last_error = ? WHERE id = ?",
            (failure, job.id),
        )
        row = db.execute("SELECT consecutive_failures, next_fire FROM jobs WHERE id = ?", (job.id,)).fetchone()
        streak = int(row["consecutive_failures"]) if row else 1
        notice_due = is_cron(job.schedule) and streak == FAILURE_NOTICE_AFTER
        if streak < BACKOFF_AFTER_FAILURES or not is_cron(job.schedule):
            return notice_due
        slots = min(2 ** (streak - BACKOFF_AFTER_FAILURES), MAX_BACKOFF_SLOTS)
        # Base the backoff on the PERSISTED post-claim next_fire, not the stale
        # pre-claim `job.next_fire` this fire carries (#3381). `_tick` already rolled
        # the row forward one slot via `_reschedule_or_delete` at claim time, so
        # computing from the in-memory pre-claim value made the first eligible backoff
        # a no-op (it recomputed the very slot the claim had already scheduled) and
        # every later delay one slot short. Fall back to the snapshot only if the row
        # somehow carries no next_fire.
        base = (row["next_fire"] if row else None) or job.next_fire
        try:
            nxt = datetime.fromisoformat(base)
        except ValueError:
            return notice_due
        for _ in range(slots):
            nxt = datetime.fromisoformat(_compute_next_fire(job.schedule, after=nxt, tz=job.timezone))
        db.execute("UPDATE jobs SET next_fire = ? WHERE id = ?", (nxt.isoformat(), job.id))
        db.execute("UPDATE occurrences SET expected_next = ? WHERE job_id = ? AND next_fire = ? AND created_at = ?",
                   (nxt.isoformat(), job.id, job.next_fire, job.created_at))
        log.error(
            "[scheduler] job %s has failed %d times in a row — backing off %d slot(s) to %s. Last error: %s",
            job.id,
            streak,
            slots,
            nxt.isoformat(),
            failure,
        )
        return notice_due

    def mark_expiry_notice_sent(self, job_id: str, generation: str) -> None:
        """Remember a published result notice for this generation across restart."""
        with self._lock:
            db = self._connect()
            try:
                with db:
                    db.execute(
                        "UPDATE jobs SET expiry_notice_sent = 1 "
                        "WHERE id = ? AND created_at = ? AND agent_name = ?",
                        (job_id, generation, self.agent_name),
                    )
            finally:
                db.close()

    def _settle_cron_expiry(self, job: Job, *, db: sqlite3.Connection | None = None) -> bool:
        """Post-fire bookkeeping for a recurring job (#2992): increment its
        ``fire_count`` and auto-cancel it once it reaches ``max_fires`` or its
        TTL (measured from ``created_at``) has elapsed. True only when the job
        was expired and its row deleted — with a caller-supplied ``db`` the
        delete commits with the caller's transaction, so publish after that."""
        own_db = db is None
        db = db or self._connect()
        # Own the write only when we opened the connection; a supplied db means the
        # caller already holds the per-file lock (#5122) — re-acquiring it here would
        # deadlock (threading.Lock is not reentrant).
        if own_db:
            self._lock.acquire()
        try:
            if own_db:
                db.execute("BEGIN IMMEDIATE")
            if not self._owns_occurrence(db, job):
                return False
            db.execute("UPDATE jobs SET fire_count = fire_count + 1 WHERE id = ?", (job.id,))
            row = db.execute("SELECT fire_count FROM jobs WHERE id = ?", (job.id,)).fetchone()
            expired = job.max_fires is not None and row["fire_count"] >= job.max_fires
            reason = f"max_fires ({row['fire_count']}/{job.max_fires})" if expired else ""
            if job.ttl and not expired:
                try:
                    expired = datetime.now(UTC) > job_expires_at(job)
                    if expired:
                        reason = f"TTL ({job.ttl} from {job.created_at})"
                except ValueError:
                    log.warning("[scheduler] job %s has unparseable ttl %r; ignoring", job.id, job.ttl)
            if expired:
                db.execute("DELETE FROM jobs WHERE id = ?", (job.id,))
                log.info("[scheduler] Job %s expired: reached %s", job.id, reason)
            if own_db:
                db.commit()
            return expired
        except sqlite3.DatabaseError:
            if not own_db:
                raise
            log.exception("[scheduler] expiry settlement failed for job %s", job.id)
            return False
        finally:
            if own_db:
                try:
                    db.close()
                finally:
                    self._lock.release()

    def _increment_fire_count(self, job_id: str) -> int:
        """Bump ``fire_count`` for a fired job and return the new value (0 if
        the row vanished — e.g. cancelled mid-turn — so no expiry triggers)."""
        with self._lock:
            db = self._connect()
            try:
                db.execute(
                    "UPDATE jobs SET fire_count = fire_count + 1 WHERE id = ? AND agent_name = ?",
                    (job_id, self.agent_name),
                )
                db.commit()
                row = db.execute(
                    "SELECT fire_count FROM jobs WHERE id = ? AND agent_name = ?",
                    (job_id, self.agent_name),
                ).fetchone()
                return int(row["fire_count"]) if row else 0
            except sqlite3.DatabaseError:
                log.exception("[scheduler] fire_count increment failed for job %s", job_id)
                return 0
            finally:
                db.close()

    def _delete_job(
        self, job_id: str, *, next_fire: str | None = None, created_at: str | None = None
    ) -> bool:
        """True only when a row was actually removed — a scoped delete that missed (a
        wait-chain resume rescheduled the job mid-turn, #2751) must not read as settled."""
        with self._lock:
            db = self._connect()
            try:
                if next_fire is not None:
                    cur = db.execute(
                        "DELETE FROM jobs WHERE id = ? AND agent_name = ? AND next_fire = ? "
                        "AND (? IS NULL OR created_at = ?)",
                        (job_id, self.agent_name, next_fire, created_at, created_at),
                    )
                else:
                    cur = db.execute("DELETE FROM jobs WHERE id = ? AND agent_name = ?", (job_id, self.agent_name))
                db.commit()
                return cur.rowcount > 0
            except sqlite3.DatabaseError:
                log.exception("[scheduler] delete failed for job %s", job_id)
                return False
            finally:
                db.close()

    def _context_execution_held(self, context_id: str) -> bool:
        """Armed-watch continuations live in the watch store, not jobs.db. Consulted by
        ``job_sessions.resolve`` when a replacement decides whether its settled
        predecessor's owner still has outstanding work it must queue behind."""
        try:
            if self._watch_store is None:
                from graph.watches.store import WatchStore

                self._watch_store = WatchStore()
            return self._watch_store.holds_execution(context_id)
        except Exception:  # noqa: BLE001 — uncertainty must not mint a fresh owner
            log.exception("[scheduler] watch ownership unavailable for %s; retaining owner", context_id)
            return True

    def _watch_holds_execution(self, job: Job) -> bool:
        if not (job.context_id or "").startswith("job:"):
            return False
        # A watch reaction fires INTO its owner while its own watch may still be
        # armed (a repeating watch stays active between fires). Exclude that one
        # watch so it cannot hold its own reaction out — any OTHER armed watch on
        # the owner still holds. This identifies the reaction's watch by id; it does
        # NOT infer continuation authorization from the prefix.
        own_watch_id = job.id[len("watch-"):] if job.id.startswith("watch-") else None
        try:
            if self._watch_store is None:
                from graph.watches.store import WatchStore

                self._watch_store = WatchStore()
            return self._watch_store.holds_execution(job.context_id, exclude_watch_id=own_watch_id)
        except Exception:  # noqa: BLE001 — failed reads cannot release an owner
            log.exception("[scheduler] watch ownership unavailable; holding %s", job.id)
            return True

    def _claim_occurrence(self, job: Job, *, advance_at: datetime | None = None) -> str | None:
        """Commit intent BEFORE any send. A crash after commit is deliberately unknown."""
        # Hold the shared per-file write lock (#5122) around this BEGIN IMMEDIATE
        # transaction so a same-process waiter queues on it instead of losing SQLite's
        # busy-handler poll. Acquired explicitly (not via ``with``) to keep this long
        # body un-reindented; released after close in the finally.
        db = self._connect()
        self._lock.acquire()
        try:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE id = ? AND agent_name = ?",
                             (job.id, self.agent_name)).fetchone()
            if row is None or row["created_at"] != job.created_at:
                return None
            if row["execution_hold"]:
                return None
            job.context_id = row["context_id"]
            job.execution_hold = row["execution_hold"]
            if (job.context_id or "").startswith("job:"):
                # Serialize by execution owner, including canceled/replaced
                # generations. An actively accepted/in-flight occurrence anywhere in
                # the owner holds EVERYTHING, including continuations — at most one
                # active invocation. Membership is the PERSISTED session identity,
                # never the job-id prefix or a shared interactive/Activity context:
                # a handle-less orphaned claim quarantines only its own owner, not
                # every later generation of the id or every job aimed at a chat.
                busy = db.execute(
                    "SELECT 1 FROM occurrences o JOIN job_sessions s "
                    "ON s.job_id = o.job_id AND s.created_at = o.created_at "
                    f"WHERE o.state IN ({_UNRESOLVED_STATES_SQL}) AND s.context_id = ? LIMIT 1",
                    (job.context_id,),
                ).fetchone()
                # Outstanding continuations of this owner (a session's root is a
                # DIFFERENT generation) — identified from persisted ownership, not the id
                # prefix. A root cron/one-shot fire waits behind every one of them; so
                # does an unrelated independent reaction of a repeating watch. A
                # restart-disposed continuation (D7) is parked for the operator, never
                # fireable again, so it holds nothing (the owner is free for NEW work).
                continuations = db.execute(
                    "SELECT j.id, j.created_at, EXISTS (SELECT 1 FROM occurrences o "
                    "WHERE o.message_id = s.parent_message_id) AS parent_live "
                    "FROM jobs j JOIN job_sessions s "
                    "ON j.id = s.job_id AND j.created_at = s.created_at "
                    f"WHERE j.context_id = ? AND s.root_job_id != j.id AND {_D7_PARKED_CONTINUATION_SQL}",
                    (job.context_id,),
                ).fetchall()
                self_key = (job.id, job.created_at)
                waiting = [c for c in continuations if (c["id"], c["created_at"]) != self_key]
                # Entry past that hold is authorized for the live continuation the
                # owner actually yielded for — the one whose persisted parent occurrence
                # exists. A fresh cron tick or a NEW reaction of a repeating watch has no
                # such parent and waits like any other new independent occurrence.
                mine = next((c for c in continuations if (c["id"], c["created_at"]) == self_key), None)
                authorized = bool(mine and mine["parent_live"])
                if not authorized and mine is not None and not any(c["parent_live"] for c in waiting):
                    # Continuations enqueued after the owner's turn settled carry no
                    # parent occurrence (resolve found nothing in flight), so none is
                    # "the" yielded-for one. They drain oldest generation first instead
                    # of each refusing on the other forever — which would also park the
                    # root cron behind the stuck pair, with recovery (which deliberately
                    # skips continuations) never releasing the owner.
                    head = min(continuations, key=lambda c: (c["created_at"], c["id"]))
                    authorized = (head["id"], head["created_at"]) == self_key
                if busy or (
                    (waiting or self._watch_holds_execution(job)) and not authorized
                ):
                    return None
            old = db.execute("SELECT * FROM occurrences WHERE job_id = ? AND next_fire = ? AND created_at = ?",
                             (job.id, job.next_fire, job.created_at)).fetchone()
            unresolved = db.execute(
                "SELECT 1 FROM occurrences WHERE job_id = ? AND created_at = ? "
                f"AND state IN ({_UNRESOLVED_STATES_SQL})",
                (job.id, job.created_at),
            ).fetchone()
            if unresolved:
                return None
            if advance_at is not None and row["next_fire"] != job.next_fire:
                return None
            expected = row["next_fire"]
            if advance_at is not None and is_cron(job.schedule):
                expected = _compute_next_fire(job.schedule, after=advance_at, tz=job.timezone)
                db.execute("UPDATE jobs SET next_fire = ?, last_fire = ? WHERE id = ?",
                           (expected, advance_at.isoformat(), job.id))
            # A refused task is terminal: a fresh message must re-enter admission,
            # rather than replay that task through transport deduplication.
            message_id = (old["message_id"] if old and old["task_state"] != "admission_refused"
                          else str(uuid.uuid4()))
            db.execute(
                "INSERT OR REPLACE INTO occurrences "
                "(job_id, next_fire, message_id, state, created_at, expected_next, previous_error) "
                "VALUES (?, ?, ?, 'claimed', ?, ?, ?)",
                (job.id, job.next_fire, message_id, job.created_at, expected, row["last_error"]),
            )
            db.execute("UPDATE occurrences SET job_snapshot = ? WHERE message_id = ?",
                       (json.dumps(job.as_dict()), message_id))
            db.execute("UPDATE jobs SET last_error = ? WHERE id = ?", (_DELIVERY_UNKNOWN, job.id))
            db.commit()
            return message_id
        except sqlite3.DatabaseError:
            log.exception("[scheduler] occurrence claim failed for %s; not sending", job.id)
            return None
        finally:
            try:
                db.close()
            finally:
                self._lock.release()

    def _owns_occurrence(self, db: sqlite3.Connection, job: Job) -> bool:
        row = db.execute("SELECT created_at, next_fire FROM jobs WHERE id = ? AND agent_name = ?",
                         (job.id, self.agent_name)).fetchone()
        claim = db.execute("SELECT expected_next FROM occurrences WHERE job_id = ? AND next_fire = ? AND created_at = ?",
                           (job.id, job.next_fire, job.created_at)).fetchone()
        expected = claim["expected_next"] if claim else job.next_fire
        return bool(row and row["created_at"] == job.created_at and row["next_fire"] == expected)

    def _finish_dispatch(self, job: Job, state: str) -> None:
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                claim = db.execute(
                    "SELECT state, task_state FROM occurrences WHERE job_id = ? AND next_fire = ? AND created_at = ?",
                    (job.id, job.next_fire, job.created_at),
                ).fetchone()
                if claim and (claim["state"] == "settled" or claim["task_state"] == "admission_refused"):
                    return
                if state == "running" and self._owns_occurrence(db, job):
                    # A turn that outlived the bounded fire wait has no outcome yet, and
                    # nothing may read as an error (#5106): restore the pre-claim value
                    # even over the bounded wait's interim "pending" diagnostic.
                    db.execute(
                        "UPDATE jobs SET last_error = (SELECT previous_error FROM occurrences "
                        "WHERE job_id = ? AND next_fire = ? AND created_at = ?) WHERE id = ?",
                        (job.id, job.next_fire, job.created_at, job.id),
                    )
                elif state != "unknown" and self._owns_occurrence(db, job):
                    # Cancellation and refused connections preserve the preceding outcome.
                    db.execute(
                        "UPDATE jobs SET last_error = (SELECT previous_error FROM occurrences "
                        "WHERE job_id = ? AND next_fire = ? AND created_at = ?) WHERE id = ? AND last_error = ?",
                        (job.id, job.next_fire, job.created_at, job.id, _DELIVERY_UNKNOWN),
                    )
                # ``ended_at`` is stamped only by a settle (run history, #5543).
                db.execute("UPDATE occurrences SET state = ?, ended_at = COALESCE(ended_at, ?) "
                           "WHERE job_id = ? AND next_fire = ? AND created_at = ? AND state != 'settled'",
                           (state, _utc_now_iso() if state == "settled" else None,
                            job.id, job.next_fire, job.created_at))
                db.commit()
            except sqlite3.DatabaseError:
                # Leaving 'claimed' is safe: recovery must not resend it.
                log.exception("[scheduler] could not settle occurrence for %s", job.id)
            finally:
                db.close()

    def _followup_backed_off(self, job: Job, now: datetime) -> bool:
        """Whether a recurring follow-up's due occurrence should be skipped because it is
        backed off (ADR 0129 S14, #5270).

        The server arms the backoff when a recurring follow-up whose origin chat is
        waiting on the operator keeps reporting nothing new (``server.a2a``); the shared
        registry lives in ``scheduler.followup_backoff`` because the scheduler must never
        import the server. Only recurring jobs are ever backed off — a one-shot or a
        ``wait:`` resume (an ISO schedule) never is, so is_cron gates this.

        The deadline is not the only exit: a backoff only makes sense while the origin chat
        is still waiting, so when one is armed we RE-TEST that each tick via the predicate
        the server injected (it owns the stores — import layering keeps them out of the
        scheduler). If the chat has stopped waiting (the operator answered the task or
        settled the decision), the backoff is cleared and the job fires now instead of
        stalling for the rest of the hour. A missing predicate (scheduler-only process) or
        an unreadable store means we fall back to the deadline / fire — never stay stuck. A
        registry hiccup fails open (fire normally) rather than stalling a job."""
        if not is_cron(job.schedule):
            return False
        try:
            from scheduler import followup_backoff

            if not followup_backoff.is_backed_off(job.id, job.created_at, now.timestamp()):
                return False
            # An idle backoff (#5859) was armed because nothing waited on the operator: it
            # holds on its deadline, unless the chat has STARTED waiting since, in which case
            # it clears and fires now so the waiting card isn't held back for up to a day.
            if followup_backoff.backoff_kind(job.id, job.created_at) == "idle":
                if followup_backoff.still_waiting(job.origin_session or "") is True:
                    followup_backoff.clear(job.id, job.created_at)
                    log.info("[scheduler] job %s's chat is now waiting on you — clearing its idle backoff", job.id)
                    return False
                return True
            # Armed and within the deadline — but re-test whether the chat is STILL waiting.
            # ``still_waiting`` is False only when a registered predicate reports "no longer
            # waiting"; ``None`` (no predicate) or ``True`` (still waiting) both hold the
            # backoff on its deadline, so the gate never stalls a job it can't re-evaluate.
            if followup_backoff.still_waiting(job.origin_session or "") is False:
                followup_backoff.clear(job.id, job.created_at)
                # The wait ended (answered / settled): quiet runs counted while waiting don't
                # carry into an idle backoff — the streak starts over.
                followup_backoff.mark_streak_restart(job.id, job.created_at)
                log.info(
                    "[scheduler] job %s is no longer waiting on you — clearing its follow-up backoff",
                    job.id,
                )
                return False
            return True
        except Exception:  # noqa: BLE001 — the backoff is an optimization, never a gate that can stall a fire
            log.exception("[scheduler] follow-up backoff check failed for %s; firing normally", job.id)
            return False

    def _claim_due_jobs(self, now: datetime) -> list[Job]:
        db = self._connect()
        try:
            rows = db.execute(
                "SELECT * FROM jobs WHERE agent_name = ? AND enabled = 1 AND execution_hold IS NULL AND next_fire <= ? "
                "AND NOT EXISTS (SELECT 1 FROM occurrences o WHERE o.job_id = jobs.id "
                "AND o.created_at = jobs.created_at AND "
                "(o.next_fire = jobs.next_fire AND o.state != 'retryable' "
                f"OR o.state IN ({_UNRESOLVED_STATES_SQL}))) "
                "ORDER BY next_fire ASC",
                (self.agent_name, now.isoformat()),
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            log.warning("[scheduler] _claim_due_jobs failed: %s", exc)
            return []
        finally:
            db.close()
        # Skip jobs already firing — message/send blocks for the whole turn, so a
        # slow turn would otherwise be re-claimed every tick and fire repeatedly.
        return [j for j in (_row_to_job(r) for r in rows) if j.id not in self._inflight_ids]

    def _reschedule_or_delete(self, job: Job, *, fired_at: datetime) -> None:
        """Cron jobs roll forward; one-shot jobs are deleted."""
        with self._lock:
            db = self._connect()
            try:
                if is_cron(job.schedule):
                    next_iso = _compute_next_fire(job.schedule, after=fired_at, tz=job.timezone)
                    db.execute(
                        "UPDATE jobs SET next_fire = ?, last_fire = ? WHERE id = ?",
                        (next_iso, fired_at.isoformat(), job.id),
                    )
                else:
                    db.execute("DELETE FROM jobs WHERE id = ?", (job.id,))
                db.commit()
            except sqlite3.DatabaseError:
                log.exception("[scheduler] reschedule failed for job %s", job.id)
            finally:
                db.close()

    def _recover_missed_fires(self) -> None:
        """Roll past-due jobs forward on startup.

        - Missed fires within the last 24h fire immediately on the next
          tick (we leave their ``next_fire`` in the past so the polling
          loop picks them up naturally).
        - Older missed fires are rescheduled forward without firing —
          firing a flood of stale prompts after a long downtime is worse
          than dropping them.
        """
        missed: list[Job] = []
        cutoff_recent = datetime.now(UTC) - timedelta(seconds=_MISSED_FIRE_WINDOW_S)
        # Hold the shared per-file write lock (#5122) for this BEGIN-less read/modify/write
        # recovery pass; acquired explicitly (not via ``with``) to keep this long body
        # un-reindented, released after close in the finally.
        db = self._connect()
        self._lock.acquire()
        try:
            # Make permanent quarantine loud: a claim with no task handle can never be
            # reconciled or resent, so an operator should see WHICH jobs carry one.
            orphans = db.execute(
                "SELECT DISTINCT job_id FROM occurrences "
                "WHERE state IN ('claimed', 'unknown') AND task_id IS NULL"
            ).fetchall()
            if orphans:
                log.warning(
                    "[scheduler] %d dispatch claim(s) have no task handle and stay quarantined, "
                    "never resent (%s); a replacement of such a job runs under a fresh execution owner",
                    len(orphans), ", ".join(sorted(o["job_id"] for o in orphans)),
                )
            rows = db.execute(
                # The unresolved-work exemption is per GENERATION: only this row's own
                # claimed/unknown/running occurrence keeps it out of stale-fire policy.
                # An orphaned claim from a replaced generation must not keep a newer
                # version alive past the recovery window (it would then run late).
                "SELECT * FROM jobs WHERE agent_name = ? AND enabled = 1 AND execution_hold IS NULL AND next_fire <= ? "
                "AND NOT EXISTS (SELECT 1 FROM occurrences o WHERE o.job_id = jobs.id "
                f"AND o.created_at = jobs.created_at AND (o.state IN ({_UNRESOLVED_STATES_SQL}) "
                "OR (o.state = 'retryable' AND o.task_state = 'admission_refused' AND o.next_fire = jobs.next_fire)))",
                (self.agent_name, cutoff_recent.isoformat()),
            ).fetchall()
            for row in rows:
                job = _row_to_job(row)
                # The stale-fire exemption is PER IDENTITY: only this job's own
                # execution owner can preserve it. An unrelated wait/watch sharing a
                # shared interactive chat (ADR 0053 one-pending-wait-per-chat applies
                # only at claim time) exempts nothing here.
                if (job.context_id or "").startswith("job:"):
                    session = db.execute(
                        "SELECT root_job_id FROM job_sessions WHERE job_id = ? AND created_at = ?",
                        (job.id, job.created_at),
                    ).fetchone()
                    # A job-owned continuation (its session's root is a DIFFERENT
                    # generation) pins its original due slot across downtime.
                    if session and session["root_job_id"] != job.id:
                        continue
                    # A root fire waits behind the SAME owner's unresolved occurrences
                    # or its own outstanding continuations — never another context's
                    # pending work, and never a restart-disposed continuation parked
                    # for the operator (D7 — it can never fire again, so it must not
                    # pin the root past the recovery window either). Continuation
                    # membership is read from persisted ownership, not the job-id prefix.
                    held = db.execute(
                        "SELECT 1 FROM occurrences o JOIN job_sessions s "
                        "ON o.job_id = s.job_id AND o.created_at = s.created_at "
                        f"WHERE s.context_id = ? AND o.state IN ({_UNRESOLVED_STATES_SQL}) "
                        "UNION ALL SELECT 1 FROM jobs j JOIN job_sessions cs "
                        "ON j.id = cs.job_id AND j.created_at = cs.created_at "
                        f"WHERE j.context_id = ? AND j.id != ? AND cs.root_job_id != j.id "
                        f"AND {_D7_PARKED_CONTINUATION_SQL} LIMIT 1",
                        (job.context_id, job.context_id, job.id),
                    ).fetchone()
                    if held or self._watch_holds_execution(job):
                        continue
                if is_cron(job.schedule):
                    next_iso = _compute_next_fire(job.schedule, tz=job.timezone)
                    missed.append(job)
                    db.execute(
                        "UPDATE jobs SET next_fire = ? WHERE id = ?",
                        (next_iso, job.id),
                    )
                    log.info(
                        "[scheduler] dropped stale fire for job %s; next at %s",
                        job.id,
                        next_iso,
                    )
                else:
                    # A one-shot whose own occurrence a restart parked (D7) keeps its
                    # jobs row as the S7 operator's only handle — Resume / Re-run /
                    # Drop resolve through it. It can never fire again on its own
                    # (_claim_due_jobs won't re-claim the disposed slot), so keeping
                    # it past the recovery window floods nothing; deleting it would
                    # destroy unresolved work (ADR 0129). This spares top-level and
                    # root one-shots too — the continuation check above only covers
                    # rows whose session root is a different generation.
                    parked = db.execute(
                        "SELECT 1 FROM occurrences o WHERE o.job_id = ? AND o.created_at = ? "
                        f"AND o.state IN ({_D7_DISPOSED_STATES_SQL}) LIMIT 1",
                        (job.id, job.created_at),
                    ).fetchone()
                    if parked:
                        log.info(
                            "[scheduler] keeping restart-interrupted one-shot job %s "
                            "past the recovery window for the operator (ADR 0129 D7)",
                            job.id,
                        )
                        continue
                    db.execute("DELETE FROM jobs WHERE id = ?", (job.id,))
                    log.info("[scheduler] dropped stale one-shot job %s", job.id)
            db.commit()
        except sqlite3.DatabaseError:
            missed.clear()
            log.exception("[scheduler] missed-fire recovery failed")
        finally:
            try:
                db.close()
            finally:
                self._lock.release()

        for job in missed:
            self._notify_job(
                job,
                f"Scheduled job {job.id} missed its run at {job.next_fire}; "
                "that run was skipped and the next run remains scheduled. "
                "Open its conversation to request a catch-up, or edit the schedule in Work.",
            )

    def _publish_turn(
        self,
        topic: str,
        *,
        session_id: str,
        origin: str,
        trigger: str,
        ok: bool | None = None,
        task_id: str = "",
        origin_session: str = "",
    ) -> None:
        """Emit a turn-lifecycle event (#1767) around the self-POST so an open console
        can render its typing indicator during an otherwise-invisible server-initiated
        turn. Best-effort — a publish failure never disturbs the fire.

        ``task_id`` (on ``turn.finished``, once the fire has answered) says WHICH turn
        ended, so a console holding a DIFFERENT live turn's control keeps it — an
        un-addressed finish used to clear whichever one was there, dropping a queued
        interjection with it.

        ``origin_session`` (ADR 0129) is the job's nullable origin provenance — the chat
        that created it — alongside ``session_id`` (the execution session) and ``trigger``
        (the job identity), so lifecycle consumers can attribute an isolated job turn
        without resolving the job row themselves."""
        if self._publish is None:
            return
        data: dict[str, Any] = {"session_id": session_id, "origin": origin, "trigger": trigger}
        if ok is not None:
            data["ok"] = ok
        if task_id:
            data["task_id"] = task_id
        if origin_session:
            data["origin_session"] = origin_session
        try:
            self._publish(topic, data)
        except Exception:  # noqa: BLE001 — the event is best-effort
            log.exception("[scheduler] %s publish failed for %s", topic, trigger)

    def _publish_job_settled(self, job_id: str, action: str) -> None:
        """``scheduler.changed`` once a job's ROW is really gone — ``finished`` (one-shot
        fired and removed) or ``expired`` (cron hit ``max_fires``/TTL). Published strictly
        AFTER the delete commits, never from the fire itself: ``turn.finished`` leaves
        ``_fire`` before ``_fire_and_settle`` touches the row, so only this event is a
        trustworthy "the job no longer exists" signal (``graph.directive_autofulfil``
        resolves directive links on it; the console drops the row from Schedules live).
        Same payload shape as the console's cancel/update publishes. Best-effort."""
        if self._publish is None:
            return
        try:
            self._publish("scheduler.changed", {"job_id": job_id, "action": action})
        except Exception:  # noqa: BLE001 — the event is best-effort
            log.exception("[scheduler] scheduler.changed publish failed for %s", job_id)

    def _auth_headers(self) -> dict[str, str]:
        """Credentials for a self-invocation — see ``auth.self_invocation_headers``."""
        from a2a_impl.auth import self_invocation_headers

        return self_invocation_headers(self._bearer, self._api_key)

    def _remember_task(self, job: Job, task_id: str) -> None:
        # Commit before awaiting another network operation. Failure leaves the
        # original claim quarantined; it must never become a retryable send. The shared
        # per-file write lock (#5122) wraps the connection so it releases only after the
        # transaction commits and the connection closes (reverse-order context exit).
        with self._lock, closing(self._connect()) as db, db:
            db.execute(
                "UPDATE occurrences SET task_id = ? WHERE job_id = ? AND next_fire = ? AND created_at = ?",
                (task_id, job.id, job.next_fire, job.created_at),
            )

    def _mark_sent(self, job: Job, sent_at: str) -> None:
        """Stamp the run's ``started_at`` (run history, #5543) once its send was
        accepted. Best-effort: a missing start time never disturbs the fire, and a
        resume of the same occurrence keeps the first send's time."""
        try:
            with self._lock, closing(self._connect()) as db, db:
                db.execute(
                    "UPDATE occurrences SET started_at = COALESCE(started_at, ?) "
                    "WHERE job_id = ? AND next_fire = ? AND created_at = ?",
                    (sent_at, job.id, job.next_fire, job.created_at),
                )
        except sqlite3.DatabaseError:
            log.exception("[scheduler] could not record the send time for job %s", job.id)

    def record_run_report(self, job_id: str, task_id: str, reported: bool) -> bool:
        """Record on a run's own ledger row whether it reported (ADR 0135 D8, #5543):
        ``True`` — its result card was posted to its chat; ``False`` — it completed
        with nothing to report. The server decides that after the turn ends (the
        scheduler never sees the answer) and calls this with the fire's job id and
        A2A task id. Matches the occurrence by its task handle; a turn that ended
        before the handle was stored falls back to that job's newest still-``claimed``
        handle-less occurrence. Returns whether a row was stamped. Best-effort —
        never raises; an unmatched run just keeps ``reported`` unknown."""
        if not job_id or not task_id:
            return False
        try:
            with self._lock, closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                agent_guard = ("AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.id = occurrences.job_id "
                               "AND j.agent_name != ?)")
                cur = db.execute(
                    f"UPDATE occurrences SET reported = ? WHERE job_id = ? AND task_id = ? {agent_guard}",
                    (int(bool(reported)), job_id, task_id, self.agent_name),
                )
                if not cur.rowcount:
                    cur = db.execute(
                        "UPDATE occurrences SET reported = ? WHERE rowid = ("
                        "SELECT rowid FROM occurrences WHERE job_id = ? AND task_id IS NULL "
                        "AND state = 'claimed' ORDER BY next_fire DESC, rowid DESC LIMIT 1) "
                        f"{agent_guard}",
                        (int(bool(reported)), job_id, self.agent_name),
                    )
                return cur.rowcount > 0
        except sqlite3.DatabaseError:
            log.exception("[scheduler] could not record whether job %s reported", job_id)
            return False

    async def _get_task(self, client, task_id: str) -> dict:
        response = await client.post(
            f"{self._invoke_url}/a2a",
            headers={"A2A-Version": "1.0", **self._auth_headers()},
            json={"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "GetTask",
                  "params": {"id": task_id}},
        )
        response.raise_for_status()
        return response.json()

    def _settle_task(self, job: Job, task_id: str, payload: dict) -> bool:
        result = payload.get("result") or {}
        task = result.get("task", result)
        state = str((task.get("status") or {}).get("state", "")).lower().removeprefix("task_state_")
        valid = not payload.get("error") and task.get("id") == task_id
        terminal = valid and state in {"completed", "failed", "rejected", "canceled", "cancelled"}
        diagnostic = (f"task {task_id} pending ({state or 'unknown'}): queued or running; "
                      "recorded when it ends, not automatically resent" if valid else
                      f"task {task_id} missing or unavailable; not automatically resent")
        failure = _a2a_turn_failure(payload) if terminal else ""
        canceled = state in {"canceled", "cancelled"}
        refused = terminal and canceled and (
            ((task.get("status") or {}).get("message") or {}).get("metadata", {}).get("admission_refused") is True
        )
        notice_due = False
        settled_action = ""  # the job ROW was removed — published only after the commit below
        # Shared per-file write lock (#5122) around the whole transaction; the inner
        # _record_fire_outcome/_settle_cron_expiry run on this same db and
        # must NOT re-acquire the non-reentrant lock.
        with self._lock, closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            claim = db.execute(
                "SELECT state, task_id, previous_error FROM occurrences WHERE job_id = ? AND next_fire = ? AND created_at = ?",
                (job.id, job.next_fire, job.created_at),
            ).fetchone()
            # A restart-disposed occurrence (ADR 0129 D7) is the operator's to resolve:
            # a racing reconciliation pass that read the claim list before the
            # disposition must not settle it into ordinary terminal bookkeeping.
            if (claim is None or claim["state"] in ("settled", "retryable", *_D7_DISPOSED_STATES)
                    or claim["task_id"] != task_id):
                return True
            # A 'running' occurrence is already known to be fine — the turn simply
            # outlived the bounded fire wait. While GetTask keeps answering with a
            # live pending task, keep that state and leave ``jobs.last_error`` alone;
            # a handle that stops resolving is a real unknown again and falls through
            # to the diagnostic below.
            still_running = claim["state"] == "running" and valid and not terminal
            owns = self._owns_occurrence(db, job)
            if terminal and owns:
                if canceled:
                    db.execute("UPDATE jobs SET last_error = ? WHERE id = ?", (claim["previous_error"], job.id))
                else:
                    notice_due = self._record_fire_outcome(job, failure=failure, db=db)
                if refused:
                    # Undo claim-time advancement; the same slot is still owed. No
                    # outcome, fire count, max_fires or TTL is consumed by admission.
                    db.execute("UPDATE jobs SET next_fire = ?, last_fire = ? WHERE id = ?",
                               (job.next_fire, job.last_fire, job.id))
                elif is_cron(job.schedule):
                    if self._settle_cron_expiry(job, db=db):
                        settled_action = "expired"
                else:
                    if db.execute("DELETE FROM jobs WHERE id = ?", (job.id,)).rowcount > 0:
                        settled_action = "finished"
            elif owns and not still_running:
                db.execute("UPDATE jobs SET last_error = ? WHERE id = ?", (diagnostic, job.id))
            settled = terminal and not refused
            db.execute(
                "UPDATE occurrences SET state = ?, task_state = ?, diagnostic = ?, "
                "ended_at = COALESCE(ended_at, ?) "
                "WHERE job_id = ? AND next_fire = ? AND created_at = ?",
                ("retryable" if refused else "settled" if terminal else ("running" if still_running else "unknown"),
                 "admission_refused" if refused else state if valid else "missing",
                 (failure or None) if terminal else diagnostic,
                 _utc_now_iso() if settled else None, job.id, job.next_fire, job.created_at),
            )
        if notice_due:
            self._notify_failure(job)
        if terminal:
            if failure:
                log.error("[scheduler] job %s fired but the turn FAILED: %s", job.id, failure)
            # Legacy accepted snapshots retain their ORIGINAL Activity context;
            # future routing in job_sessions must never rename their completion.
            self._publish_turn(
                "turn.finished", session_id=job.context_id or ACTIVITY_CONTEXT,
                origin="watch" if job.id.startswith("watch-") else "scheduler",
                trigger=job.id, ok=None if canceled else not failure, task_id=task_id,
                origin_session=job.origin_session or "",
            )
            if settled_action:
                self._publish_job_settled(job.id, settled_action)
        return terminal

    def _pending_reconciliation(self) -> list[sqlite3.Row]:
        """Unsettled claims a durable GetTask can still decide: only ACCEPTED sends
        carry a persisted task handle to read. A handle-less claim (a crash between
        claim and send, or a lost POST) is deliberately absent — there is nothing to
        query and a resend is never authorized (ADR 0129 D6: claims without
        recoverable handles stay quarantined). It holds only its own generation and
        its own, eventually orphaned, owner: ``job_sessions.resolve`` never hands
        that owner to a replacement generation, so cancel-and-recreate escapes it."""
        with closing(self._connect()) as db, db:
            claims = db.execute(
                f"SELECT * FROM occurrences WHERE state IN ({_UNRESOLVED_STATES_SQL}) "
                "AND task_id IS NOT NULL AND job_snapshot IS NOT NULL"
            ).fetchall()
        return [claim for claim in claims if claim["job_id"] not in self._inflight_ids]

    async def _reconcile_occurrences(self, claims=None) -> None:
        """Read durable snapshots only; a lost live subscription is not task loss."""
        import httpx

        for claim in self._pending_reconciliation() if claims is None else claims:
            if claim["job_id"] in self._inflight_ids:
                continue
            job = Job(**json.loads(claim["job_snapshot"]))
            try:
                async with httpx.AsyncClient(timeout=min(self._fire_timeout_s, 10)) as client:
                    payload = await self._get_task(client, claim["task_id"])
                self._settle_task(job, claim["task_id"], payload)
            except Exception:  # noqa: BLE001 — transport loss cannot authorize a resend
                log.warning("[scheduler] task %s reconciliation unavailable; not resending", claim["task_id"])

    # ── restart-interrupted turns (ADR 0129 D7, S6) ─────────────────────────

    def _start_interrupted_recovery(self) -> None:
        """Dispose the claims a restart interrupted, off the start() path (a resume is
        a whole turn). The claims stay 'claimed'/'unknown'/'running' until disposed, so
        the existing serialization holds meanwhile: no owner admits a new independent
        fire while its interrupted occurrence is undecided (D6). Runs whenever the
        recovery seam exists, even with nothing newly interrupted: the pass also repairs
        the Needs-you card of every occurrence still held from an EARLIER boot (S7 — an
        answer whose action a crash cut down must get its card back)."""
        if not self._interrupted_task_ids and self._interrupted_recovery is None:
            return
        t = asyncio.create_task(self._recover_interrupted_turns(), name="scheduler.interrupted")
        self._fire_tasks.add(t)
        t.add_done_callback(self._fire_tasks.discard)

    async def _recover_interrupted_turns(self) -> None:
        """Classify every restart-interrupted claim from its checkpoint and apply the
        D7 policy: (a) between steps / during a model call → resume automatically from
        the checkpoint; (b) during a tool call on a wait:/watch continuation → resume
        with the dangling call reported as interrupted; (b) on any other job and (c)
        no/unreadable checkpoint — including a STALE one, where the kill landed before
        the graph checkpointed this fire's prompt and the thread holds only an earlier
        turn's messages → ``interrupted_needs_operator`` (the S7 Needs-you item),
        except a recurring job's occurrence, which is skipped as ``interrupted`` so
        its next slot runs normally. At most one automatic resume per occurrence,
        counted on the row in the claim transaction."""
        interrupted, self._interrupted_task_ids = self._interrupted_task_ids, set()
        recovery, self._interrupted_recovery = self._interrupted_recovery, None
        claims = [c for c in self._pending_reconciliation() if c["task_id"] in interrupted]
        for claim in claims:
            try:
                await self._dispose_interrupted_claim(claim, recovery)
            except Exception:  # noqa: BLE001 — an undecided claim stays quarantined, never resent
                log.exception(
                    "[scheduler] interrupted-turn recovery failed for task %s; claim stays held",
                    claim["task_id"],
                )
        if recovery is not None:
            await self._ensure_held_occurrence_cards(recovery)

    async def _ensure_held_occurrence_cards(self, recovery) -> None:
        """Every occurrence still held ``interrupted_needs_operator`` must show a pending
        Needs-you card (ADR 0129 D7 S7). An answer acts AFTER the ledger CAS closes the
        record, so a crash in that window leaves the run held with an answered record and
        no card — and a disposal whose ledger write failed never had one. Runs after the
        disposal pass each boot, per occurrence and best-effort: the held row stays the
        durable fallback either way."""
        ensure = getattr(recovery, "ensure_needs_operator_decision", None)
        if ensure is None:
            return
        try:
            with closing(self._connect()) as db, db:
                held = db.execute(
                    "SELECT * FROM occurrences WHERE state = 'interrupted_needs_operator' "
                    "AND job_snapshot IS NOT NULL"
                ).fetchall()
        except sqlite3.DatabaseError:
            log.exception("[scheduler] could not read the held occurrences for card repair")
            return
        for claim in held:
            try:
                job = Job(**json.loads(claim["job_snapshot"]))
                try:
                    fired_after = parse_iso_to_utc(claim["next_fire"])
                except (TypeError, ValueError):
                    fired_after = None
                await ensure(
                    job_id=job.id,
                    context_id=job.context_id or "",
                    task_id=claim["task_id"] or "",
                    next_fire=claim["next_fire"],
                    created_at=claim["created_at"],
                    fired_after=fired_after,
                    prompt=job.prompt or "",
                )
            except Exception:  # noqa: BLE001 — the held row outlives a failed ledger write
                log.exception("[scheduler] could not repair the Needs-you item for %s", claim["job_id"])

    async def _dispose_interrupted_claim(self, claim: sqlite3.Row, recovery) -> None:
        job = Job(**json.loads(claim["job_snapshot"]))
        task_id = claim["task_id"]
        recurring = is_cron(job.schedule)
        continuation = job.id.startswith("wait:") or job.id.startswith("watch-")
        resumed_before = int(claim["auto_resumes"] or 0) if "auto_resumes" in claim.keys() else 0
        # When THIS occurrence fired: the anchor that tells its wake prompt apart from
        # an earlier turn's on the same reused thread (a recurring job's prompt text is
        # identical slot to slot). A kill after the task handle was saved but before
        # the graph checkpointed the prompt classifies as stale, not clean.
        try:
            fired_after = parse_iso_to_utc(claim["next_fire"])
        except (TypeError, ValueError):
            fired_after = None

        if resumed_before == 0 and recovery is not None:
            kind = await recovery.classify(job.context_id, fired_after=fired_after, prompt=job.prompt or "")
            resumable = kind == "clean" or (kind == "mid_tool_call" and continuation)
            if resumable and self._claim_auto_resume(claim):
                log.warning(
                    "[scheduler] resuming job %s from its checkpoint after a restart (task %s, %s)",
                    job.id, task_id, kind,
                )
                if await recovery.resume(
                    job.context_id,
                    task_id,
                    report_dangling=kind == "mid_tool_call",
                    fired_after=fired_after,
                    prompt=job.prompt or "",
                    # The live fire's turn context (_fire's A2A metadata) — the resumed
                    # turn must see ITSELF as the firing job, not as a pending schedule.
                    job_id=job.id,
                    origin="watch" if job.id.startswith("watch-") else "scheduler",
                    fence=list(job.fence) if job.fence else None,
                ):
                    # The task handle is now where the turn actually ended; normal
                    # reconciliation settles the occurrence through it, exactly once.
                    return
                # The resume could not act at all — fall through to the operator.
        else:
            # No seam (degraded boot), or the one automatic resume is spent: never
            # read or resume anything — the card for this occurrence is the operator's.
            kind = "no_checkpoint" if recovery is None else "resume_capped"

        if recurring and recovery is not None and kind in ("mid_tool_call", "resume_capped", "stale_checkpoint"):
            # The next slot fires either way (neither D7 state blocks the owner) and
            # reuses this execution session's thread: answer any dangling call with the
            # interruption report so the provider never sees a call without its result.
            await recovery.seal_dangling(job.context_id)
        if recurring and resumed_before == 0:
            state = "interrupted"
            diagnostic = (
                "occurrence interrupted by a restart; skipped — the next scheduled run "
                "fires normally (ADR 0129 D7)"
            )
        else:
            state = "interrupted_needs_operator"
            diagnostic = (
                "interrupted by a restart again after one automatic resume; waiting for "
                "an operator decision (ADR 0129 D7)"
                if resumed_before
                else "interrupted by a restart; waiting for an operator decision — not resent (ADR 0129 D7)"
            )
        if self._mark_interrupted_occurrence(claim, state, diagnostic) and recovery is not None:
            # The dead handle must not read as alive forever; the occurrence keeps
            # its D7 state either way (never settled-failed, never resent).
            await recovery.fail_task(task_id)
            raise_item = getattr(recovery, "raise_needs_operator_decision", None)
            if state == "interrupted_needs_operator" and raise_item is not None:
                # The S7 Needs-you item (Resume / Re-run / Drop), recorded in the job's
                # execution session through the decisions ledger. Best-effort and
                # idempotent per occurrence: the held row (+ the job's last_error) is
                # the durable fallback when the ledger write fails.
                try:
                    await raise_item(
                        job_id=job.id,
                        context_id=job.context_id or "",
                        task_id=task_id or "",
                        next_fire=claim["next_fire"],
                        created_at=claim["created_at"],
                        fired_after=fired_after,
                        prompt=job.prompt or "",
                    )
                except Exception:  # noqa: BLE001 — the held occurrence outlives a failed ledger write
                    log.exception("[scheduler] could not raise the Needs-you recovery item for %s", job.id)
        log.warning(
            "[scheduler] job %s occurrence interrupted by a restart → %s (task %s)",
            job.id, state, task_id,
        )

    def _claim_auto_resume(self, claim: sqlite3.Row) -> bool:
        """Count the automatic resume on the occurrence row BEFORE driving it, in its
        own claim transaction (D7): a crash during the resume still counts, so the
        next boot goes to the operator instead of looping. False when the row moved on
        or already spent its one resume."""
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT auto_resumes FROM occurrences WHERE job_id = ? AND next_fire = ? "
                    f"AND created_at = ? AND state IN ({_UNRESOLVED_STATES_SQL})",
                    (claim["job_id"], claim["next_fire"], claim["created_at"]),
                ).fetchone()
                if row is None or int(row["auto_resumes"] or 0) >= 1:
                    return False
                db.execute(
                    "UPDATE occurrences SET auto_resumes = auto_resumes + 1 "
                    "WHERE job_id = ? AND next_fire = ? AND created_at = ?",
                    (claim["job_id"], claim["next_fire"], claim["created_at"]),
                )
                db.commit()
                return True
            except sqlite3.DatabaseError:
                log.exception("[scheduler] could not claim the automatic resume for %s", claim["job_id"])
                return False
            finally:
                db.close()

    def _mark_interrupted_occurrence(self, claim: sqlite3.Row, state: str, diagnostic: str) -> bool:
        """Move an interrupted claim to its D7 disposition — never 'settled', never
        'failed', never resent. CAS on the unresolved states so a claim something else
        settled meanwhile is left alone. The job row's ``last_error`` gets the same
        diagnostic so the operator surface says why nothing ran."""
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                cur = db.execute(
                    "UPDATE occurrences SET state = ?, diagnostic = ? "
                    "WHERE job_id = ? AND next_fire = ? AND created_at = ? "
                    f"AND state IN ({_UNRESOLVED_STATES_SQL})",
                    (state, diagnostic, claim["job_id"], claim["next_fire"], claim["created_at"]),
                )
                if cur.rowcount:
                    db.execute(
                        "UPDATE jobs SET last_error = ? WHERE id = ? AND created_at = ?",
                        (diagnostic, claim["job_id"], claim["created_at"]),
                    )
                db.commit()
                return cur.rowcount > 0
            except sqlite3.DatabaseError:
                log.exception("[scheduler] could not mark interrupted occurrence for %s", claim["job_id"])
                return False
            finally:
                db.close()

    # ── the operator's Resume / Re-run / Drop on a held occurrence (D7, S7) ──

    def interrupted_operator_claim(self, job_id: str, next_fire: str, created_at: str) -> sqlite3.Row | None:
        """The held occurrence row an S7 recovery decision acts on, or None once it
        moved on (already acted on, or resolved some other way)."""
        db = self._connect()
        try:
            return db.execute(
                "SELECT * FROM occurrences WHERE job_id = ? AND next_fire = ? AND created_at = ? "
                "AND state = 'interrupted_needs_operator'",
                (job_id, next_fire, created_at),
            ).fetchone()
        except sqlite3.DatabaseError:
            log.exception("[scheduler] could not read the held occurrence for %s", job_id)
            return None
        finally:
            db.close()

    def drop_interrupted_occurrence(self, job_id: str, next_fire: str, created_at: str) -> bool:
        """Operator 'Drop' (ADR 0129 D7 S7): settle the held occurrence as dropped
        WITHOUT running anything. CAS on the held state — a second answer finds the row
        moved and does nothing. A one-shot's jobs row is finished (removed) like any
        settled one-shot; a recurring job keeps its row — the next slot is untouched —
        with ``last_error`` updated so the surface stops saying it waits on an operator."""
        diagnostic = "dropped by the operator after a restart interruption (ADR 0129 D7)"
        settled_action = ""
        dropped = False
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                dropped = db.execute(
                    "UPDATE occurrences SET state = 'settled', task_state = 'dropped', diagnostic = ?, "
                    "ended_at = COALESCE(ended_at, ?) "
                    "WHERE job_id = ? AND next_fire = ? AND created_at = ? AND state = 'interrupted_needs_operator'",
                    (diagnostic, _utc_now_iso(), job_id, next_fire, created_at),
                ).rowcount > 0
                if dropped:
                    row = db.execute(
                        "SELECT schedule FROM jobs WHERE id = ? AND created_at = ? AND agent_name = ?",
                        (job_id, created_at, self.agent_name),
                    ).fetchone()
                    if row is not None and is_cron(row["schedule"]):
                        db.execute(
                            "UPDATE jobs SET last_error = ? WHERE id = ? AND created_at = ?",
                            (diagnostic, job_id, created_at),
                        )
                    elif row is not None and db.execute(
                        "DELETE FROM jobs WHERE id = ? AND created_at = ?", (job_id, created_at)
                    ).rowcount > 0:
                        settled_action = "finished"
                db.commit()
            except sqlite3.DatabaseError:
                log.exception("[scheduler] could not drop the interrupted occurrence for %s", job_id)
                return False
            finally:
                db.close()
        if settled_action:
            self._publish_job_settled(job_id, settled_action)
        return dropped

    def rerun_interrupted_occurrence(self, job_id: str, next_fire: str, created_at: str) -> bool:
        """Operator 'Re-run' (ADR 0129 D7 S7): supersede the held occurrence and make the
        job due NOW, so the fresh turn goes through the ONE normal claim+fire path — a
        new occurrence with new message identity, from the job's own prompt. Never a
        resend of the interrupted dispatch. CAS on the held state (exactly once); the
        fresh claim then re-serializes against the execution owner like any fire."""
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                cur = db.execute(
                    "UPDATE occurrences SET state = 'settled', task_state = 'failed', diagnostic = ?, "
                    "ended_at = COALESCE(ended_at, ?) "
                    "WHERE job_id = ? AND next_fire = ? AND created_at = ? AND state = 'interrupted_needs_operator'",
                    (
                        "superseded by an operator re-run after a restart interruption (ADR 0129 D7); "
                        "the original dispatch was never recovered",
                        _utc_now_iso(), job_id, next_fire, created_at,
                    ),
                )
                if cur.rowcount:
                    db.execute(
                        "UPDATE jobs SET next_fire = ?, last_error = ? WHERE id = ? AND created_at = ? "
                        "AND agent_name = ?",
                        (
                            datetime.now(UTC).isoformat(),
                            "re-run by the operator after a restart interruption (ADR 0129 D7)",
                            job_id, created_at, self.agent_name,
                        ),
                    )
                db.commit()
                return cur.rowcount > 0
            except sqlite3.DatabaseError:
                log.exception("[scheduler] could not re-run the interrupted occurrence for %s", job_id)
                return False
            finally:
                db.close()

    def release_interrupted_occurrence(
        self, job_id: str, next_fire: str, created_at: str, *,
        state: str, diagnostic: str, task_state: str | None = None,
    ) -> bool:
        """Move a held occurrence out of ``interrupted_needs_operator`` after an operator
        resume (ADR 0129 D7 S7): to ``unknown`` once the resume drove the turn and the
        task handle holds its real outcome (normal reconciliation then settles it exactly
        once), or straight to ``settled`` when the resume could not act — never leaving
        the row parked behind a closed decision. CAS on the held state. A settle here
        finishes a one-shot/continuation's jobs row like every other settle
        (``_settle_task``, :meth:`drop_interrupted_occurrence`): once the occurrence is
        'settled' it no longer counts as D7-parked, so a leftover row would read as an
        outstanding continuation and wedge the owner's other fires. A recurring job keeps
        its row — only ``last_error`` changes."""
        settled_action = ""
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                cur = db.execute(
                    "UPDATE occurrences SET state = ?, task_state = COALESCE(?, task_state), diagnostic = ?, "
                    "ended_at = COALESCE(ended_at, ?) "
                    "WHERE job_id = ? AND next_fire = ? AND created_at = ? AND state = 'interrupted_needs_operator'",
                    (state, task_state, diagnostic, _utc_now_iso() if state == "settled" else None,
                     job_id, next_fire, created_at),
                )
                if cur.rowcount and state == "settled":
                    row = db.execute(
                        "SELECT schedule FROM jobs WHERE id = ? AND created_at = ? AND agent_name = ?",
                        (job_id, created_at, self.agent_name),
                    ).fetchone()
                    if row is not None and is_cron(row["schedule"]):
                        db.execute(
                            "UPDATE jobs SET last_error = ? WHERE id = ? AND created_at = ?",
                            (diagnostic, job_id, created_at),
                        )
                    elif row is not None and db.execute(
                        "DELETE FROM jobs WHERE id = ? AND created_at = ?", (job_id, created_at)
                    ).rowcount > 0:
                        settled_action = "finished"
                db.commit()
                released = cur.rowcount > 0
            except sqlite3.DatabaseError:
                log.exception("[scheduler] could not release the interrupted occurrence for %s", job_id)
                return False
            finally:
                db.close()
        if settled_action:
            self._publish_job_settled(job_id, settled_action)
        return released

    async def _fire(self, job: Job) -> bool | None:
        """Deliver a job by POSTing to the agent's own A2A endpoint.

        True means delivered, False means retryable delivery failure, and None
        means the occurrence is not settled here: either an ACCEPTED turn still
        running past the bounded wait (marked 'running'; reconciliation settles it
        when its task ends) or a genuine delivery unknown that must not be
        automatically retried.
        """
        import httpx

        message_id = self._claimed_messages.pop(job.id, None)
        if message_id is None:
            message_id = self._claim_occurrence(job)
        if message_id is None:
            return None

        # A2A 1.0 wire shape (ADR 0014 / #477). The loopback POSTs to the agent's
        # own a2a-sdk 1.1 handler, which rejects 0.3-shaped requests:
        #   - `A2A-Version: 1.0` header (else -32009 VERSION_NOT_SUPPORTED)
        #   - method `SendMessage` (the proto RPC name; 0.3's `message/send` →
        #     Method not found)
        #   - `role: ROLE_USER`, `parts: [{"text": …}]`, and contextId + metadata
        #     live ON the message (not at params level).
        headers = {"Content-Type": "application/json", "A2A-Version": "1.0"}
        headers.update(self._auth_headers())

        # Realtime: announce dispatch before the POST (ADR 0051). The early handle
        # lets us monitor the turn independently of that HTTP connection.
        if self._publish is not None:
            try:
                self._publish(
                    "scheduler.fired",
                    {
                        "job_id": job.id,
                        "schedule": job.schedule,
                        "prompt": (job.prompt or "")[:200],
                    },
                )
            except Exception:  # noqa: BLE001 — the event is best-effort
                log.exception("[scheduler] fired-event publish failed for %s", job.id)

        # A watch-reaction one-shot carries a `watch-<id>` job id (graph/watches →
        # sdk.run_in_session); everything else is an ordinary `scheduler` fire. ONE origin
        # value serves both the bus event and the A2A metadata below — they used to
        # disagree (the bus got the raw `watch-<id>` job id, the wire got `watch`), which
        # only worked because the console pattern-matched both forms. The job id still
        # travels as `trigger`, so nothing loses the per-watch detail.
        is_watch = job.id.startswith("watch-")
        is_wait = job.id.startswith("wait:")
        # A goal drive turn (graph.goals.types.GOAL_RUN_JOB_PREFIX — matched literally, the
        # scheduler doesn't import graph). Its origin stays `scheduler` (every origin set keys
        # off that); the job id travels as `trigger`, which is how the console tells it apart.
        is_goal_run = job.id.startswith("goal-run:")
        fire_origin = "watch" if is_watch else "scheduler"

        # Turn-lifecycle events (#1767): keep scheduled/watch turns visible while
        # awaiting their outcome. Emit `turn.started` before the POST and
        # `turn.finished` only after a terminal snapshot is durably settled so
        # the console renders its typing indicator, labelled by trigger. The session id is
        # the fire's context (a `wait`/`run_in_session` resume lands in a chat session; a
        # plain cron lands in its durable job session).
        session_id = job.context_id
        if not session_id or session_id == ACTIVITY_CONTEXT:
            # Dispatch invariant (ADR 0129 D6): a fire never runs on the shared
            # Activity session. Enforced explicitly rather than by `assert` —
            # ``python -O`` strips asserts, which would silently route the fire
            # there, and a tripped assert would escape ``_fire`` untyped after the
            # claim. Refuse the send and hold the row (``_claim_due_jobs`` skips
            # held rows) so an unrouted job stalls loudly until it is re-owned;
            # nothing was sent, so the occurrence stays retryable under the same
            # message identity.
            log.error(
                "[scheduler] refusing to fire job %s: no isolated execution owner "
                "(context %r); holding the job", job.id, session_id,
            )
            try:
                with self._lock, closing(self._connect()) as db, db:
                    db.execute(
                        "UPDATE jobs SET execution_hold = ? WHERE id = ? AND created_at = ?",
                        ("missing execution owner; fire refused, not sent", job.id, job.created_at),
                    )
            except sqlite3.DatabaseError:
                log.exception("[scheduler] could not hold unrouted job %s", job.id)
            self._finish_dispatch(job, "retryable")
            return False
        self._publish_turn(
            "turn.started", session_id=session_id, origin=fire_origin, trigger=job.id,
            origin_session=job.origin_session or "",
        )

        # Wake-framing (ADR 0079): a scheduled/watch fire delivered a bare prompt, so the agent
        # had no idea WHY it was awake (a cron sweep? a watch trip? a wait resume?). Prepend a
        # one-line "why you're awake" header and point it at <working_state> so it orients before
        # acting, and set a distinct `watch` origin so a watch reaction is no longer masquerading
        # as an ordinary scheduler fire (server.turn_control._AUTONOMOUS_ORIGINS recognizes both).
        if is_watch:
            wake_header = "[Autonomous wake — a watch you set has tripped. Orient from <working_state>, then:]"
        elif is_wait:
            wake_header = "[Autonomous wake — a wait you scheduled has elapsed. Continue:]"
        elif is_goal_run:
            wake_header = "[Autonomous wake — driving your active goal. Orient from <working_state>, then:]"
        else:
            wake_header = (
                "[Autonomous wake — scheduled run. Orient from <working_state>. The job prompt below is "
                "your only standing instruction; notes from earlier runs are history, not rules. Before "
                "reporting an item as still open or unchanged, re-check its source of truth (tracker, "
                "store, inbox) on this run, then:]"
            )
        # Control-command jobs must remain slash-first: prepending the autonomous
        # header turns `/self-improve` into ordinary lead-agent text and bypasses
        # the bounded reviewer/tool policy entirely.
        wake_prompt = job.prompt if job.id.startswith("self-improvement-") else f"{wake_header}\n\n{job.prompt}"

        body = {
            "jsonrpc": "2.0",
            "id": message_id,
            "method": "SendMessage",
            "params": {
                "configuration": {"returnImmediately": True},
                "message": {
                    "role": "ROLE_USER",
                    "parts": [{"text": wake_prompt}],
                    "messageId": message_id,
                    # Persisted execution owner, also used by lifecycle events.
                    "contextId": session_id,
                    # Scheduler bookkeeping for this fire (origin + job id) —
                    # informational; the handler doesn't require these keys. `origin`
                    # is `watch` for a watch reaction, else `scheduler` (ADR 0079).
                    "metadata": {
                        "scheduler_job_id": job.id,
                        "scheduler_kind": "local",
                        "origin": fire_origin,
                        # The creating turn's tool fence: every fresh pass stamps its own
                        # fence (an unfenced one stamps ``[]``), so a fire into a chat
                        # context no longer inherits one — it must carry its creator's.
                        **({"subagent_fence": list(job.fence)} if job.fence else {}),
                    },
                },
            },
        }
        ok: bool | None = False
        task_id = ""
        dispatch_state = "unknown"
        sent_at = _utc_now_iso()
        try:
            async with httpx.AsyncClient(timeout=self._fire_timeout_s) as client:
                r = await client.post(f"{self._invoke_url}/a2a", headers=headers, json=body)
                if r.status_code < 400:
                    # Sent, not merely claimed: the receiver answered this dispatch.
                    self._mark_sent(job, sent_at)
                    initial = r.json()
                    task_id = task_id_from_response(initial)
                    if task_id:
                        self._remember_task(job, task_id)
                        # Bound this wait; subsequent ticks use the same durable handle.
                        try:
                            async with asyncio.timeout(self._fire_timeout_s):
                                payload = initial
                                while not self._settle_task(job, task_id, payload):
                                    await asyncio.sleep(_POLL_INTERVAL_S)
                                    payload = await self._get_task(client, task_id)
                        except TimeoutError:
                            # Accepted and still going (#5106): typically queued behind a
                            # long turn on the same thread, or a long turn itself. That is
                            # not a delivery unknown — the send was ACCEPTED (a task_id
                            # exists) and only this bounded wait ran out. The occurrence
                            # goes 'running' (task handle kept, no last_error, no failure
                            # or backoff), keeps holding its owner so the job cannot fire
                            # again meanwhile (D6), and every tick reads the task until it
                            # ends, then settles it — and publishes turn.finished — once.
                            dispatch_state = "running"
                            log.info(
                                "[scheduler] job %s still running after %gs; will settle "
                                "when its task ends (task %s)",
                                job.id,
                                self._fire_timeout_s,
                                task_id,
                            )
                            return None
                        # Settlement owns retry disposition too; the outer legacy
                        # bookkeeping must not consume a refused occurrence.
                        with closing(self._connect()) as db:
                            claim = db.execute(
                                "SELECT state FROM occurrences WHERE job_id = ? AND next_fire = ? AND created_at = ?",
                                (job.id, job.next_fire, job.created_at),
                            ).fetchone()
                        if claim and claim["state"] == "retryable":
                            dispatch_state = "retryable"
                            return None
                        dispatch_state = "settled"
                        return True
            dispatch_state = "retryable"
            if r.status_code >= 400:
                log.error(
                    "[scheduler] fire failed for job %s: HTTP %d %s",
                    job.id,
                    r.status_code,
                    r.text[:200],
                )
                return False
            # Delivered — but "delivered" is not "worked" (#3376). A failed turn
            # answers 200 with a failed task in the body, so read the outcome before
            # calling this a success.
            try:
                payload = initial
                failure = _a2a_turn_failure(payload)
                # The durable task id this fire ran under — stamped on `turn.finished`
                # below so a console can tell WHICH turn ended (a2a_impl.wire).
                task_id = task_id_from_response(payload)
                canceled = _a2a_turn_canceled(payload)
            except Exception:  # noqa: BLE001 — an unreadable body remains unresolved
                failure, canceled = "", False
            result = payload.get("result", {}) if isinstance(payload, dict) else {}
            result = result.get("task", result)
            completed = str((result.get("status") or {}).get("state", "")).upper() in {"COMPLETED", "TASK_STATE_COMPLETED"}
            if not failure and not canceled and not completed:
                dispatch_state = "unknown"
                return None
            dispatch_state = "settled"
            if canceled:
                # Stopped, not failed: leave the streak and last_ok exactly as they were.
                log.info("[scheduler] job %s fired but the turn was canceled", job.id)
                ok = None  # no outcome on turn.finished either — just clear the indicator
                return True
            self._record_fire_outcome(job, failure=failure)
            if failure:
                # INFO would bury it: this is the line that was missing while a job
                # ran broken for six days.
                log.error("[scheduler] job %s fired but the turn FAILED: %s", job.id, failure)
            else:
                log.info("[scheduler] fired job %s", job.id)
            # `ok` rides the turn.finished event the console renders. It used to mean
            # "delivered", which drew a successful turn over a failed one; it now means
            # what it says. Delivery is still True — the cron row settles normally, and
            # backoff (not the return value) is what throttles a failing job.
            ok = not failure
            return True
        except httpx.ConnectError as exc:
            if task_id:
                # A refusal during GetTask says nothing about the accepted send.
                dispatch_state = "unknown"
                return None
            # Only an explicit refusal proves the receiver did not accept this
            # request. Windows ConnectEx can report ERROR_CONNECTION_REFUSED
            # (1225) as winerror with errno=EINVAL, while Winsock uses 10061.
            cause: BaseException | None = exc
            refused = False
            while cause is not None:
                if isinstance(cause, OSError) and (
                    cause.errno in (errno.ECONNREFUSED, 10061)
                    or getattr(cause, "winerror", None) in (10061, 1225)
                ):
                    refused = True
                    break
                cause = cause.__cause__ or cause.__context__
            if refused:
                dispatch_state = "retryable"
                log.info("[scheduler] deferring fire for job %s — connection refused; will retry", job.id)
                return False
            log.warning("[scheduler] %s: %s", job.id, _DELIVERY_UNKNOWN)
            return None
        except Exception:  # noqa: BLE001
            dispatch_state = "unknown"
            log.exception("[scheduler] %s: %s", job.id, _DELIVERY_UNKNOWN)
            return None
        finally:
            self._finish_dispatch(job, dispatch_state)
            # Timeout/cancellation is not evidence that the receiver's turn ended.
            if dispatch_state != "unknown" and not task_id:
                self._publish_turn(
                    "turn.finished",
                    session_id=session_id,
                    origin=fire_origin,
                    trigger=job.id,
                    ok=ok,
                    task_id=task_id,
                    origin_session=job.origin_session or "",
                )

    def _generate_id(self) -> str:
        # Agent-name prefix keeps cross-agent IDs distinct in shared
        # observability surfaces (audit log, dashboards) even though
        # the DB row is already namespaced by agent_name.
        return f"{self.agent_name}-{uuid.uuid4().hex[:12]}"


def _row_to_run(row: Any) -> dict[str, Any]:
    """Shape one ``occurrences`` row into a run-history entry (see ``list_runs``)."""
    state, task_state, diagnostic = row["state"], row["task_state"], row["diagnostic"]
    ok: bool | None = None
    if state == "settled":
        if task_state == "completed":
            ok = True
        elif task_state in ("failed", "rejected") or (task_state is None and diagnostic):
            ok = False
    # Rows read before the timing columns existed (or shaped by hand) carry none of them.
    keys = row.keys()
    started_at = row["started_at"] if "started_at" in keys else None
    reported = row["reported"] if "reported" in keys else None
    # An end time belongs to a settled run only; a re-opened row never shows a stale one.
    ended_at = row["ended_at"] if state == "settled" and "ended_at" in keys else None
    return {
        "job_id": row["job_id"],
        "scheduled_for": row["next_fire"],
        "state": state,
        "task_state": task_state,
        "ok": ok,
        # A 'running' row's diagnostic is only the interim "pending" note (#5106) —
        # the turn outlived the bounded wait and nothing about it is an error.
        "error": None if state == "running" or ok else diagnostic,
        "task_id": row["task_id"],
        "message_id": row["message_id"],
        # The job generation this run belongs to (a re-created id starts a new one).
        "job_created_at": row["created_at"],
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_s": _duration_s(started_at, ended_at),
        # Only a COMPLETED run reported or stayed quiet; anything else is unknown.
        "reported": bool(reported) if ok and reported is not None else None,
    }


def _encode_run_cursor(next_fire: str, created_at: str, rowid: int) -> str:
    """A run's place in the ``list_runs`` order as an opaque URL-safe token."""
    raw = json.dumps([next_fire, created_at, rowid], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_run_cursor(cursor: Any) -> tuple[str, str, int]:
    """Read back :func:`_encode_run_cursor`; anything else is a ``ValueError``."""
    problem = ValueError("Invalid run-history cursor.")
    if not isinstance(cursor, str) or not cursor:
        raise problem
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        key = json.loads(raw.decode())
    except (binascii.Error, ValueError, RecursionError):  # bad base64, UTF-8 or JSON
        raise problem from None
    if not isinstance(key, list) or len(key) != 3:
        raise problem
    next_fire, created_at, rowid = key
    # ``bool`` is an ``int``; a row id never is one.
    if not isinstance(next_fire, str) or not isinstance(created_at, str) or type(rowid) is not int:
        raise problem
    if not 0 <= rowid < 2**63:  # outside what SQLite can bind
        raise problem
    return next_fire, created_at, rowid


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _duration_s(started_at: Any, ended_at: Any) -> float | None:
    """Seconds from a run's send to its settle; ``None`` unless both are readable."""
    if not started_at or not ended_at:
        return None
    try:
        return (datetime.fromisoformat(ended_at) - datetime.fromisoformat(started_at)).total_seconds()
    except (TypeError, ValueError):
        return None


def _row_to_job(row: Any) -> Job:
    keys = row.keys()
    return Job(
        id=row["id"],
        prompt=row["prompt"],
        schedule=row["schedule"],
        agent_name=row["agent_name"],
        next_fire=row["next_fire"],
        last_fire=row["last_fire"],
        enabled=bool(row["enabled"]),
        created_at=row["created_at"],
        timezone=row["timezone"] if "timezone" in keys else None,
        context_id=row["context_id"] if "context_id" in keys else None,
        execution_hold=row["execution_hold"] if "execution_hold" in keys else None,
        origin_session=row["origin_session"] if "origin_session" in keys else None,
        result_destination=row["result_destination"] if "result_destination" in keys else "origin",
        ttl=row["ttl"] if "ttl" in keys else None,
        expiry_notice_sent=bool(row["expiry_notice_sent"]) if "expiry_notice_sent" in keys else False,
        max_fires=row["max_fires"] if "max_fires" in keys else None,
        fire_count=int(row["fire_count"] or 0) if "fire_count" in keys else 0,
        consecutive_failures=(int(row["consecutive_failures"] or 0) if "consecutive_failures" in keys else 0),
        last_error=row["last_error"] if "last_error" in keys else None,
        last_ok=row["last_ok"] if "last_ok" in keys else None,
        fence=_load_fence(row["fence"] if "fence" in keys else None),
    )


def _creating_fence() -> list[str]:
    """The tool fence of the turn creating a job (``graph.fence_scope``; ``[]`` outside
    a turn). Best-effort import: an unavailable scope is "no turn"."""
    try:
        from graph.fence_scope import current_fence
    except Exception:  # noqa: BLE001
        return []
    return current_fence()


def _load_fence(raw) -> list[str]:
    """A stored ``fence`` (JSON list) → list; NULL → ``[]`` (unfenced). A value that
    can't be read fails CLOSED — the fire runs with no tools, never unfenced."""
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        value = None
    if not isinstance(value, list):
        log.warning("[scheduler] unreadable job fence %r — the fire runs with no tools", raw)
        return [_DENY_ALL]
    from graph.tool_renames import migrate_tool_names

    # A row written before ADR 0125 may fence on the removed memory tool names.
    return migrate_tool_names([str(t) for t in value], source="stored job fence")


# ``graph.middleware.subagent_fence.FENCE_DENY_ALL`` — spelled here so reading a row
# never imports the middleware stack.
_DENY_ALL = "<no tools>"
