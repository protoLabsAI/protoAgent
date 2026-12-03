"""Scheduler protocol — the contract the backend honors.

``LocalScheduler`` implements this shape; the agent-facing tools in
``tools/scheduler_tools.py`` only see the protocol, so it stays a clean seam for an
alternative backend a fork might add.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol


@dataclass
class Job:
    """A scheduled future invocation.

    ``schedule`` is either a 5-field cron expression (e.g.
    ``"0 9 * * 1-5"``) or an ISO-8601 datetime for one-shot fires
    (e.g. ``"2026-05-01T15:00:00+00:00"``). Backends auto-detect.

    ``agent_name`` namespaces the job — a shared sqlite path can serve N
    protoAgent instances without cross-firing.
    """

    id: str
    prompt: str
    schedule: str
    agent_name: str
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    next_fire: str | None = None  # ISO; None means "compute on save"
    last_fire: str | None = None
    # IANA timezone the cron expression is evaluated in (e.g. "America/Chicago").
    # None = UTC. Ignored for one-shot ISO schedules (those carry their own offset).
    timezone: str | None = None
    # Execution context, distinct from provenance. Null/system:activity requests
    # a durable job:<uuid> owner (ADR 0129); explicit non-Activity targets retain
    # interactive wait, same-chat schedule and run_in_session continuity.
    context_id: str | None = None
    # Nullable result destination, never an implicit execution target.
    origin_session: str | None = None
    enabled: bool = True
    # Auto-expiry (#2992): a recurring schedule shouldn't run forever by default.
    # ``ttl`` is a duration — human shorthand ("7d", "24h", "2w") or ISO-8601
    # ("P7D") — after which (measured from ``created_at``) the job auto-cancels.
    # ``max_fires`` auto-cancels after N firings; ``fire_count`` tracks them.
    ttl: str | None = None
    max_fires: int | None = None
    fire_count: int = 0
    # Delivery receipt only; ttl/max_fires remain the sole expiry policy.
    expiry_notice_sent: bool = False
    # Outcome tracking (#3376). `fire_count` counts deliveries; these say whether
    # the turns actually worked, so a job failing every run is visible instead of
    # looking healthy. `consecutive_failures` resets the moment one succeeds.
    consecutive_failures: int = 0
    last_error: str | None = None
    last_ok: str | None = None
    # The tool fence of the turn that created the job (#1639/#2972), recorded from the
    # calling tool's scope (``graph.fence_scope``) — a fire is a server-fired turn and
    # runs under it, so work a fenced turn scheduled never runs unfenced. ``[]`` = none.
    fence: list[str] = field(default_factory=list)
    # Unresolved legacy continuation ownership; visible but not dispatchable.
    execution_hold: str | None = None

    # Preferred result destination; independent of execution and origin provenance.
    result_destination: Literal["origin", "home"] = "origin"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class SchedulerBackend(Protocol):
    """The minimum surface a backend implements.

    Methods are sync because the agent tools wrap them in their own
    async functions; a backend that needs async I/O handles it internally.
    """

    name: str  # short label for logs / agent-facing strings: "local"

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
        """Persist a new job. Returns the stored ``Job`` (with
        backend-assigned id and next_fire if the caller didn't set them).

        ``enqueue_key`` atomically deduplicates enqueue across retries, even after
        the job is deleted or completes. Reuse returns the original enqueue snapshot.
        A new key replaces a pending job on the supplied id in the same transaction.
        Backends must reject unsupported durable enqueue rather than silently replay.

        ``restore_state`` is a trusted undo snapshot: persist its fence, enabled
        state, timestamps and run history atomically with the new row. Without
        it, new jobs use fresh state and the calling turn's fence.

        ``timezone`` is an IANA name the cron expression is evaluated in
        (None = UTC). Raises ``ValueError`` for malformed schedule/timezone.

        ``context_id`` is the A2A contextId to fire into (None or system:activity → a
        persisted isolated job owner). Explicit other targets continue that session.
        Backends unable to honor isolation must report it rather than silently
        route to Activity.

        ``origin_session`` is the chat session that created the schedule (#2990) —
        distinct from ``context_id`` (where the fire runs): the host delivers the
        fire's RESULT back to this session as a ScheduledReportCard. None → no
        delivery. Backends that can't deliver may ignore it.

        ``result_destination`` selects the origin chat (default) or Home for results.
        Values other than "origin" or "home" raise ``ValueError``.

        ``ttl`` / ``max_fires`` auto-expire the job (#2992): after
        ``created_at + ttl`` elapses, or after ``max_fires`` firings, the
        backend cancels it. ``ttl`` must satisfy ``parse_ttl`` — raises
        ``ValueError`` for an unparseable duration or ``max_fires < 1``."""
        ...

    def mark_expiry_notice_sent(self, job_id: str, generation: str) -> None:
        """Persist a result-card notice receipt, conditional on the job's created_at."""
        ...

    def cancel_job(self, job_id: str) -> bool:
        """Remove a job. Returns ``True`` if a row was deleted."""
        ...

    def update_job(
        self,
        job_id: str,
        prompt: str,
        schedule: str,
        *,
        timezone: str | None = None,
    ) -> Job:
        """Edit an existing job in place: replace its ``prompt`` / ``schedule`` /
        ``timezone`` and recompute the next fire. Returns the updated ``Job``.

        Atomic from the operator's view (vs cancel-then-re-add): the id, created_at
        and last_fire are preserved. Raises ``ValueError`` if no such job exists or
        the schedule/timezone is malformed."""
        ...

    def set_enabled(self, job_id: str, enabled: bool) -> Job:
        """Pause (``enabled=False``) or resume (``enabled=True``) a job, returning the
        updated ``Job``.

        OPTIONAL — like ``get_job``, this isn't part of the minimal surface every
        backend must provide; callers check for it with ``getattr`` and fall back
        gracefully when a backend omits it. The Work view's Pause/Resume controls
        (#4955 §4.3) call it on the local backend.

        A paused job stays in the store but no due tick fires it. Resuming a cron
        job recomputes ``next_fire`` from now, so a job paused across many missed
        slots fires once at its next slot rather than replaying every skipped run;
        resuming a one-shot whose time has already passed keeps it for the next tick.
        Raises ``ValueError`` if no such job exists (matching ``update_job``)."""
        ...

    def list_runs(self, job_id: str, limit: int = 50, before: str | None = None) -> list[dict[str, Any]]:
        """A job's past runs, newest first, bounded by ``limit`` (ADR 0135 D8).

        OPTIONAL — like ``set_enabled``, callers check for it with ``getattr``. The
        local backend reads its ``occurrences`` ledger, the one run-history source;
        each run carries ``scheduled_for``, ``state``, ``task_state``, ``ok`` and
        ``error``, plus ``started_at`` / ``ended_at`` / ``duration_s`` and ``reported``
        (each ``None`` when unknown). An id with no recorded runs returns ``[]``.
        ``before`` is an opaque cursor from ``list_runs_page``: only runs older than
        it are returned, and one that does not decode is a ``ValueError``."""
        ...

    def list_runs_page(self, job_id: str, limit: int = 50, before: str | None = None) -> dict[str, Any]:
        """One page of ``list_runs`` with the cursor for the next older page:
        ``{"runs": [...], "next_cursor": str | None}``.

        OPTIONAL — like ``list_runs``, callers check for it with ``getattr``; a
        backend without it serves the first page only. ``next_cursor`` is set when
        the page came back full, else ``None``."""
        ...

    def record_run_report(self, job_id: str, task_id: str, reported: bool) -> bool:
        """Record on a run's history entry whether it posted its result card
        (``True``) or completed with nothing to report (``False``).

        OPTIONAL — like ``list_runs``, callers check for it with ``getattr``. The
        server calls it once it decides to post or skip a scheduled fire's card;
        the local backend stamps the matching ``occurrences`` row. Returns whether
        a run was matched; never raises."""
        ...

    def list_jobs(self) -> list[Job]:
        """All jobs visible to the calling agent. Implementations are
        responsible for filtering by ``agent_name`` so multi-agent
        deployments stay isolated."""
        ...

    async def start(self) -> None:
        """Start any background polling. No-op for a backend that doesn't
        need it."""
        ...

    async def stop(self) -> None:
        """Cleanly shut down background work."""
        ...


# ── shared helpers ──────────────────────────────────────────────────────────


_CRON_PATTERN = re.compile(r"^\s*\S+\s+\S+\s+\S+\s+\S+\s+\S+\s*$")


def is_cron(schedule: str) -> bool:
    """Heuristic: does ``schedule`` look like a 5-field cron expression?

    Used by both backends to decide between cron-iter and
    ``datetime.fromisoformat``. Doesn't validate semantics — that
    happens when the schedule is parsed.
    """
    return bool(_CRON_PATTERN.match(schedule)) and not _looks_like_iso(schedule)


def _looks_like_iso(schedule: str) -> bool:
    # An ISO datetime starts with a ``YYYY-MM-DD`` date (then ``T`` or a space before the
    # time). A bare ``T`` anywhere is NOT a signal: cron names days and months with one —
    # TUE, THU, SAT, OCT, SEPT — and ``0 9 * * TUE`` must stay a cron (#5901).
    return _has_iso_date_prefix(schedule)


def _has_iso_date_prefix(schedule: str) -> bool:
    head = schedule.strip().split(" ", 1)[0]
    return bool(re.match(r"^\d{4}-\d{2}-\d{2}", head))


def parse_iso_to_utc(schedule: str) -> datetime:
    """Parse an ISO-8601 datetime, treating naive inputs as UTC.

    Raises ``ValueError`` for malformed strings.
    """
    dt = datetime.fromisoformat(schedule)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


# ── job TTL (#2992) ─────────────────────────────────────────────────────────

_TTL_SHORTHAND = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdw])$", re.IGNORECASE)
_TTL_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_ISO_DURATION = re.compile(
    r"^P(?:(?P<weeks>\d+(?:\.\d+)?)W)?"
    r"(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?"
    r"(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$",
    re.IGNORECASE,
)


def parse_ttl(ttl: str) -> timedelta:
    """Parse a job TTL string into a ``timedelta``.

    Accepts a human shorthand — ``"7d"``, ``"24h"``, ``"2w"``, ``"30m"``,
    ``"90s"`` — or an ISO-8601 duration — ``"P7D"``, ``"PT12H"``,
    ``"P1DT6H"``. Raises ``ValueError`` for anything else (including a
    zero/negative duration), so a nonsense TTL is rejected at ``add_job``
    time rather than silently never expiring.
    """
    text = (ttl or "").strip()
    if not text:
        raise ValueError("scheduler: ttl must be a non-empty duration string")
    m = _TTL_SHORTHAND.match(text)
    if m:
        amount, unit = m.groups()
        delta = timedelta(seconds=float(amount) * _TTL_UNIT_SECONDS[unit.lower()])
    else:
        m = _ISO_DURATION.match(text)
        if not m or not any(m.groupdict().values()):
            raise ValueError(
                f"scheduler: unparseable ttl {ttl!r} — use a shorthand like "
                f"'7d' / '24h' / '2w' or an ISO-8601 duration like 'P7D'"
            )
        parts = {k: float(v) for k, v in m.groupdict().items() if v}
        delta = timedelta(
            weeks=parts.get("weeks", 0.0),
            days=parts.get("days", 0.0),
            hours=parts.get("hours", 0.0),
            minutes=parts.get("minutes", 0.0),
            seconds=parts.get("seconds", 0.0),
        )
    if delta <= timedelta(0):
        raise ValueError(f"scheduler: ttl {ttl!r} must be a positive duration")
    return delta


def job_expires_at(job) -> datetime | None:
    """Derive the TTL deadline from existing fields without storing another clock."""
    ttl = getattr(job, "ttl", None)
    if not ttl:
        return None
    return parse_iso_to_utc(job.created_at) + parse_ttl(ttl)
