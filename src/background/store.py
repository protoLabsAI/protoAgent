"""BackgroundStore — a durable SQLite registry of background subagent jobs (ADR 0050).

A background job is a delegation the lead agent fired with ``run_in_background`` and
kept working past — it runs as its own detached A2A turn (see ``background.manager``).
This store is the registry that maps a job to the **chat session that spawned it**, so
the completion can be drained back into that session's next turn exactly once.

The mechanics mirror the inbox/scheduler stores: WAL sqlite, instance-scoped path, one
row per job. The ``notified`` flag is the linchpin — ``drain_pending`` returns completed
jobs and flips it atomically, so a completion is announced to the model exactly once.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from infra.sqlite_locks import file_lock

log = logging.getLogger("protoagent.background")

STATUSES = ("running", "completed", "failed", "canceled")
_TERMINAL = ("completed", "failed", "canceled")
# The `error` a job reconciled at startup carries (#3945): its detached turn died with the process.
INTERRUPTED_ERROR = "interrupted: the server restarted before the job finished"
INTERRUPTED_RESULT = "Interrupted — the background turn did not complete before a restart."


@dataclass
class BackgroundJob:
    id: str
    agent_name: str
    origin_session: str
    subagent_type: str
    description: str
    prompt: str
    status: str
    result: str
    notified: bool
    created_at: str
    completed_at: str | None
    a2a_task_id: str = ""  # the detached turn's A2A task id — the handle for stop_task
    # The spawning thread was incognito (ADR 0069 D3b → ADR 0070): the completion
    # must leave NO memory trail — no push-resume nudge, no knowledge-store indexing.
    # The report still lives here (jobs.db) and drains into the origin session normally.
    origin_incognito: bool = False
    # The spawning turn's id (#1766): every job a single fan-out turn spawns shares one
    # ``batch_id`` (task_batch's N specs, or several task(run_in_background=True) in one
    # turn), so the completions coalesce into ONE push-resume when the last member settles
    # instead of N drip-fed briefings. ``None`` for a lone / plugin spawn (a singleton).
    batch_id: str | None = None
    # Dismissed from the console Background-agents panel (#1808). A soft flag, NOT a delete:
    # the row (and its ``result``) is retained so the chat's report card can still open the
    # FULL report by id after the worker is dismissed — the report is the deliverable and
    # outlives the disposable worker (ADR 0070). ``list`` hides dismissed jobs from the panel;
    # ``get`` still returns them, so ``GET /api/background/{id}`` keeps working.
    dismissed: bool = False
    # Created by ``spawn_work`` — a deterministic coroutine (``delegate_to``,
    # ``knowledge_ingest``) rather than an LLM subagent turn (#2363). The distinction is
    # what the RESULT IS, and it drives delivery policy in the drain: a ``spawn`` job's
    # result is a *report* an autonomous worker wrote (excerpt + knowledge-store pointer,
    # ADR 0070 D2), while a ``spawn_work`` job's result is the *deliverable* the caller
    # dispatched and is waiting on — truncating it destroys the thing that was asked for.
    # Recorded as a FACT about the job, not a per-caller policy knob: core owns the policy
    # so a plugin spawning work can't get its own context budget wrong.
    deterministic: bool = False
    # A deterministic job whose result is another room participant's own words.
    # Background ``delegate_to`` stamps the target here; ingest and other work leave it
    # blank. The drain uses this explicit identity instead of parsing ``description``.
    result_author: str = ""
    # The tool fence of the turn that spawned the job (#1639/#2972): its push-resume nudge
    # into the origin session runs under it, so work a fenced turn left behind never
    # comes back as an unfenced turn. ``[]`` = the spawning turn was unfenced.
    origin_fence: list[str] = field(default_factory=list)
    # Why a job that did not complete failed (#3945) — the terminal error the turn ended
    # on (a provider 429, a crash, a stall), kept apart from ``result`` (what the turn
    # managed to SAY, often nothing). Without it a failed job's row and its completion
    # notification carried an empty result, and the agent guessed at the cause.
    error: str = ""
    # The identity the PEER gave a background delegation (#5053): its A2A task id and the
    # messageId we sent, recorded the moment the peer accepts the message. "running" with a
    # peer task id is a request the peer holds; without one it never got that far — the
    # difference between a known in-flight (or failed) request and a silent loss.
    peer_task_id: str = ""
    peer_message_id: str = ""
    # The earlier job this delegation amends (#5053) — the link a peer otherwise has no way
    # to make, since each background delegation opens its own peer context.
    amends: str = ""
    resume_attempted: bool = False

    @property
    def delivery(self) -> str:
        """Where the job's outcome is on its way back to the origin session (#5053):
        ``in_flight`` (still running), ``undelivered`` (terminal, not yet drained into a
        turn) or ``delivered`` (drained, exactly once)."""
        if self.status == "running":
            return "in_flight"
        return "delivered" if self.notified else "undelivered"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "agent_name": self.agent_name,
            "origin_session": self.origin_session,
            "subagent_type": self.subagent_type,
            "description": self.description,
            "status": self.status,
            "result": self.result,
            "notified": self.notified,
            "created_at": self.created_at,
            "completed_at": self.completed_at,
            "a2a_task_id": self.a2a_task_id,
            "origin_incognito": self.origin_incognito,
            "batch_id": self.batch_id,
            "dismissed": self.dismissed,
            "deterministic": self.deterministic,
            "result_author": self.result_author,
            "error": self.error,
            "peer_task_id": self.peer_task_id,
            "peer_message_id": self.peer_message_id,
            "amends": self.amends,
            "delivery": self.delivery,
        }


def _row_to_job(row: sqlite3.Row) -> BackgroundJob:
    keys = row.keys()
    return BackgroundJob(
        id=row["id"],
        agent_name=row["agent_name"],
        origin_session=row["origin_session"],
        subagent_type=row["subagent_type"],
        description=row["description"],
        prompt=row["prompt"],
        status=row["status"],
        result=row["result"] or "",
        notified=bool(row["notified"]),
        created_at=row["created_at"],
        completed_at=row["completed_at"],
        a2a_task_id=(row["a2a_task_id"] if "a2a_task_id" in keys else "") or "",
        origin_incognito=bool(row["origin_incognito"] if "origin_incognito" in keys else 0),
        batch_id=(row["batch_id"] if "batch_id" in keys else None) or None,
        dismissed=bool(row["dismissed"] if "dismissed" in keys else 0),
        deterministic=bool(row["deterministic"] if "deterministic" in keys else 0),
        result_author=(row["result_author"] if "result_author" in keys else "") or "",
        origin_fence=_load_fence(row["origin_fence"] if "origin_fence" in keys else ""),
        error=(row["error"] if "error" in keys else "") or "",
        peer_task_id=(row["peer_task_id"] if "peer_task_id" in keys else "") or "",
        peer_message_id=(row["peer_message_id"] if "peer_message_id" in keys else "") or "",
        resume_attempted=bool(row["resume_attempted"] if "resume_attempted" in keys else 0),
        amends=(row["amends"] if "amends" in keys else "") or "",
    )


def _load_fence(raw) -> list[str]:
    """A stored ``origin_fence`` (JSON list) → list; empty → ``[]`` (unfenced). A value
    that can't be read fails CLOSED — the nudge runs with no tools, never unfenced."""
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        value = None
    if not isinstance(value, list):
        log.warning("[background] unreadable origin_fence %r — the nudge runs with no tools", raw)
        return [_DENY_ALL]
    from graph.tool_renames import migrate_tool_names

    # A row written before ADR 0125 may fence on the removed memory tool names.
    return migrate_tool_names([str(t) for t in value], source="stored origin_fence")


# ``graph.middleware.subagent_fence.FENCE_DENY_ALL`` — spelled here so reading a row
# never imports the middleware stack.
_DENY_ALL = "<no tools>"


class BackgroundStore:
    def __init__(self, db_path: str) -> None:
        self.path = str(db_path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # The shared per-file write lock (#5122): a second connection waiting on a
        # write can lose SQLite's busy-handler poll to a holder that commits and
        # re-begins at once and raise "database is locked" after busy_timeout. A
        # blocking lock queues same-process writers instead; busy_timeout still
        # covers other processes. Keyed by the file, so two BackgroundStore objects
        # on one jobs.db serialize too.
        self._lock = file_lock(self.path)
        self._init_db()
        self.deferred_jobs: list[BackgroundJob] = []

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        # busy_timeout FIRST: the WAL pragma itself takes a lock, so setting the
        # timeout after it leaves an unguarded window that raises "database is
        # locked" under contention (#2428 — wide enough to flake on Windows).
        db.execute("PRAGMA busy_timeout=5000")  # wait (don't error) on lock contention
        db.execute("PRAGMA journal_mode=WAL")  # concurrent reads during writes
        db.row_factory = sqlite3.Row
        return db

    def _init_db(self) -> None:
        with self._lock:
            db = self._connect()
            try:
                db.execute(
                    """
                CREATE TABLE IF NOT EXISTS background_jobs (
                    id             TEXT PRIMARY KEY,
                    agent_name     TEXT NOT NULL,
                    origin_session TEXT NOT NULL,
                    subagent_type  TEXT NOT NULL,
                    description    TEXT NOT NULL,
                    prompt         TEXT NOT NULL,
                    status         TEXT NOT NULL,
                    result         TEXT,
                    notified       INTEGER NOT NULL DEFAULT 0,
                    created_at     TEXT NOT NULL,
                    completed_at   TEXT,
                    a2a_task_id    TEXT,
                    origin_incognito INTEGER NOT NULL DEFAULT 0,
                    batch_id       TEXT,
                    dismissed      INTEGER NOT NULL DEFAULT 0,
                    deterministic  INTEGER NOT NULL DEFAULT 0,
                    result_author  TEXT NOT NULL DEFAULT '',
                    origin_fence   TEXT NOT NULL DEFAULT '[]',
                    error          TEXT NOT NULL DEFAULT '',
                    peer_task_id   TEXT NOT NULL DEFAULT '',
                    peer_message_id TEXT NOT NULL DEFAULT '',
                    resume_attempted INTEGER NOT NULL DEFAULT 0,
                    amends         TEXT NOT NULL DEFAULT ''
                    )
                    """
                )
                # Migrate a pre-ADR-0051 DB: add the a2a_task_id column if it's missing.
                cols = {r[1] for r in db.execute("PRAGMA table_info(background_jobs)").fetchall()}
                if "a2a_task_id" not in cols:
                    db.execute("ALTER TABLE background_jobs ADD COLUMN a2a_task_id TEXT")
                # Migrate a pre-ADR-0070 DB: incognito propagation (existing rows default 0).
                if "origin_incognito" not in cols:
                    db.execute("ALTER TABLE background_jobs ADD COLUMN origin_incognito INTEGER NOT NULL DEFAULT 0")
                # Migrate a pre-#1766 DB: fan-out batch key (existing rows are unbatched → NULL).
                if "batch_id" not in cols:
                    db.execute("ALTER TABLE background_jobs ADD COLUMN batch_id TEXT")
                # Migrate a pre-#1808 DB: soft-dismiss flag (existing rows are undismissed → 0).
                if "dismissed" not in cols:
                    db.execute("ALTER TABLE background_jobs ADD COLUMN dismissed INTEGER NOT NULL DEFAULT 0")
                # Migrate a pre-#2363 DB: deterministic-work flag. Existing rows default 0 —
                # i.e. they keep the ADR 0070 report treatment, which is what they got when
                # they were written, so a drain of an old row can't change shape under us.
                if "deterministic" not in cols:
                    db.execute("ALTER TABLE background_jobs ADD COLUMN deterministic INTEGER NOT NULL DEFAULT 0")
                # Migrate a pre-#3051 DB: explicit authored-result identity. Existing jobs
                # stay ordinary task notifications; only newly spawned delegate work sets it.
                if "result_author" not in cols:
                    db.execute("ALTER TABLE background_jobs ADD COLUMN result_author TEXT NOT NULL DEFAULT ''")
                # Migrate a pre-origin-fence DB: existing rows were spawned unfenced-recorded → [].
                if "origin_fence" not in cols:
                    db.execute("ALTER TABLE background_jobs ADD COLUMN origin_fence TEXT NOT NULL DEFAULT '[]'")
                # Migrate a pre-#3945 DB: a failed job's terminal error (existing rows → '').
                if "error" not in cols:
                    db.execute("ALTER TABLE background_jobs ADD COLUMN error TEXT NOT NULL DEFAULT ''")
                # Migrate a pre-#5053 DB: peer identity + amendment link (existing rows → '').
                for col in ("peer_task_id", "peer_message_id", "amends"):
                    if col not in cols:
                        db.execute(f"ALTER TABLE background_jobs ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
                if "resume_attempted" not in cols:
                    db.execute("ALTER TABLE background_jobs ADD COLUMN resume_attempted INTEGER NOT NULL DEFAULT 0")
                db.execute(
                    "CREATE INDEX IF NOT EXISTS ix_bg_session_pending ON background_jobs(origin_session, status, notified)"
                )
                db.execute("CREATE INDEX IF NOT EXISTS ix_bg_status ON background_jobs(status)")
                db.execute("CREATE INDEX IF NOT EXISTS ix_bg_batch ON background_jobs(batch_id)")
                db.commit()
            finally:
                db.close()

    # ── lifecycle ───────────────────────────────────────────────────────────

    def create(
        self,
        *,
        agent_name: str,
        origin_session: str,
        subagent_type: str,
        description: str,
        prompt: str,
        origin_incognito: bool = False,
        batch_id: str | None = None,
        deterministic: bool = False,
        result_author: str = "",
        origin_fence: list[str] | None = None,
        amends: str = "",
        now: datetime | None = None,
    ) -> str:
        """Insert a ``running`` job and return its opaque id (``bg-<uuid12>``).

        ``batch_id`` (#1766) tags a job as a member of a fan-out spawned by one turn, so
        the completions coalesce into ONE push-resume; ``None`` (the default) is a
        singleton spawn. ``deterministic`` (#2363) marks a ``spawn_work`` job — its result
        is a deliverable, not a report, and the drain delivers it whole. ``result_author``
        stamps deliverables that are another room participant's own words (#3051).
        ``origin_fence`` is the spawning turn's tool fence (``[]`` = unfenced). ``amends``
        is the id of the earlier job this one amends (#5053)."""
        job_id = f"bg-{uuid.uuid4().hex[:12]}"
        created = (now or datetime.now(UTC)).isoformat()
        with self._lock:
            db = self._connect()
            try:
                db.execute(
                    "INSERT INTO background_jobs "
                    "(id, agent_name, origin_session, subagent_type, description, prompt, "
                    " status, result, notified, created_at, completed_at, a2a_task_id, origin_incognito, "
                    " batch_id, deterministic, result_author, origin_fence, amends) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'running', '', 0, ?, NULL, '', ?, ?, ?, ?, ?, ?)",
                    (
                        job_id,
                        agent_name,
                        origin_session,
                        subagent_type,
                        description,
                        prompt,
                        created,
                        1 if origin_incognito else 0,
                        batch_id or None,
                        1 if deterministic else 0,
                        result_author or "",
                        json.dumps([str(t) for t in (origin_fence or [])]),
                        amends or "",
                    ),
                )
                db.commit()
            finally:
                db.close()
        return job_id

    def set_a2a_task_id(self, job_id: str, a2a_task_id: str) -> None:
        """Record the detached turn's A2A task id (its stop/re-attach handle), set once
        when the background turn announces itself (ADR 0051). Only fills a blank slot so a
        late frame can't clobber it."""
        if not a2a_task_id:
            return
        with self._lock:
            db = self._connect()
            try:
                db.execute(
                    "UPDATE background_jobs SET a2a_task_id = ? WHERE id = ? AND (a2a_task_id IS NULL OR a2a_task_id = '')",
                    (a2a_task_id, job_id),
                )
                db.commit()
            finally:
                db.close()

    def set_peer_identity(self, job_id: str, peer_task_id: str, peer_message_id: str = "") -> None:
        """Record the peer's task id (and the messageId we sent) for a background
        delegation, once the peer has accepted the message (#5053). Fills blank slots only,
        so a later poll frame can't rewrite the identity of the request that was sent."""
        if not peer_task_id:
            return
        with self._lock:
            db = self._connect()
            try:
                db.execute(
                    "UPDATE background_jobs SET peer_task_id = ?, "
                    "peer_message_id = CASE WHEN peer_message_id = '' THEN ? ELSE peer_message_id END "
                    "WHERE id = ? AND peer_task_id = ''",
                    (peer_task_id, peer_message_id or "", job_id),
                )
                db.commit()
            finally:
                db.close()

    def mark_complete(
        self,
        job_id: str,
        status: str,
        result: str = "",
        *,
        now: datetime | None = None,
        cost_usd: float | None = None,
        error: str = "",
        record_duration: bool = True,
    ) -> bool:
        """Transition a job to a terminal state, idempotently.

        Returns ``True`` if this call performed the transition (the row was still
        ``running``), ``False`` if it was already terminal — so a redundant
        delivery-failure write can't clobber a real result.

        ``cost_usd`` is the job's model spend when the settling path knows it (the A2A
        terminal hook does — the background turn's own priced usage), carried onto the
        delegation ledger edge (#3565). None means unknown and leaves the column NULL.

        ``error`` is why a non-completed job ended (#3945) — stored beside ``result``, which
        stays the turn's own output. Ignored for a ``completed`` job.

        ``record_duration=False`` settles the ledger edge WITHOUT a duration — for a job
        whose end time isn't known (restart reconciliation: "now" minus "created" would
        record the server's downtime as the job's work time).
        """
        if status not in _TERMINAL:
            raise ValueError(f"mark_complete status must be terminal, got {status!r}")
        completed = (now or datetime.now(UTC)).isoformat()
        with self._lock:
            db = self._connect()
            try:
                cur = db.execute(
                    "UPDATE background_jobs SET status = ?, result = ?, error = ?, completed_at = ? "
                    "WHERE id = ? AND status = 'running'",
                    (status, result or "", "" if status == "completed" else (error or ""), completed, job_id),
                )
                db.commit()
                transitioned = cur.rowcount > 0
            finally:
                db.close()

        # Close out the delegation ledger edge this job opened at spawn. Hooked HERE, in
        # the store, because `mark_complete` is the one funnel every settle path goes
        # through — the manager's own completion and cancel paths AND the A2A terminal
        # hook in server/a2a.py all land on it. Hooking a caller instead would leave the
        # next settle path silently unsettled, the same way a dispatch surface that
        # bypasses graph/ledger never records an edge at all.
        #
        # Only on a real transition: `mark_complete` is idempotent, and a redundant call
        # must not restate an outcome that has already been recorded.
        if transitioned:
            try:
                from graph import ledger

                row = self.get(job_id)
                elapsed = None
                if record_duration and row is not None and getattr(row, "created_at", None):
                    try:
                        started = datetime.fromisoformat(row.created_at)
                        elapsed = max(0, int((datetime.fromisoformat(completed) - started).total_seconds() * 1000))
                    except ValueError:
                        elapsed = None
                ledger.settle_delegation(
                    job_id,
                    # `canceled` is not a failure: an operator stopping work says nothing
                    # about the delegate (the same rule the dispatch path follows).
                    outcome={"completed": "ok", "failed": "failed"}.get(status, "cancelled"),
                    duration_ms=elapsed,
                    error=(error or result) if status == "failed" else "",
                    cost_usd=cost_usd,
                )
            except Exception:  # noqa: BLE001 — the ledger must never break a completion
                log.exception("[background] ledger settle failed for %s", job_id)
        return transitioned

    def drain_pending(self, origin_session: str) -> list[BackgroundJob]:
        """Return completed/failed jobs for a session not yet announced, flipping
        ``notified`` in the same transaction so each is delivered exactly once.

        The read and the flip share one write transaction (``BEGIN IMMEDIATE``) and the flip
        names the rows read (#5053). Before, the SELECT ran outside any transaction and the
        UPDATE flipped every pending row of the session — so a job that settled between the
        two was marked delivered without ever being returned, and two concurrent drains
        could both return the same row."""
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                rows = db.execute(
                    "SELECT * FROM background_jobs "
                    "WHERE origin_session = ? AND status IN ('completed', 'failed', 'canceled') "
                    "AND notified = 0 ORDER BY completed_at ASC",
                    (origin_session,),
                ).fetchall()
                if rows:
                    ids = [r["id"] for r in rows]
                    marks = ", ".join("?" for _ in ids)
                    db.execute(f"UPDATE background_jobs SET notified = 1 WHERE id IN ({marks})", ids)
                db.commit()
                return [_row_to_job(r) for r in rows]
            finally:
                db.close()

    def pending_for_session(self, origin_session: str) -> list[BackgroundJob]:
        """Finished jobs of one session whose outcome has not drained yet, WITHOUT flipping
        ``notified`` (the drain stays the only hand-over). What a push-resume must deliver
        again when its nudge could not drain them: one held by an open form in that chat.
        Operator-canceled jobs are left out, as in :meth:`undelivered_terminal`."""
        db = self._connect()
        try:
            rows = db.execute(
                "SELECT * FROM background_jobs WHERE origin_session = ? AND status IN ('completed', 'failed') "
                "AND notified = 0 ORDER BY completed_at ASC",
                (origin_session,),
            ).fetchall()
            return [_row_to_job(r) for r in rows]
        finally:
            db.close()

    def undelivered_terminal(self, *, since: datetime) -> list[BackgroundJob]:
        """Finished jobs whose outcome never drained into their session, settled at or after
        ``since`` (#5053) — what a restart must push again: a job reconciled as interrupted
        at boot, or one that settled just before the process went down and took its
        push-resume with it. Operator-canceled jobs are left out (nothing to tell anyone)."""
        db = self._connect()
        try:
            rows = db.execute(
                "SELECT * FROM background_jobs WHERE status IN ('completed', 'failed') AND notified = 0 "
                "AND completed_at IS NOT NULL AND completed_at >= ? ORDER BY completed_at ASC",
                (since.isoformat(),),
            ).fetchall()
            return [_row_to_job(r) for r in rows]
        finally:
            db.close()

    # ── fan-out batches (#1766) ───────────────────────────────────────────────

    def batch_size(self, batch_id: str) -> int:
        """Count every job in a fan-out batch. ``0`` for a null/unknown batch — the
        caller then treats the job as a singleton (the unchanged single-job path)."""
        if not batch_id:
            return 0
        db = self._connect()
        try:
            row = db.execute("SELECT COUNT(*) AS n FROM background_jobs WHERE batch_id = ?", (batch_id,)).fetchone()
            return int(row["n"]) if row else 0
        finally:
            db.close()

    def batch_origin_fences(self, batch_id: str) -> list[list[str]]:
        """Every member's ``origin_fence`` in a fan-out batch (one spawning turn, so
        normally all equal) — the batch nudge runs under their intersection."""
        if not batch_id:
            return []
        db = self._connect()
        try:
            rows = db.execute("SELECT origin_fence FROM background_jobs WHERE batch_id = ?", (batch_id,)).fetchall()
            return [_load_fence(r["origin_fence"]) for r in rows]
        finally:
            db.close()

    def batch_outstanding(self, batch_id: str) -> int:
        """Count still-``running`` members of a batch — the "batch not yet fully settled"
        check. A queued-at-semaphore job still reads ``running`` (it IS accepted), so this
        stays >0 until every member reaches a terminal state."""
        if not batch_id:
            return 0
        db = self._connect()
        try:
            row = db.execute(
                "SELECT COUNT(*) AS n FROM background_jobs WHERE batch_id = ? AND status = 'running'",
                (batch_id,),
            ).fetchone()
            return int(row["n"]) if row else 0
        finally:
            db.close()

    def batch_status_counts(self, batch_id: str) -> dict[str, int]:
        """Per-status tallies for a batch, e.g. ``{'completed': 6, 'failed': 1}`` — the
        summary the join nudge quotes (a still-open batch also carries ``'running'``).
        Empty for a null/unknown batch."""
        if not batch_id:
            return {}
        db = self._connect()
        try:
            rows = db.execute(
                "SELECT status, COUNT(*) AS n FROM background_jobs WHERE batch_id = ? GROUP BY status",
                (batch_id,),
            ).fetchall()
            return {r["status"]: int(r["n"]) for r in rows}
        finally:
            db.close()

    def claim_resume(self, job_id: str) -> bool:
        """Commit the one lifetime attempt before driving a local checkpoint."""
        with self._lock, closing(self._connect()) as db, db:
            return db.execute(
                "UPDATE background_jobs SET resume_attempted = 1 "
                "WHERE id = ? AND status = 'running' AND peer_task_id = '' AND resume_attempted = 0",
                (job_id,),
            ).rowcount == 1

    def fail_interrupted(self, job_id: str) -> bool:
        # The ledger must not count server downtime as time spent doing the work.
        return self.mark_complete(
            job_id, "failed", INTERRUPTED_RESULT, error=INTERRUPTED_ERROR, record_duration=False
        )

    def reconcile_interrupted(self, *, defer_recovery: bool = False) -> int:
        """Snapshot prior-process jobs before new spawns can arrive. Defer candidates
        until the graph and peer roster are ready. Without a recovery runner, keep
        the original fail-on-boot behavior. Return the number settled here."""
        with self._lock, closing(self._connect()) as db, db:
            # The operator already stopped these. Retire their pending notifications
            # so a sibling's restart nudge cannot drain them into the same chat.
            db.execute("UPDATE background_jobs SET notified = 1 WHERE status = 'canceled' AND notified = 0")
            rows = db.execute("SELECT * FROM background_jobs WHERE status = 'running'").fetchall()
        self.deferred_jobs.clear()
        reconciled = 0
        for row in rows:
            job = _row_to_job(row)
            local = not job.deterministic and bool(job.a2a_task_id or job.prompt)
            # A read-only GetTask is safe even for a peer row marked by an older boot.
            if defer_recovery and (job.peer_task_id or (local and not job.resume_attempted)):
                self.deferred_jobs.append(job)
            elif self.fail_interrupted(job.id):
                reconciled += 1
        return reconciled

    def prune(self, older_than_days: int, *, now: datetime | None = None) -> int:
        """Delete finished jobs whose result was already delivered, once they are older
        than ``older_than_days`` (#4726). Returns rows removed. ``0`` keeps everything.

        Only a terminal job with ``notified = 1`` and a ``completed_at`` before the cutoff
        goes. A running job, or a finished one whose result hasn't drained into its
        session yet, is never touched. Dismissed or not doesn't matter: dismissing only
        hides a job from the panel."""
        if older_than_days <= 0:
            return 0
        cutoff = ((now or datetime.now(UTC)) - timedelta(days=older_than_days)).isoformat()
        marks = ", ".join("?" for _ in _TERMINAL)
        with self._lock:
            db = self._connect()
            try:
                cur = db.execute(
                    f"DELETE FROM background_jobs WHERE status IN ({marks}) AND notified = 1 "
                    "AND completed_at IS NOT NULL AND completed_at < ?",
                    (*_TERMINAL, cutoff),
                )
                db.commit()
                return cur.rowcount
            finally:
                db.close()

    # ── reads ───────────────────────────────────────────────────────────────

    def get(self, job_id: str) -> BackgroundJob | None:
        db = self._connect()
        try:
            row = db.execute("SELECT * FROM background_jobs WHERE id = ?", (job_id,)).fetchone()
            return _row_to_job(row) if row else None
        finally:
            db.close()

    def list(
        self,
        *,
        origin_session: str | None = None,
        status: str | None = None,
        limit: int = 100,
        include_dismissed: bool = False,
    ) -> list[BackgroundJob]:
        clauses, params = [], []
        if origin_session is not None:
            clauses.append("origin_session = ?")
            params.append(origin_session)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        # Dismissed jobs (#1808) drop out of the panel listing but stay in the DB — their
        # report is still openable by id. Pass include_dismissed to see them anyway.
        if not include_dismissed:
            clauses.append("dismissed = 0")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(int(limit))
        db = self._connect()
        try:
            rows = db.execute(
                f"SELECT * FROM background_jobs{where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [_row_to_job(r) for r in rows]
        finally:
            db.close()

    def dismiss(self, job_id: str) -> bool:
        """Dismiss a finished job from the panel (#1808) — a SOFT flag, not a delete. The row
        and its ``result`` are retained so the chat report card can still open the full report
        by id after the worker is gone (ADR 0070: the report outlives the disposable worker).
        A running job is left alone — cancel it first. Returns ``True`` if a row was dismissed
        (already-dismissed rows don't count, so a double-dismiss reports ``False``)."""
        with self._lock:
            db = self._connect()
            try:
                cur = db.execute(
                    "UPDATE background_jobs SET dismissed = 1 WHERE id = ? AND status != 'running' AND dismissed = 0",
                    (job_id,),
                )
                db.commit()
                return cur.rowcount > 0
            finally:
                db.close()

    def dismiss_finished(self, origin_session: str | None = None) -> int:
        """Dismiss all finished (non-running) jobs from the panel (#1808), optionally scoped to
        one originating session. Soft, like ``dismiss`` — rows are retained so their reports stay
        openable by id. Running jobs are kept. Returns the number newly dismissed."""
        clauses, params = ["status != 'running'", "dismissed = 0"], []
        if origin_session is not None:
            clauses.append("origin_session = ?")
            params.append(origin_session)
        with self._lock:
            db = self._connect()
            try:
                cur = db.execute(f"UPDATE background_jobs SET dismissed = 1 WHERE {' AND '.join(clauses)}", params)
                db.commit()
                return cur.rowcount
            finally:
                db.close()
