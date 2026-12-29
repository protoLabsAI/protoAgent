"""BackgroundManager — spawns background subagent jobs as detached A2A turns (ADR 0050).

A background job runs as a **self-POSTed A2A turn**: the manager POSTs a ``SendMessage``
to the agent's own ``/a2a`` endpoint in a dedicated ``background:<job_id>`` context,
detached from the foreground turn that requested it. This reuses the scheduler's proven
self-invoke pattern (``scheduler/local.py``), so a background job inherits the durable A2A
task store, lifecycle states, telemetry, and audit for free — and the terminal hook
(``server/a2a.py``) marks the job complete + drains the result back to its originating
chat session.

The fire is awaited inside an ``asyncio.create_task`` so the requesting tool returns
immediately; the connection is held open for the whole turn (the A2A handler runs the turn
synchronously), then the row is already terminal via the terminal hook. A delivery failure
(the turn was never handed over: connect refused, a non-2xx answer) marks the row
``failed`` so it can never stick on ``running``. A send error AFTER the request was handed
over (the client's read timed out or the connection dropped on a long turn) does not: the
turn is still running or already done server-side, and its own terminal hook settles the
row with its real result (#5797). A turn the server never finishes is still settled: a
wedged turn fails as stalled, and a crash is reconciled at the next boot.
"""

from __future__ import annotations

import asyncio
import contextvars
from contextlib import asynccontextmanager, nullcontext
import logging
import os
import uuid

from background.store import INTERRUPTED_RESULT, BackgroundJob, BackgroundStore

log = logging.getLogger(__name__)

_DEFAULT_FIRE_TIMEOUT_S = 1800.0  # background turns can run long (research + tools); generous
_DEFAULT_MAX_CONCURRENCY = 3  # cap on concurrent background turns so a fan-out can't swamp the gateway
# Straggler safety valve (#1766): if a fan-out batch hasn't fully settled within this many
# seconds (a member hung), force a PARTIAL push-resume so the finished reports still land.
_DEFAULT_BATCH_JOIN_TIMEOUT_S = 900.0
_RESUME_CONNECT_DELAYS_S = (0.1, 0.2, 0.4, 0.8, 1.6, 2.0, 2.0, 2.0)
_TERMINAL_STATUSES = ("completed", "failed", "canceled")

_SLOT = contextvars.ContextVar("background_slot", default=None)

# The ``spawn_work`` job whose coroutine is running in this context, as ``(store, job_id)``
# — set by ``_run_work`` so code deep inside the work (an A2A delegate adapter) can record
# what the peer called the request without the job id being threaded through it (#5053).
_CURRENT_WORK_JOB: contextvars.ContextVar[tuple | None] = contextvars.ContextVar(
    "protoagent_background_work_job", default=None
)


def note_peer_dispatch(peer_task_id: str, peer_message_id: str = "") -> None:
    """Record, on the running background job, the task id a peer gave the message this
    job sent it, and that message's id (#5053). A no-op outside a ``spawn_work`` job, so
    foreground callers can call it unconditionally. Never raises."""
    current = _CURRENT_WORK_JOB.get()
    if current is None or not peer_task_id:
        return
    store, job_id = current
    try:
        store.set_peer_identity(job_id, str(peer_task_id), str(peer_message_id or ""))
    except Exception:  # noqa: BLE001 — bookkeeping must never fail a delegation
        log.exception("[background] could not record peer identity for %s", job_id)


def _accepted_send_error(exc: BaseException) -> bool:
    """Did this send error happen AFTER our own ``/a2a`` had the whole request (#5797)?

    The fire holds the connection open for the turn, so a read that times out or a
    connection that drops mid-wait means only that the CLIENT stopped listening: the turn
    keeps running (or has already finished) and its terminal hook will settle the job.
    Anything else (connect refused or timed out, the request never fully written, a
    non-2xx answer) is a real delivery failure."""
    import httpx

    return isinstance(exc, (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError))


def _exc_text(exc: BaseException) -> str:
    """An exception's message, or its repr when the message is empty (a bare
    ``httpx.ReadTimeout``), so a stored cause is never blank (#5797)."""
    return str(exc).strip() or repr(exc)


class BackgroundManager:
    """Fires background subagent jobs and tracks them in a durable store."""

    def __init__(
        self,
        *,
        agent_name: str,
        invoke_url: str,
        store: BackgroundStore,
        api_key: str | None = None,
        bearer_token: str | None = None,
        fire_timeout_s: float | None = None,
        max_concurrency: int | None = None,
        batch_join_timeout_s: float | None = None,
        event_publish=None,
        on_terminal=None,
        attended_check=None,
    ) -> None:
        self.agent_name = agent_name
        self._invoke_url = invoke_url.rstrip("/")
        self.store = store
        self._api_key = api_key or ""
        self._bearer = bearer_token or ""
        # attended_check(session_id) -> bool — the live SSE-boundary presence probe (#3110):
        # whether an operator is connected to the origin session RIGHT NOW. Injected so this
        # package need not import ``server`` (mirrors ``event_publish`` / ``on_terminal``);
        # when absent, ``_session_attended`` falls back to the server registry lazily and, on
        # any failure, fails CLOSED to unattended. Read once per push-resume to decide whether
        # the report-delivery turn may park for HITL or must keep the autonomous auto-answer.
        self._attended_check = attended_check
        # (topic, data) -> None — the server's event bus, so a live console gets a
        # ``background.started`` push the moment a job is spawned (ADR 0050). Optional;
        # a subagent-turn job's completion is published by the A2A terminal hook (which
        # already holds the bus); a deterministic ``spawn_work`` job publishes its OWN
        # completion here (no A2A turn fires, so the terminal hook never runs for it).
        self._publish = event_publish
        # on_terminal(job) -> None — invoked when a ``spawn_work`` job settles, so the
        # server can run the same idle-wake the A2A terminal hook does (ADR 0050 Phase 2)
        # without this package importing ``server`` (injected to respect the layering).
        self._on_terminal = on_terminal
        if fire_timeout_s is not None:
            self._fire_timeout_s = fire_timeout_s
        else:
            try:
                self._fire_timeout_s = float(os.environ.get("BACKGROUND_FIRE_TIMEOUT_S", _DEFAULT_FIRE_TIMEOUT_S))
            except ValueError:
                self._fire_timeout_s = _DEFAULT_FIRE_TIMEOUT_S
        # Bound how many background turns run at once. A wide fan-out — ``task_batch`` with
        # run_in_background, or several ``task(run_in_background=True)`` calls — would
        # otherwise open one full lead-graph turn per job against the gateway at the same
        # time. The cap gates the actual self-POST in ``_fire`` (which holds its slot for the
        # whole turn); jobs past the cap queue at the semaphore. A queued job's store row
        # still reads ``running`` (it IS accepted) — cancel/reconcile both handle a row whose
        # turn hasn't fired yet. Override with ``BACKGROUND_MAX_CONCURRENCY``.
        if max_concurrency is not None:
            self._max_concurrency = max(1, int(max_concurrency))
        else:
            try:
                self._max_concurrency = max(
                    1, int(os.environ.get("BACKGROUND_MAX_CONCURRENCY", _DEFAULT_MAX_CONCURRENCY))
                )
            except ValueError:
                self._max_concurrency = _DEFAULT_MAX_CONCURRENCY
        # Contexts of the turns now holding a slot across the self-A2A hop (see holds_slot).
        self._firing: set[str] = set()
        self._sem = asyncio.Semaphore(self._max_concurrency)
        # Straggler-join timeout (#1766). Env ``BACKGROUND_BATCH_JOIN_TIMEOUT_S``.
        if batch_join_timeout_s is not None:
            self._batch_join_timeout_s = batch_join_timeout_s
        else:
            try:
                self._batch_join_timeout_s = float(
                    os.environ.get("BACKGROUND_BATCH_JOIN_TIMEOUT_S", _DEFAULT_BATCH_JOIN_TIMEOUT_S)
                )
            except ValueError:
                self._batch_join_timeout_s = _DEFAULT_BATCH_JOIN_TIMEOUT_S
        # Hold the detached fire tasks so they aren't GC'd mid-flight (the cause of
        # "Task was destroyed but it is pending"); discard on completion.
        self._fire_tasks: set[asyncio.Task] = set()
        # Work jobs and restart recovery run in-process. Cancel their coroutine directly.
        self._work_tasks: dict[str, asyncio.Task] = {}
        self._recovery = None
        self._adopted_jobs: set[str] = set()
        # Fan-out batch-join (#1766). A batch (all jobs sharing a spawning turn id)
        # push-resumes ONCE, when its last member settles. ``_joined_batches`` is the
        # single-fire guard — a SYNCHRONOUS check-and-set (``_claim_batch``) so two
        # concurrent settles, or a settle racing the straggler timeout, can't both fire.
        # ``_batch_timeouts`` holds the per-batch straggler-timeout task (a hung member
        # can't strand the finished reports forever); also kept in ``_fire_tasks`` so it
        # isn't GC'd mid-sleep.
        self._joined_batches: set[str] = set()
        self._batch_timeouts: dict[str, asyncio.Task] = {}

    async def spawn(
        self,
        *,
        origin_session: str,
        subagent_type: str,
        description: str,
        prompt: str,
        origin_incognito: bool = False,
        batch_id: str | None = None,
        origin_fence: list[str] | None = None,
        turn_model: str = "",
    ) -> str:
        """Register a job and fire it detached. Returns the opaque job id immediately.

        ``origin_incognito`` records that the spawning thread was incognito (ADR 0069
        D3b → ADR 0070): the completion then skips the push-resume nudge and the
        knowledge-store indexing — no memory trail — while the report still lives in
        the jobs DB and drains into the origin session normally. The detached turn
        also inherits this flag so its memory tools refuse writes.

        ``batch_id`` (#1766) tags the job as a member of a fan-out spawned by one turn
        (task_batch's specs, or several ``task(run_in_background=True)`` in a turn — all
        stamp the emitting turn's id), so the completions coalesce into ONE push-resume
        when the last member settles. ``None`` for a lone spawn (a singleton).

        ``origin_fence`` is the spawning turn's tool fence; ``None`` reads it from the
        calling tool's scope (``graph.fence_scope``) — the push-resume nudge runs under it.

        ``turn_model`` is the spawning turn's model override. The job's model follows the
        one subagent precedence (#3944, ``graph/subagent_model.py``): the subagent's own
        pinned model > ``turn_model``; with neither, the fire carries no model and the
        detached turn runs on the configured default, as before.

        Raises ``BackgroundSpawnRefused`` before anything is recorded when the subagent
        declares tools and none of them is bound on this agent (#4472)."""
        try:
            refusal = _declared_tool_refusal(subagent_type)
        except Exception:  # noqa: BLE001 — a check that can't run never blocks a spawn
            log.exception("[background] declared-tool check failed for %s", subagent_type)
            refusal = None
        if refusal:
            from graph.subagents.config import BackgroundSpawnRefused

            log.warning("[background] refused %s spawn: %s", subagent_type, refusal)
            raise BackgroundSpawnRefused(refusal)
        spawning_fence = _origin_fence(origin_fence)
        job_id = self.store.create(
            agent_name=self.agent_name,
            origin_session=origin_session or "",
            subagent_type=subagent_type,
            description=description,
            prompt=prompt,
            origin_incognito=origin_incognito,
            batch_id=batch_id,
            origin_fence=spawning_fence,
        )
        fired_prompt = _build_fired_prompt(subagent_type, description, prompt)
        # The job runs under its subagent's allowlist AND the spawning turn's fence
        # (narrowest wins): a fenced turn can't reach a wider toolset by delegating.
        from graph.middleware.subagent_fence import intersect_fences

        fence = intersect_fences(_subagent_fence(subagent_type), spawning_fence)
        from graph.subagent_model import resolve_subagent_model

        model = resolve_subagent_model(None, subagent_type, turn_model, include_default=False)
        t = asyncio.create_task(
            self._fire(job_id, fired_prompt, fence, model=model, incognito=origin_incognito),
            name=f"background.fire.{job_id}",
        )
        self._fire_tasks.add(t)
        t.add_done_callback(self._fire_tasks.discard)
        log.info("[background] spawned %s (%s): %s", job_id, subagent_type, description)
        # Record the edge HERE, not in `_run_subagent`. A background subagent job does NOT
        # pass through that funnel: `_fire` sends it as a self-directed A2A turn, so a
        # ledger bolted onto the in-process path alone would miss every backgrounded
        # delegation — the same shape of blind spot that made CLI coding-agent runs
        # invisible to turn telemetry for months (#3015).
        #
        # Recorded at SPAWN with outcome "ok" meaning "dispatched", not "succeeded": the
        # job is detached and settles later in its own store. Waiting for the outcome
        # would mean no edge at all for a job still running, and "what is this fleet doing
        # right now" is exactly the question a spawn-time row can answer.
        try:
            from graph import ledger

            # In flight until the store settles it (`settle_delegation` closes it by job id).
            # Opened FIRST so the durable row carries the live edge's id, parent and run
            # (#4726): the job's own turn finds this edge by job id and nests under it.
            edge_id = ledger.open_edge(
                to_kind="subagent",
                to_name=subagent_type,
                what=description,
                session_id=origin_session or "",
                parent_task_id=batch_id or "",
                task_id=job_id,
                origin="background",
            )
            link = ledger.edge_link(edge_id)
            ledger.record_delegation(
                to_kind="subagent",
                to_name=subagent_type,
                what=description,
                session_id=link.get("session_id") or origin_session or "",
                parent_task_id=batch_id or "",
                task_id=job_id,
                origin="background",
                edge_uuid=link.get("edge_uuid", ""),
                parent_uuid=link.get("parent_uuid", ""),
                run_id=link.get("run_id", ""),
            )
        except Exception:  # noqa: BLE001 — the record must never break the spawn
            log.exception("[background] ledger record failed for %s", job_id)
        # Live push so a still-open spawning chat shows the job starting (ADR 0050).
        self._publish_started(job_id, subagent_type, description, origin_session or "")
        return job_id

    # ── deterministic work jobs (ADR 0050 — non-subagent background) ──────────

    @asynccontextmanager
    async def _slot(self):
        async with self._sem:
            token = _SLOT.set(self)
            try:
                yield
            finally:
                _SLOT.reset(token)

    def holds_slot(self) -> bool:
        """Whether this caller runs inside work that already occupies a slot.

        In-process work carries the marker in its context. A fired turn crosses an HTTP
        hop into a fresh context, so recognize it by the session the server scoped it to.
        """
        from graph import ledger

        return _SLOT.get() is self or ledger.turn_session_id() in self._firing

    async def run_step(self, work, *, timeout: float | None = None):
        """Await a child of a managed run under the shared background limit.

        The caller owns the checkpoint and the only delivery. Never start a
        second chat turn for an intermediate result. Cancellation propagates
        while queued and while executing.
        """
        if self.holds_slot():
            raise RuntimeError("Cannot await another step inside a background slot")
        async with self._slot(), asyncio.timeout(timeout):
            return await work()

    async def spawn_work(
        self,
        *,
        origin_session: str,
        kind: str,
        description: str,
        work,
        detail: str = "",
        origin_incognito: bool = False,
        batch_id: str | None = None,
        result_author: str = "",
        origin_fence: list[str] | None = None,
        amends: str = "",
        before=None,
    ) -> str:
        """Register and run a deterministic background job — a plain coroutine, NOT an
        LLM subagent turn — through the same durable store + concurrency cap + event
        stream + drain-on-next-turn notification as ``spawn`` (ADR 0050).

        ``work`` is a zero-arg async callable that does the work and returns the result
        text to deliver back to the originating session. ``kind`` is a short label
        (stored as ``subagent_type``, e.g. ``"ingest"``); ``detail`` is recorded as the
        job's ``prompt`` (e.g. the source). Returns the opaque job id immediately. Use
        this for long deterministic operations (media transcription/ingest) that must
        not block the foreground turn. ``result_author`` identifies the result as a room
        participant's own reply; background delegates set it, other work leaves it blank.

        The row is stamped ``deterministic`` (#2363): what comes back is the DELIVERABLE
        the caller dispatched and is waiting on, not a report an autonomous worker wrote,
        so the drain hands it to the origin turn whole instead of applying ADR 0070 D2's
        excerpt-plus-pointer treatment.

        ``amends`` is the id of an earlier job this one amends, recorded on the row (#5053).

        ``before`` is an optional zero-arg async callable awaited BEFORE the job takes a slot
        under the concurrency cap: a job that must wait for something (an amendment waiting
        for the coder job it amends) waits there without holding a slot other jobs need. A
        failure in it is logged and the work runs anyway; a cancel cancels the job."""
        job_id = self.store.create(
            agent_name=self.agent_name,
            origin_session=origin_session or "",
            subagent_type=kind,
            description=description,
            prompt=detail,
            origin_incognito=origin_incognito,
            batch_id=batch_id,
            deterministic=True,
            result_author=result_author,
            # The spawning turn's fence (from the calling tool's scope unless given): the
            # push-resume nudge that delivers the result runs under it — see ``spawn``.
            origin_fence=_origin_fence(origin_fence),
            amends=amends,
        )
        t = asyncio.create_task(
            self._run_work(job_id, kind, description, origin_session or "", work, before=before),
            name=f"background.work.{job_id}",
        )
        self._track_work(job_id, t)
        log.info("[background] spawned work %s (%s): %s", job_id, kind, description)
        self._publish_started(job_id, kind, description, origin_session or "")
        return job_id

    def _track_work(self, job_id: str, t: asyncio.Task) -> None:
        self._work_tasks[job_id] = t
        self._fire_tasks.add(t)
        t.add_done_callback(self._fire_tasks.discard)
        t.add_done_callback(lambda _t, jid=job_id: self._work_tasks.pop(jid, None))
        t.add_done_callback(lambda _t, jid=job_id: self._adopted_jobs.discard(jid))

    def interrupted_task_handles(self) -> set[str]:
        """Spare only local handles from A2A restart failure and the TTL sweep."""
        return {j.a2a_task_id for j in self.store.deferred_jobs if j.a2a_task_id and not j.peer_task_id}

    def start_recovery(self, recovery, delegates) -> None:
        """Run the boot snapshot under the normal concurrency and cancellation controls."""
        if not self.store.deferred_jobs:
            return
        self._recovery = recovery
        jobs, self.store.deferred_jobs = self.store.deferred_jobs, []
        for job in jobs:
            task = asyncio.create_task(
                self._recover(job, delegates), name=f"background.recover.{job.id}"
            )
            self._track_work(job.id, task)

    async def _recover(self, job: BackgroundJob, delegates) -> None:
        async with self._slot():
            if job.peer_task_id:
                # GetTask spends no local resume attempt. Still check for a stop
                # or settlement while this collector waited for a slot.
                current = self.store.get(job.id)
                if current is None or current.status != "running" or current.peer_task_id != job.peer_task_id:
                    return
            elif not self.store.claim_resume(job.id):
                return
            try:
                if job.peer_task_id:
                    # A peer handle ALWAYS takes precedence, even if the roster changed.
                    collect = getattr(delegates, "collect_background_task", None)
                    if collect is None:
                        ok, text = False, "The peer task cannot be collected because the delegate is unavailable."
                    else:
                        ok, text = await collect(job.result_author, job.peer_task_id)
                    status = "completed" if ok else "failed"
                    if self.store.mark_complete(job.id, status, text, record_duration=False):
                        self._notify_work_terminal(
                            job.id, status, job.subagent_type, job.description, job.origin_session, text
                        )
                    return
                if await self._recovery.resume_background(job):
                    return  # the local A2A terminal hook delivered the result
            except Exception:  # noqa: BLE001 — a broken checkpoint must not strand the job
                log.exception("[background] recovery failed for %s", job.id)
            if self.store.fail_interrupted(job.id):
                self._notify_work_terminal(
                    job.id, "failed", job.subagent_type, job.description, job.origin_session, INTERRUPTED_RESULT
                )

    async def adopt_work(self, *, task: asyncio.Task, result_text=str, **kwargs) -> str:
        """Track already-running work; ownership transfers only on success."""
        async def collect():
            return result_text(await task)

        job_id = await self.spawn_work(work=collect, **kwargs)
        self._adopted_jobs.add(job_id)
        self._work_tasks[job_id].add_done_callback(lambda _: task.cancel() if not task.done() else None)
        return job_id

    async def wait_work(self, job_id: str, timeout: float) -> bool:
        """Wait without canceling work; return False if no live collector exists."""
        task = self._work_tasks.get(job_id)
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise  # the collector itself was canceled
                # The work was canceled; the caller can read its terminal store row.
            return True
        return False

    async def _run_work(
        self, job_id: str, kind: str, description: str, origin_session: str, work, *, before=None
    ) -> None:
        """Run a ``spawn_work`` coroutine under the shared concurrency cap, settle the
        store row, publish ``background.completed``, and fire the optional terminal hook
        (idle-wake). Mirrors what the A2A terminal hook does for subagent-turn jobs."""
        from graph.delegate_progress import progress_sink

        # This task's own context (a copy made by create_task), so the binding never leaks.
        _CURRENT_WORK_JOB.set((self.store, job_id))
        adopted = job_id in self._adopted_jobs
        self._adopted_jobs.discard(job_id)
        if before is not None and not adopted:
            # Outside the cap on purpose: waiting must not hold a slot (see spawn_work).
            try:
                await before()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — the wait is advisory; the work still runs
                log.exception("[background] pre-start wait failed for %s — running it now", job_id)
        async with (nullcontext() if adopted else self._slot()):  # adopted work already started
            try:
                # A coding delegate this job dispatches reports its live progress onto the
                # job's own `background.progress` lane (#3979) — never into the card of the
                # foreground turn that spawned it, whose context this task copied.
                with progress_sink(self._progress_sink(job_id, origin_session)):
                    result = await work()
                status, text = "completed", (str(result) if result is not None else "")
            except asyncio.CancelledError:
                # cancel() already settled the row + published; just unwind.
                raise
            except Exception as exc:  # noqa: BLE001 — any failure settles the row, never hangs on running
                log.exception("[background] work job %s failed", job_id)
                status, text = "failed", (str(exc) or "Background work failed.")
        if not self.store.mark_complete(job_id, status, text):
            return  # already terminal (e.g. canceled mid-flight) — don't double-announce
        self._notify_work_terminal(job_id, status, kind, description, origin_session, text)

    def _notify_work_terminal(
        self, job_id: str, status: str, kind: str, description: str, origin_session: str, text: str
    ) -> None:
        self._publish_completed(job_id, status, kind, description, origin_session, text)
        if self._on_terminal is not None:
            try:
                job = self.store.get(job_id)
                if job is not None:
                    self._on_terminal(job)
            except Exception:  # noqa: BLE001 — the wake is best-effort
                log.exception("[background] on_terminal hook failed for %s", job_id)

    # ── event-bus helpers (shared by spawn + spawn_work) ──────────────────────

    def _progress_sink(self, job_id: str, origin_session: str):
        """A ``graph.delegate_progress`` sink publishing a job's coding-delegate snapshots
        as ``background.progress`` (phase ``delegate_progress``) — the lane the console's
        background views already follow. None without a bus."""
        if self._publish is None:
            return None

        from graph.delegate_progress import take_timeline

        async def _sink(snapshot: dict) -> None:
            data = {
                "job_id": job_id,
                "origin_session": origin_session,
                "phase": "delegate_progress",
                # The reply timeline is for a reply bubble, not this live lane — drop it.
                "progress": take_timeline(snapshot)[0],
            }
            try:
                try:
                    # Live-only, like every other background.progress frame (#2692): a long
                    # coder run must not evict background.completed from the replay ring.
                    self._publish("background.progress", data, retain=False)
                except TypeError:  # an injected publisher without the bus's retain kwarg
                    self._publish("background.progress", data)
            except Exception:  # noqa: BLE001 — the event is best-effort
                log.exception("[background] progress publish failed for %s", job_id)

        return _sink

    def _publish_started(self, job_id: str, kind: str, description: str, origin_session: str) -> None:
        if self._publish is None:
            return
        try:
            self._publish(
                "background.started",
                {
                    "job_id": job_id,
                    "status": "running",
                    "subagent_type": kind,
                    "description": description,
                    "origin_session": origin_session,
                },
            )
        except Exception:  # noqa: BLE001 — the event is best-effort
            log.exception("[background] started-event publish failed for %s", job_id)

    def _publish_turn(
        self,
        topic: str,
        *,
        session_id: str,
        origin: str,
        trigger: str,
        ok: bool | None = None,
        task_id: str = "",
    ) -> None:
        """Emit a turn-lifecycle event (#1767) around a server-initiated self-POST so an
        open console can render its typing indicator during an otherwise-invisible turn
        (the push-resume nudge holds the connection open for the WHOLE origin-session
        turn). Best-effort — a publish failure never disturbs the fire.

        ``task_id`` (on ``turn.finished``, once the self-POST has answered) says WHICH
        turn ended. Two nudges can be in flight on one session — the A2A server
        serializes them, but the second's control frame reaches the console while the
        first is still running — and an un-addressed finish made the console drop the
        live turn's control, taking a queued interjection with it."""
        if self._publish is None:
            return
        data = {"session_id": session_id, "origin": origin, "trigger": trigger}
        if ok is not None:
            data["ok"] = ok
        if task_id:
            data["task_id"] = task_id
        try:
            self._publish(topic, data)
        except Exception:  # noqa: BLE001 — the event is best-effort
            log.exception("[background] %s publish failed for %s", topic, trigger)

    def _publish_completed(
        self, job_id: str, status: str, kind: str, description: str, origin_session: str, text: str
    ) -> None:
        """Match the A2A terminal hook's ``background.completed`` payload (server/a2a.py)
        so the console renders a work job's card identically to a subagent's."""
        if self._publish is None:
            return
        preview = text if len(text) <= 2000 else text[:2000] + "\n\n…_[truncated]_"
        try:
            self._publish(
                "background.completed",
                {
                    "job_id": job_id,
                    "status": status,
                    "subagent_type": kind,
                    "description": description,
                    "origin_session": origin_session,
                    "result": preview,
                },
            )
        except Exception:  # noqa: BLE001 — the event is best-effort
            log.exception("[background] completed-event publish failed for %s", job_id)

    async def cancel(self, job_id: str) -> dict:
        """Stop a running background job by cancelling its detached A2A turn (ADR 0051).

        Sends a real ``CancelTask`` for the job's recorded A2A task id — the SDK cancels
        the producer coroutine, which fires the executor's cancel telemetry and settles the
        row. Returns ``{ok, status, detail}``. Idempotent: a no-op on an already-terminal
        job."""
        job = self.store.get(job_id)
        if job is None:
            return {"ok": False, "status": "unknown", "detail": f"No background job {job_id}."}
        if job.status != "running":
            return {"ok": False, "status": job.status, "detail": f"Job {job_id} already {job.status}."}
        # A deterministic ``spawn_work`` job runs as a local coroutine, not an A2A turn —
        # cancel the task and settle the row directly (no CancelTask round-trip).
        work_task = self._work_tasks.get(job_id)
        if work_task is not None:
            work_task.cancel()
            self.store.mark_complete(job_id, "canceled", "Canceled.")
            # A queued recovery has not entered the driver's finally block yet.
            # Release its spared handle so it cannot remain working indefinitely.
            if job.a2a_task_id and not job.peer_task_id and not job.resume_attempted and self._recovery:
                await self._recovery.fail_task(job.a2a_task_id, reason="Canceled before restart recovery.")
            self._publish_completed(
                job_id, "canceled", job.subagent_type, job.description, job.origin_session, "Canceled."
            )
            return {"ok": True, "status": "canceled", "detail": f"Canceled {job_id}."}
        task_id = job.a2a_task_id
        if not task_id:
            # The turn hasn't announced its task id yet — settle the row so it can't hang;
            # the turn may still finish server-side (mark_complete is then a no-op).
            self.store.mark_complete(job_id, "canceled", "Canceled before the turn registered a task id.")
            return {"ok": True, "status": "canceled", "detail": "Canceled (no task handle yet)."}

        import httpx

        headers = self._a2a_headers()
        body = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "CancelTask",
            "params": {"id": task_id},
        }
        ok = True
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                r = await client.post(f"{self._invoke_url}/a2a", headers=headers, json=body)
            if r.status_code >= 400:
                log.warning("[background] CancelTask HTTP %d for %s", r.status_code, job_id)
                ok = False
        except Exception:  # noqa: BLE001
            log.exception("[background] CancelTask failed for %s", job_id)
            ok = False
        # The executor's cancel telemetry usually settles the row first (with partial
        # text); ensure it's settled regardless. mark_complete is idempotent.
        self.store.mark_complete(
            job_id,
            "canceled",
            (self.store.get(job_id) or job).result or "Canceled.",
        )
        return {"ok": ok, "status": "canceled", "detail": f"Canceled {job_id}."}

    # ── session attendance (#3110) ────────────────────────────────────────────

    def _session_attended(self, origin_session: str) -> bool:
        """Whether a live operator is attending ``origin_session`` right now — the SSE-
        boundary presence snapshot taken at push-resume time (#3110). An attended origin
        makes the report-delivery nudge eligible to PARK for ``ask_human`` /
        ``request_user_input`` (a human can answer); an unattended one keeps the existing
        autonomous auto-answer (no deadlock). Both the singleton and the coalesced-batch
        resume stamp this ONE decision into their metadata via this helper, so they agree.

        Uses the injected ``attended_check`` when present; otherwise resolves the server-side
        registry lazily (kept out of module import so this package doesn't depend on
        ``server``). Fails CLOSED (unattended) on a missing signal or any error, so an
        ambiguous attendance state can never let a server-fired turn park with nobody to
        answer it."""
        check = self._attended_check
        if check is None:
            try:
                from server.chat import is_session_attended as check
            except Exception:  # noqa: BLE001 — no presence signal available ⇒ unattended
                return False
        try:
            return bool(check(origin_session or ""))
        except Exception:  # noqa: BLE001 — ambiguity fails closed to unattended
            return False

    # ── self-POST mechanics (shared by _fire and resume_origin — ADR 0050/0070) ─

    def _auth_headers(self) -> dict[str, str]:
        """Credentials for a self-invocation — see ``auth.self_invocation_headers``."""
        from a2a_impl.auth import self_invocation_headers

        return self_invocation_headers(self._bearer, self._api_key)

    def _a2a_headers(self) -> dict:
        headers = {"Content-Type": "application/json", "A2A-Version": "1.0"}
        headers.update(self._auth_headers())
        return headers

    async def _send_a2a_message(self, *, context_id: str, text: str, metadata: dict) -> str:
        """POST one ``SendMessage`` turn to our own ``/a2a`` and hold the connection
        open until the turn finishes (the A2A handler runs it synchronously).

        A2A 1.0 wire shape (matches scheduler/local.py:_fire): SendMessage, ROLE_USER,
        ``{text}`` parts, contextId + metadata on the message, A2A-Version header.
        Raises on a non-2xx response or any network/timeout error — callers decide
        what a delivery failure means (a job fire marks the row failed; a push-resume
        nudge just logs and lets the drain deliver on the next manual turn).

        Returns the durable TASK ID the turn ran under (``""`` if the body can't be
        read): the id the caller stamps on ``turn.finished`` so a console can tell which
        turn ended — see a2a_impl.wire."""
        import httpx

        message_id = str(uuid.uuid4())
        body = {
            "jsonrpc": "2.0",
            "id": message_id,
            "method": "SendMessage",
            "params": {
                "message": {
                    "role": "ROLE_USER",
                    "parts": [{"text": text}],
                    "messageId": message_id,
                    "contextId": context_id,
                    "metadata": metadata,
                },
            },
        }
        # Boot redelivery and fast recovery can race the server binding its port.
        # Retry only nudges that never connected, never a job fire or a request
        # the server may already have accepted. Keep one message id throughout.
        delays = iter(_RESUME_CONNECT_DELAYS_S if metadata.get("origin") == "background-resume" else ())
        async with httpx.AsyncClient(timeout=self._fire_timeout_s) as client:
            while True:
                try:
                    r = await client.post(f"{self._invoke_url}/a2a", headers=self._a2a_headers(), json=body)
                    break
                except httpx.ConnectError:
                    delay = next(delays, None)
                    if delay is None:
                        raise
                    await asyncio.sleep(delay)
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
        from a2a_impl.wire import task_id_from_response

        try:
            return task_id_from_response(r.json())
        except Exception:  # noqa: BLE001 — an unreadable body is not a delivery failure
            return ""

    async def _fire(
        self, job_id: str, prompt: str, fence: list[str] | None = None, *, model: str | None = None,
        incognito: bool = False,
    ) -> None:
        """POST the job to our own /a2a as a turn in a dedicated background context.

        On a delivery failure (connect error, non-2xx), mark the job failed — but only
        if the terminal hook hasn't already settled it (mark_complete is a no-op on an
        already-terminal row). A send error after the request was handed over (a read
        timeout on a long turn, a dropped connection) is NOT a failure: the turn is
        still running server-side, and marking the row first would make the turn's own
        completion a no-op and lose its result (#5797). The terminal hook settles it.
        """
        # Gate the actual self-POST on the concurrency semaphore so a fan-out can't open more
        # than ``_max_concurrency`` full turns at once. The slot is held for the WHOLE turn —
        # the A2A handler runs the turn synchronously before the POST returns — which is
        # exactly the bound we want (concurrent running turns, not just in-flight requests).
        from background import fire_auth

        async with self._slot():
            context_id = fire_auth.context_for(job_id)
            self._firing.add(context_id)
            try:
                await self._send_a2a_message(
                    # Dedicated, isolated context per job — keeps the background turn's
                    # history out of the originating chat thread; the job id rides in
                    # the context so the terminal hook can map back without metadata.
                    context_id=context_id,
                    text=prompt,
                    metadata={
                        "origin": "background",
                        "trigger": job_id,
                        "background_job_id": job_id,
                        # Detached turns must retain the origin's memory-write guard.
                        **({"incognito": True} if incognito else {}),
                        # Per-subagent tool fence (#1639): the chat entry stamps this on
                        # the turn's state and SubagentFenceMiddleware enforces it — the
                        # same allowlist the in-graph task path applies, now on detached
                        # runs too. Absent for non-registry types (no fence).
                        **({"subagent_fence": fence} if fence else {}),
                        # A fenced turn is refused on an ACP runtime — except this
                        # manager's own fire, proven by a single-use in-process token
                        # no remote A2A caller can produce (background/fire_auth.py).
                        **({fire_auth.METADATA_KEY: fire_auth.mint(job_id)} if fence else {}),
                        # The job's resolved model (#3944): the chat entry reads
                        # ``metadata.model`` as the turn's model override, exactly as a
                        # console tab's pick. Absent → the configured default.
                        **({"model": model} if model else {}),
                    },
                )
            except Exception as exc:  # noqa: BLE001
                if _accepted_send_error(exc):
                    log.warning(
                        "[background] stopped waiting on %s's turn (%r); its own completion settles the job",
                        job_id,
                        exc,
                    )
                else:
                    log.exception("[background] fire failed for %s", job_id)
                    cause = f"Background turn delivery error: {_exc_text(exc)}"
                    self.store.mark_complete(job_id, "failed", cause, error=cause)
            finally:
                self._firing.discard(context_id)
                fire_auth.discard(job_id)

    async def resume_origin(self, job) -> bool:
        """Push-resume (ADR 0070 D1): submit a terse self-A2A nudge INTO the job's
        origin session, so the origin agent runs a turn NOW — the notified-gated
        drain (``server/chat.py``) attaches the completion message to that turn,
        and the agent briefs the operator against the new data. A background
        delegate arrives as its own authored room message (#3051); other jobs retain
        the ``<task-notification>`` envelope.

        Deliberately NOT gated on the concurrency semaphore: this is an
        origin-session turn, not a background job — queuing the briefing behind
        the very jobs it reports on would deadlock a full fan-out. A mid-turn
        origin session is safe: the A2A server serializes turns per thread_id
        (``server/turn_control.py:_thread_lock``), so the nudge queues and runs after the
        in-flight turn. Never raises; returns whether the nudge was delivered.
        On failure nothing is lost — ``notified`` is untouched, so the report
        still drains on the session's next manual turn."""
        verb = "failed" if job.status == "failed" else "finished"
        text = (
            f"[background job {job.id} ({job.description}) {verb} — its completion message "
            "is attached to this turn; review it and brief the operator]"
        )
        # Turn-lifecycle events (#1767): the nudge holds the connection open for the whole
        # origin-session turn (the agent briefs the operator against the drained report),
        # which the console can't otherwise see — no typing indicator, no stream. Emit
        # `turn.started` before and `turn.finished` after so an open origin-session tab
        # renders its typing indicator ("responding to background reports…") for the turn.
        session_id = job.origin_session
        # Snapshot SSE-boundary attendance ONCE, here at resume time (#3110): a nudge into a
        # session a live operator is watching may park for HITL; an unattended one keeps the
        # autonomous auto-answer. Stamped on the turn so the decision is deterministic and
        # matches the batch path (which snapshots the same origin session the same way).
        attended = self._session_attended(session_id)
        self._publish_turn("turn.started", session_id=session_id, origin="background-resume", trigger=job.id)
        ok = False
        task_id = ""
        try:
            task_id = await self._send_a2a_message(
                context_id=session_id,
                text=text,
                metadata={
                    # NOT "background": the terminal hook routes origin=="background"
                    # turns back into _handle_background_terminal — the nudge turn is
                    # an ordinary origin-session turn with its own provenance.
                    "origin": "background-resume",
                    "trigger": job.id,
                    "background_job_id": job.id,
                    # Live operator attendance at resume time (#3110). Attended ⇒ the turn
                    # is eligible to park for ask_human / request_user_input; unattended ⇒
                    # the existing no-deadlock autonomous auto-answer.
                    "attended": attended,
                    "operator_controllable": attended,
                    # The spawning turn's tool fence: the nudge is a server-fired turn
                    # into the origin context, and every fresh pass stamps its own fence
                    # (an unfenced one stamps ``[]``), so a job a fenced turn left behind
                    # must carry that fence here or its briefing would run unfenced.
                    **_fence_metadata(getattr(job, "origin_fence", None)),
                },
            )
            ok = True
            return True
        except Exception as exc:  # noqa: BLE001 — push-resume is best-effort by contract
            log.warning(
                "[background] push-resume for %s into %s failed (%s) — the report will "
                "drain on that session's next turn",
                job.id,
                job.origin_session,
                exc,
            )
            return False
        finally:
            self._publish_turn(
                "turn.finished",
                session_id=session_id,
                origin="background-resume",
                trigger=job.id,
                ok=ok,
                task_id=task_id,
            )

    async def resume_origin_session(self, origin_session: str, jobs: list, *, reason: str = "restart") -> bool:
        """Push-resume ONE turn into ``origin_session`` for several outcomes that are all
        waiting to drain there (#5053 — the boot redelivery of a restart's strands; with
        ``reason="form"``, the deliveries an open form held back, re-pushed once it
        resolved — the nudge's wording and trigger say which). The
        turn's drain attaches every pending outcome of the session, so one nudge per
        session is the whole delivery; a nudge per job would leave every turn after the
        first with nothing attached. A single job keeps the ordinary ``resume_origin``.

        No Activity-wake fallback, deliberately: a wake never drains, so replaying one on
        every restart would brief the same outcome again each time. On failure the
        outcomes stay pending and drain on the session's next turn. Never raises."""
        if not jobs:
            return False
        if len(jobs) == 1:
            return await self.resume_origin(jobs[0])
        from graph.middleware.subagent_fence import intersect_fences

        fence: list[str] = []
        for job in jobs:
            fence = intersect_fences(fence, list(getattr(job, "origin_fence", None) or []))
        ids = ", ".join(j.id for j in jobs)
        why = "while a form was open here" if reason == "form" else "before a restart"
        text = (
            f"[{len(jobs)} background jobs ({ids}) finished without reaching this conversation {why} "
            "— their completion messages are attached to this turn; review them and brief the operator]"
        )
        attended = self._session_attended(origin_session)
        trigger = f"{'form-redelivery' if reason == 'form' else 'redelivery'}:{jobs[0].id}"
        self._publish_turn("turn.started", session_id=origin_session, origin="background-resume", trigger=trigger)
        ok = False
        task_id = ""
        try:
            task_id = await self._send_a2a_message(
                context_id=origin_session,
                text=text,
                metadata={
                    "origin": "background-resume",
                    "trigger": trigger,
                    "attended": attended,
                    "operator_controllable": attended,
                    **_fence_metadata(fence),
                },
            )
            ok = True
            return True
        except Exception as exc:  # noqa: BLE001 — best-effort by contract
            log.warning(
                "[background] redelivery push-resume into %s failed (%s) — the outcomes will drain on "
                "that session's next turn",
                origin_session,
                exc,
            )
            return False
        finally:
            self._publish_turn(
                "turn.finished",
                session_id=origin_session,
                origin="background-resume",
                trigger=trigger,
                ok=ok,
                task_id=task_id,
            )

    # ── fan-out batch-join (#1766) ────────────────────────────────────────────

    def _batch_fence(self, batch_id: str) -> list[str]:
        """The fence a batch's coalesced nudge runs under: the intersection of every
        member's ``origin_fence`` (narrowest wins; normally one spawning turn's)."""
        from graph.middleware.subagent_fence import intersect_fences

        fence: list[str] = []
        for member in self.store.batch_origin_fences(batch_id):
            fence = intersect_fences(fence, member)
        return fence

    def _claim_batch(self, batch_id: str) -> bool:
        """Atomically claim a batch for its single join nudge. Returns ``True`` if THIS
        caller won the claim (and must fire the join), ``False`` if the batch was already
        joined. SYNCHRONOUS — no ``await`` between the membership check and the add — so two
        concurrent settles (or a settle racing the straggler timeout) can't both win under
        asyncio's single-threaded scheduling. This is the no-double-fire guarantee."""
        if batch_id in self._joined_batches:
            return False
        self._joined_batches.add(batch_id)
        return True

    async def resume_for_terminal(self, job) -> bool | None:
        """Batch-aware terminal delivery (#1766). The server calls this in place of
        ``resume_origin`` when a background job settles, so a fan-out coalesces into ONE
        push-resume instead of N drip-fed briefings.

        - **Singleton** (no ``batch_id``, or a batch of one) → delegate to
          ``resume_origin`` — the UNCHANGED single-job push-resume. Returns its bool.
        - **Not the last member** to settle → hold: arm the straggler timeout once and
          return ``None`` (nothing delivered, NOT a failure — the last member delivers).
        - **Last member** to settle → win the single-fire claim and push-resume the WHOLE
          fan-out once via ``resume_origin_batch`` (the per-session drain then attaches
          every sibling report to that one turn). A duplicate last-member — the claim was
          already taken by a sibling or the straggler timeout — returns ``None``.

        Never raises. Incognito batches never reach here: the server's ``_should_auto_resume``
        guard skips an incognito job before calling this (all members of one turn share the
        incognito flag), so no push-resume fires — their reports still drain normally."""
        batch_id = getattr(job, "batch_id", None)
        if not batch_id or self.store.batch_size(batch_id) <= 1:
            return await self.resume_origin(job)
        if self.store.batch_outstanding(batch_id) > 0:
            # Siblings still running — hold this completion; the last to settle fires the
            # single coalesced nudge. Arm the straggler timeout so a hung member can't
            # strand the finished reports forever.
            self._ensure_batch_timeout(batch_id, job.origin_session)
            return None
        # Last member settled. Win the single-fire claim (or bail if a sibling / the
        # timeout already fired), then push-resume the whole fan-out exactly once.
        if not self._claim_batch(batch_id):
            return None
        self._cancel_batch_timeout(batch_id)  # settled naturally — no straggler nudge needed
        return await self.resume_origin_batch(batch_id, job.origin_session)

    def _ensure_batch_timeout(self, batch_id: str, origin_session: str) -> None:
        """Arm ONE straggler-timeout task for a batch, idempotently. If the batch hasn't
        joined within ``_batch_join_timeout_s`` (a member hung), force the join so the
        already-finished reports still land. Best-effort; no-op off-loop or if already
        armed/joined."""
        if batch_id in self._batch_timeouts or batch_id in self._joined_batches:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _straggle() -> None:
            try:
                await asyncio.sleep(self._batch_join_timeout_s)
                if not self._claim_batch(batch_id):
                    return  # the batch joined normally while we slept
                await self.resume_origin_batch(batch_id, origin_session)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — the straggler join is best-effort
                log.exception("[background] batch straggler-join failed for %s", batch_id)

        t = loop.create_task(_straggle(), name=f"background.batch-timeout.{batch_id}")
        self._batch_timeouts[batch_id] = t
        self._fire_tasks.add(t)  # hold a ref so the sleep isn't GC'd mid-flight
        t.add_done_callback(self._fire_tasks.discard)
        t.add_done_callback(lambda _t, b=batch_id: self._batch_timeouts.pop(b, None))

    def _cancel_batch_timeout(self, batch_id: str) -> None:
        """Cancel a batch's straggler timeout once the batch joined normally (no straggler
        nudge needed). No-op when none is armed."""
        t = self._batch_timeouts.pop(batch_id, None)
        if t is not None and not t.done():
            t.cancel()

    async def resume_origin_batch(self, batch_id: str, origin_session: str) -> bool:
        """Push-resume a whole fan-out ONCE (#1766). Same self-A2A mechanics as
        ``resume_origin`` (a nudge into ``origin_session`` wrapped in ``turn.started`` /
        ``turn.finished``), but the text summarizes the batch — the per-session drain
        (``server/chat.py``) attaches EVERY sibling report to this one turn, so the agent
        synthesizes a single briefing across all of them. If a straggler forced an early
        join (members still running), the text says only the settled ones are attached and
        the rest will notify separately. Never raises; returns whether the nudge landed —
        on failure ``notified`` is untouched, so the reports still drain next manual turn."""
        counts = self.store.batch_status_counts(batch_id)
        total = self.store.batch_size(batch_id)
        running = counts.get("running", 0)
        settled_counts = {k: v for k, v in counts.items() if k in _TERMINAL_STATUSES}
        settled = sum(settled_counts.values())
        summary = ", ".join(f"{k} {v}" for k, v in sorted(settled_counts.items())) or "no reports"
        if running > 0:
            text = (
                f"[{settled} of {total} background jobs from your fan-out have finished ({summary}); "
                "their completion messages are attached to this turn — synthesize ONE briefing against "
                f"them. The remaining {running} are still running and will notify separately.]"
            )
        else:
            text = (
                f"[all {total} background jobs from your fan-out have finished ({summary}) — their completion "
                "messages are attached to this turn; synthesize ONE briefing against all of them]"
            )
        # Same attendance snapshot as the singleton path (#3110), on the SAME origin session:
        # a coalesced batch briefing into an attended session may park for HITL, an unattended
        # one keeps the autonomous auto-answer. Both paths go through ``_session_attended`` so
        # they can never make different decisions for one origin session.
        attended = self._session_attended(origin_session)
        # Turn-lifecycle events (#1767), keyed on the batch id: the nudge holds the
        # connection open for the whole origin-session briefing turn.
        self._publish_turn("turn.started", session_id=origin_session, origin="background-resume", trigger=batch_id)
        ok = False
        task_id = ""
        try:
            task_id = await self._send_a2a_message(
                context_id=origin_session,
                text=text,
                metadata={
                    "origin": "background-resume",
                    "trigger": batch_id,
                    "background_batch_id": batch_id,
                    # Live operator attendance at resume time (#3110) — see resume_origin.
                    "attended": attended,
                    "operator_controllable": attended,
                    # The spawning turn's fence (see resume_origin) — the intersection of
                    # every member's, which all came from the one spawning turn.
                    **_fence_metadata(self._batch_fence(batch_id)),
                },
            )
            ok = True
            return True
        except Exception as exc:  # noqa: BLE001 — push-resume is best-effort by contract
            log.warning(
                "[background] batch push-resume for %s into %s failed (%s) — the reports will "
                "drain on that session's next turn",
                batch_id,
                origin_session,
                exc,
            )
            return False
        finally:
            self._publish_turn(
                "turn.finished",
                session_id=origin_session,
                origin="background-resume",
                trigger=batch_id,
                ok=ok,
                task_id=task_id,
            )


def _origin_fence(fence: list[str] | None) -> list[str]:
    """The spawning turn's fence: the explicit one, else the calling tool's scope
    (``graph.fence_scope`` — ``[]`` outside a turn)."""
    if fence is not None:
        return [str(t) for t in fence]
    from graph.fence_scope import current_fence

    return current_fence()


def _fence_metadata(fence) -> dict:
    """Request metadata that fences a server-fired turn (``{}`` when unfenced — the
    turn then stamps no fence explicitly)."""
    fence = [str(t) for t in (fence or [])]
    return {"subagent_fence": fence} if fence else {}


def _resolved_subagent_def(subagent_type: str):
    """The registry subagent with any config override of ``tools`` /
    ``inherit_read_tools`` applied (mirrors ``operator_api.subagents.list_subagents``),
    or None when the type isn't a registry subagent."""
    from dataclasses import replace

    from graph.subagents.config import SUBAGENT_REGISTRY

    registry_def = SUBAGENT_REGISTRY.get(subagent_type)
    if registry_def is None:
        return None
    tools = list(registry_def.tools or [])
    inherit_reads = registry_def.inherit_read_tools
    try:
        from runtime.state import STATE

        override = getattr(STATE.graph_config, subagent_type, None) if STATE.graph_config else None
        tools = list(override.tools) if override is not None and override.tools is not None else tools
        inherit_reads = getattr(override, "inherit_read_tools", inherit_reads)
    except Exception:  # noqa: BLE001 — config overlay is best-effort
        pass
    return replace(registry_def, tools=tools, inherit_read_tools=inherit_reads)


def _subagent_fence(subagent_type: str) -> list[str]:
    """The subagent's resolved tool allowlist for a detached run (#1639): the registry
    ``tools`` with any config override applied — the SAME fence the in-graph ``task``
    path enforces (mirrors ``operator_api.subagents.list_subagents``'s resolution).
    Empty when the type isn't a registry subagent (no fence). Best-effort: a
    resolution failure means no fence, never a failed fire."""
    try:
        resolved = _resolved_subagent_def(subagent_type)
        if resolved is None:
            return []
        from graph.agent import _subagent_tool_names
        from graph.middleware.subagent_fence import FENCE_DENY_ALL
        from runtime.state import STATE

        lead_tools = getattr(STATE.graph, "bound_tools", []) or []
        names = _subagent_tool_names(
            resolved,
            [*resolved.tools, *(t.name for t in lead_tools)],
            config=STATE.graph_config,
            lead_tools=lead_tools,
        )
        return names or [FENCE_DENY_ALL]
    except Exception:  # noqa: BLE001
        return []


def _declared_tool_refusal(subagent_type: str) -> str | None:
    """Why a background run of ``subagent_type`` can't bind its declared tools, or None.

    A detached job runs the lead graph fenced to the subagent's allowlist, so its tools
    are whatever that graph binds (lead + ``tools.subagent_only``). Resolved with the SAME
    function the in-graph ``task`` path uses (``graph.agent._effective_subagent_tools``),
    and refused on the same condition ``_run_subagent`` errors on: the subagent DECLARED
    tools and none of them resolve. A partly-bound allowlist runs, as in the foreground
    (a plugin may name another plugin's tools that this agent doesn't have). Without this
    the job would run tool-less and come back "blocked" a whole turn later.

    None when there's nothing to check against: a non-registry type, a declared-empty
    (text-only) subagent, or no live graph."""
    resolved = _resolved_subagent_def(subagent_type)
    if resolved is None or not resolved.tools:
        return None
    from runtime.state import STATE

    graph = STATE.graph
    graph_tools = [
        *(getattr(graph, "bound_tools", None) or []),
        *(getattr(graph, "subagent_only_tools", None) or []),
    ]
    if not graph_tools:
        return None
    from graph.agent import _effective_subagent_tools, _migrated_subagent_tool_names

    tool_map = {t.name: t for t in graph_tools if getattr(t, "name", None)}
    bound = {t.name for t in _effective_subagent_tools(STATE.graph_config, resolved, tool_map)}
    if any(name in bound for name in _migrated_subagent_tool_names(resolved)):
        return None
    return (
        f"Not dispatched: subagent '{subagent_type}' declares tools "
        f"{', '.join(resolved.tools)}, but none of them is bound on this agent, so a "
        "background run would have no tools to work with. Enable the plugin that provides "
        f"them (or remove them from tools.disabled), or change subagents.{subagent_type}.tools."
    )


def _build_fired_prompt(subagent_type: str, description: str, prompt: str) -> str:
    """Compose the message the background turn runs.

    The background turn runs the full lead graph (ADR 0050 — self-POST substrate); the
    subagent's own system prompt is prepended as role guidance, and the tool allowlist
    is enforced separately via the ``subagent_fence`` fire metadata (#1639)."""
    role = ""
    try:
        from graph.prompts import build_subagent_prompt
        from graph.subagents.config import SUBAGENT_REGISTRY

        if subagent_type in SUBAGENT_REGISTRY:
            role = (build_subagent_prompt(subagent_type) or "").strip()
    except Exception:  # noqa: BLE001 — role guidance is best-effort
        role = ""

    header = f"[Background task — running detached as the '{subagent_type}' role]\nTask: {description}\n"
    guidance = (
        "\n\nWork autonomously to completion and end your turn with the finished result "
        "as your final message — it will be delivered back to the conversation that "
        "requested this task."
    )
    if role:
        return f"{header}\n{role}\n\n---\n\n{prompt}{guidance}"
    return f"{header}\n{prompt}{guidance}"
