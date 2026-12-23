"""Durable "decision needed" ledger (#4725, item 1).

When the agent reaches a choice it is not allowed to make on its own — a skill rule
forbids proceeding on judgment, a destructive or outward-facing step, an operator-only
call — it calls ``request_decision`` (``tools/lg_tools.py``). Since #5678 slice 10 that
tool never pauses: it writes a NO-PAUSE record here (a thread, no interrupt id) and the turn
ends; the answer reaches the agent later as a delivery turn. A decision PAUSE (``kind:
"decision"`` interrupt) still comes from the unattended policy's ask tier and from a
``request_decision`` paused before the upgrade. On an UNATTENDED turn (scheduler / inbox /
background) every other HITL interrupt auto-answers so the turn can't deadlock
(``server/turn_control.py``); a decision pause is the ONE exception (ADR 0070, #4725): the
turn parks and waits for a person.

A parked decision therefore has to outlive the turn's checkpoint — the ``input-required``
A2A task is TTL-exempt, but the console needs a durable, queryable handle independent of
it. That handle is a record here: question, options, the session it belongs to, the agent
that asked, when. The operator answers it over ``GET/POST /api/decisions``
(``operator_api/decision_routes.py``), which resumes the parked turn.

Storage is one SQLite table under the per-instance data dir (ADR 0004/0065), mirroring the
other durable stores (``inbox/store.py``). Every state change publishes
``decision.changed {id, session_id, state}`` on the bus (ADR 0039, the same pattern as
``directive.changed``) so a console view refreshes without polling.

Expiry is delivered through the same guarded checkpoint resume as operator answers.
New decisions queue best-effort chat-surface notifications outside the request path.
"""

from __future__ import annotations

import json
import logging
import math
import os
import secrets
import sqlite3
import contextlib
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

log = logging.getLogger("protoagent.decisions")

STATE_PENDING = "pending"
STATE_ANSWERED = "answered"
STATE_EXPIRED = "expired"
STATE_CANCELLED = "cancelled"
STATE_WITHDRAWN = "withdrawn"
#: How an answer was given: a listed option was picked, or the answer was typed.
ANSWER_KINDS = ("option", "text")
STATES = (STATE_PENDING, STATE_ANSWERED, STATE_EXPIRED, STATE_CANCELLED, STATE_WITHDRAWN)

#: A question is a sentence or two, not a pasted essay; bounded so one record can't bloat
#: the store or the inbox render. Options are short labels.
MAX_QUESTION_CHARS = 4000
MAX_LABEL_CHARS = 400
MAX_ANSWER_CHARS = 4000
MAX_OPTIONS = 25

# Server-owned admission decision, with no graph checkpoint to resume.
SPEND_CAP_PREFIX = "spend-cap:"


def is_spend_cap_decision(rec: Decision) -> bool:
    """Whether the record controls instance admission rather than a parked graph."""
    return not rec.thread_id and rec.interrupt_id.startswith(SPEND_CAP_PREFIX)


def is_unpaused_decision(rec: Decision) -> bool:
    """Whether the record lives in the ledger on its own, with no checkpoint pause (#5678).

    Such a record belongs to a chat thread (non-empty ``thread_id``) but was never raised
    on an interrupt (empty ``interrupt_id``), so there is no pause for a later turn on that
    thread to drop. It is never "stranded": the stranded-record reconcile
    (``graph/decision_reconcile.py``) only closes a record whose checkpoint provably lost
    the interrupt it names, and this one names none. Spend-cap and restart-recovery
    records are a different kind: they carry a marker ``interrupt_id`` and no thread."""
    return bool(rec.thread_id) and not rec.interrupt_id


# One lock for every store object: :func:`decision_store` may hand out a fresh one per call,
# and the SQLite file is shared; serialize the read-modify-write of answer/cancel so two
# store objects over the same db can't race a non-pending transition.
_LOCK = threading.RLock()


class DecisionError(ValueError):
    """A decision operation the caller can correct (empty question, unknown id, already
    answered, unknown option)."""


class DecisionNotFound(DecisionError):
    """No decision with that id."""


class DecisionClosed(DecisionError):
    """The decision is no longer pending (already answered / cancelled / expired)."""


def normalize_options(raw) -> list[dict]:
    """Shape the tool's ``list[str | dict]`` into ``[{id, label, description?}]``.

    A bare string becomes ``{"id": s, "label": s}``; a dict carries its own ``id`` /
    ``label`` / ``description`` (``label`` defaults to ``id`` and vice-versa). Ids are made
    unique (a ``-2`` suffix on a clash) so an answer can address exactly one option, and
    labels/descriptions are clipped. Anything that isn't a string or a mappable dict is
    skipped. Bounded to :data:`MAX_OPTIONS`."""
    raw = list(raw or [])
    if sum(isinstance(o, dict) and o.get("recommended") is True for o in raw) > 1:
        raise DecisionError("at most one option may be recommended")
    out: list[dict] = []
    seen: set[str] = set()
    for i, item in enumerate(raw[:MAX_OPTIONS]):
        desc = None
        if isinstance(item, str):
            label = item.strip()
            oid = label
        elif isinstance(item, dict):
            label = str(item.get("label") or item.get("id") or "").strip()
            oid = str(item.get("id") or item.get("label") or "").strip()
            raw_desc = item.get("description")
            desc = str(raw_desc).strip() if raw_desc else None
        else:
            continue
        label = (label or oid)[:MAX_LABEL_CHARS]
        oid = (oid or label or f"option-{i + 1}")[:MAX_LABEL_CHARS]
        base = oid
        n = 2
        while oid in seen:
            oid = f"{base}-{n}"
            n += 1
        seen.add(oid)
        entry = {"id": oid, "label": label or oid}
        if desc:
            entry["description"] = desc[:MAX_LABEL_CHARS]
        if isinstance(item, dict) and "recommended" in item:
            entry["recommended"] = item["recommended"] is True
        out.append(entry)
    return out


@dataclass
class Decision:
    id: str
    session_id: str
    agent: str
    question: str
    options: list[dict] = field(default_factory=list)
    created_at: str = ""
    state: str = STATE_PENDING
    answer: str | None = None
    answered_at: str | None = None
    # Optional expiry and its stated default; no expiry waits indefinitely.
    expires_at: str | None = None
    default_option: str | None = None
    thread_id: str = ""
    interrupt_id: str = ""
    context: str = ""

    default_action: str | None = None
    withdraw_reason: str | None = None
    answered_by: str | None = None
    answered_surface: str | None = None
    # How the answer was given: "option" (a listed option was picked) or "text" (typed).
    # None while pending, and on an expired, withdrawn or cancelled record.
    answer_kind: str | None = None
    # Typed text never answers this decision: the operator must pick a listed option (#5678).
    requires_pick: bool = False
    # When the operator was reminded this decision is still open; None until reminded.
    reminded_at: str | None = None
    # When the answer reached the agent as a new turn; None until delivered.
    delivered_at: str | None = None
    priority: str = "normal"

    def option_label(self, option: str | None) -> str | None:
        return next(
            (str(o.get("label") or o["id"]) for o in self.options if isinstance(o, dict) and o.get("id") == option),
            option,
        )

    def to_dict(self) -> dict:
        return {
            **asdict(self),
            "default_action_text": self.default_action or "carry on without this step",
            "answer_label": self.option_label(self.answer),
            "notice_id": f"decision-{self.id}",
        }

    @property
    def pending(self) -> bool:
        return self.state == STATE_PENDING

    def option_ids(self) -> list[str]:
        return [str(o.get("id")) for o in self.options if isinstance(o, dict) and o.get("id")]

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Decision:
        try:
            options = json.loads(row["options"]) if row["options"] else []
        except (TypeError, ValueError):
            options = []
        return cls(
            id=str(row["id"]),
            session_id=str(row["session_id"] or ""),
            agent=str(row["agent"] or ""),
            question=str(row["question"] or ""),
            options=options if isinstance(options, list) else [],
            created_at=str(row["created_at"] or ""),
            state=str(row["state"] or STATE_PENDING),
            answer=row["answer"],
            answered_at=row["answered_at"],
            expires_at=row["expires_at"],
            default_option=row["default_option"],
            thread_id=row["thread_id"],
            interrupt_id=row["interrupt_id"],
            context=row["context"],
            **{k: row[k] for k in ("default_action", "withdraw_reason", "answered_by", "answered_surface", "answer_kind")},
            requires_pick=bool(row["requires_pick"]),
            reminded_at=row["reminded_at"],
            delivered_at=row["delivered_at"],
            priority=row["priority"] if "priority" in row.keys() and row["priority"] in ("low", "normal", "high") else "normal",
        )


def _publish(topic: str, data: dict) -> None:
    """Best-effort bus push so a console view can refresh on a change. No-op when the host
    hasn't wired a publisher; a bus hiccup must never break a ledger write."""
    try:
        from graph.plugins.host import HOST

        if HOST.publish:
            HOST.publish(topic, data)
    except Exception:  # noqa: BLE001
        pass


def _resolve_db_path() -> Path:
    from infra.paths import instance_paths

    return instance_paths().store("decisions") / "decisions.db"


def _console_link(session_id: str) -> str:
    """Best-effort console deep-link to the deciding session. A lookup failure
    degrades to an empty link rather than dropping the whole notification."""
    try:
        from graph.sdk import console_url
        from security.public_console import public_origin

        base = public_origin() or console_url() or ""
        return f"{base.rstrip('/')}/app/?{urlencode({'session': session_id})}"
    except Exception:  # noqa: BLE001 — a link lookup must never suppress the text
        log.exception("Could not build console link for session %s", session_id)
        return ""


def _notify_created(rec: Decision) -> None:
    """Notify only on insert, never on replay, answer, or expiry."""
    try:
        from graph.plugins.chat_surface import notify_chat_surfaces

        agent = rec.agent or "Agent"
        lines = [f"{agent} needs a decision: {rec.question}"]
        lines.extend(
            f"- {option['label']}" + (" (suggested)" if option.get("recommended") else "")
            for option in rec.options
        )
        if rec.expires_at:
            action = rec.default_action or "carry on without this step"
            lines.append(f"If nobody answers by {rec.expires_at}, {agent} will {action}")
        lines.append("Open this decision in the console to answer.")
        from graph.home_entries import is_operator_chat

        notify_chat_surfaces(
            "\n".join(lines), _console_link(rec.session_id), kind="question", importance="high",
            notice_id=f"decision-{rec.id}",
            # Home gets a pointer that opens the decision (its ``decision-<id>`` notice id),
            # not the options. A decision raised in an operator chat is already in front of
            # the operator there, so it gets no Home entry.
            source="decision", home_title=lines[0], home_entry=not is_operator_chat(rec.session_id),
        )
    except Exception:  # noqa: BLE001 — delivery must never fail a committed insert
        log.exception("Could not queue notification for decision %s", rec.id)


def _notify_closed(rec: Decision) -> None:
    """Best-effort hub push dismissal after a terminal decision write commits."""
    try:
        from graph.push_transport import active_transport

        transport = active_transport()
        if transport is not None:
            transport.enqueue_close(f"decision-{rec.id}")
    except Exception:  # noqa: BLE001 — delivery must never fail a committed transition
        log.exception("Could not queue notification dismissal for decision %s", rec.id)


class DecisionStore:
    """The durable decisions ledger. One SQLite table; thread-safe via the module lock
    (one process, low contention) plus SQLite's own busy-timeout for cross-process safety.

    ``clock`` is an injectable ``() -> datetime`` (default wall-clock UTC) so tests pin a
    fake clock; ``db_path`` defaults to ``<instance_root>/decisions/decisions.db`` (an
    in-memory or tmp path in tests)."""

    def __init__(self, db_path: str | Path | None = None, *, clock: Callable[[], datetime] | None = None):
        self.path = str(db_path) if db_path else str(_resolve_db_path())
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = _LOCK
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._shared: sqlite3.Connection | None = None
        with self._lock:
            self._init_db()

    def _now(self) -> str:
        return self._clock().isoformat(timespec="seconds")

    def _connect(self) -> sqlite3.Connection:
        # An in-memory db lives only in its connection, so a fresh connect per call would
        # see an empty schema — hold ONE shared connection for ``:memory:`` (tests).
        if self.path == ":memory:":
            if self._shared is None:
                # ``check_same_thread=False``: a route reads the store via ``asyncio.to_thread``
                # (a worker thread), so the one shared in-memory connection must cross threads.
                # The module lock serializes the read-modify-write transitions.
                self._shared = sqlite3.connect(self.path, check_same_thread=False)
                self._shared.row_factory = sqlite3.Row
            return self._shared
        db = sqlite3.connect(self.path)
        # busy_timeout FIRST (the WAL pragma takes a lock) — mirrors inbox/store.py.
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA journal_mode=WAL")
        db.row_factory = sqlite3.Row
        return db

    def _reading(self):
        """Guard for a read. The ``:memory:`` store (tests) shares ONE connection across threads,
        and two reads on it at once raise ``sqlite3.InterfaceError`` — so they take the module
        lock that the writes already hold. A file-backed store opens a fresh connection per call,
        so its reads stay lock-free."""
        return self._lock if self.path == ":memory:" else contextlib.nullcontext()

    def _close(self, db: sqlite3.Connection) -> None:
        if db is not self._shared:
            db.close()

    def _init_db(self) -> None:
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS decisions (
                    id             TEXT PRIMARY KEY,
                    session_id     TEXT NOT NULL,
                    agent          TEXT,
                    question       TEXT NOT NULL,
                    options        TEXT NOT NULL,
                    created_at     TEXT NOT NULL,
                    state          TEXT NOT NULL,
                    answer         TEXT,
                    answered_at    TEXT,
                    expires_at     TEXT,
                    default_option TEXT
                )
                """
            )
            columns = {r[1] for r in db.execute("PRAGMA table_info(decisions)")}
            for column in ("thread_id", "interrupt_id", "context"):
                if column not in columns:
                    db.execute(f"ALTER TABLE decisions ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            for column in ("default_action", "withdraw_reason", "answered_by", "answered_surface", "answer_kind"):
                if column not in columns:
                    db.execute(f"ALTER TABLE decisions ADD COLUMN {column} TEXT")
            if "requires_pick" not in columns:
                db.execute("ALTER TABLE decisions ADD COLUMN requires_pick INTEGER NOT NULL DEFAULT 0")
            if "priority" not in columns:
                db.execute("ALTER TABLE decisions ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'")
            for column in ("reminded_at", "delivered_at"):
                if column not in columns:
                    db.execute(f"ALTER TABLE decisions ADD COLUMN {column} TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS ix_decisions_state ON decisions(state, created_at)")
            db.execute("CREATE INDEX IF NOT EXISTS ix_decisions_session ON decisions(session_id)")
            db.execute("CREATE INDEX IF NOT EXISTS ix_decisions_interrupt ON decisions(thread_id, interrupt_id)")
            db.commit()
        finally:
            self._close(db)

    # ── operations ──────────────────────────────────────────────────────────────

    def create(
        self,
        session_id: str,
        question: str,
        options,
        *,
        agent: str = "",
        thread_id: str = "",
        interrupt_id: str = "",
        context: str = "",
        default_option: str | None = None,
        expires_at: str | None = None,
        expires_in_minutes: int | None = None,
        default_action: str | None = None,
        requires_pick: bool = False,
        priority: str = "normal",
    ) -> Decision:
        """Record a new pending decision. ``options`` is the tool's raw ``list[str | dict]``
        (normalized here). Publishes ``decision.changed`` with ``state="pending"``.

        ``interrupt_id`` names the checkpoint pause the decision was raised on. Leave it
        empty (with a ``thread_id``) to record a decision that has no pause: it is never
        deduplicated against another record and never treated as stranded
        (:func:`is_unpaused_decision`). ``requires_pick`` marks a decision only a listed
        option may answer."""
        session_id = (session_id or "").strip()
        if not session_id:
            raise DecisionError("a decision belongs to a chat — no session id was given")
        question = (question or "").strip()
        if not question:
            raise DecisionError("question is required")
        question = question[:MAX_QUESTION_CHARS]
        opts = normalize_options(options)
        default_option = (str(default_option).strip() or None) if default_option else None
        if expires_in_minutes is not None:
            if expires_in_minutes <= 0:
                raise DecisionError("expires_in_minutes must be positive")
            expires_at = (self._clock() + timedelta(minutes=expires_in_minutes)).isoformat(timespec="seconds")
        # A paused decision's expiry must resume its turn with something, so it needs a
        # default. A no-pause one (thread, no pause id — #5678) may simply lapse: it expires
        # with no answer and starts no turn. A default without an expiry is never valid.
        no_pause = bool((thread_id or "").strip()) and not interrupt_id
        if bool(default_option) and not expires_at or (expires_at and not default_option and not no_pause):
            raise DecisionError("pass both expiry and default_option, or neither")
        if default_action is not None and not expires_at:
            raise DecisionError("default_action requires an expiry")
        if default_option and default_option not in [o["id"] for o in opts]:
            raise DecisionError("default_option must name an option id")
        with self._lock:
            db = self._connect()
            try:
                if interrupt_id:
                    row = db.execute(
                        "SELECT * FROM decisions WHERE thread_id = ? AND interrupt_id = ?",
                        (thread_id, interrupt_id),
                    ).fetchone()
                    if row is not None:
                        return Decision.from_row(row)
                new_id = f"dec-{secrets.token_hex(4)}"
                while db.execute("SELECT 1 FROM decisions WHERE id = ?", (new_id,)).fetchone() is not None:
                    new_id = f"dec-{secrets.token_hex(4)}"
                rec = Decision(
                    id=new_id,
                    thread_id=thread_id,
                    interrupt_id=interrupt_id,
                    context=str(context or "")[:MAX_QUESTION_CHARS],
                    session_id=session_id,
                    agent=(agent or "").strip(),
                    question=question,
                    options=opts,
                    created_at=self._clock().isoformat(),
                    state=STATE_PENDING,
                    expires_at=expires_at,
                    default_option=default_option,
                    default_action=default_action[:MAX_QUESTION_CHARS] if default_action else None,
                    requires_pick=bool(requires_pick),
                    priority=priority,
                )
                db.execute(
                    "INSERT INTO decisions (id, session_id, agent, question, options, created_at, state, "
                    "answer, answered_at, expires_at, default_option) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        rec.id,
                        rec.session_id,
                        rec.agent,
                        rec.question,
                        json.dumps(rec.options),
                        rec.created_at,
                        rec.state,
                        rec.answer,
                        rec.answered_at,
                        rec.expires_at,
                        rec.default_option,
                    ),
                )
                db.execute(
                    "UPDATE decisions SET thread_id = ?, interrupt_id = ?, context = ?, default_action = ?, "
                    "requires_pick = ?, priority = ? WHERE id = ?",
                    (rec.thread_id, rec.interrupt_id, rec.context, rec.default_action, int(rec.requires_pick), rec.priority, rec.id),
                )
                db.commit()
            finally:
                self._close(db)
        _publish("decision.changed", {"id": rec.id, "session_id": rec.session_id, "state": rec.state})
        _notify_created(rec)
        return rec

    def get(self, decision_id: str) -> Decision | None:
        decision_id = (decision_id or "").strip()
        if not decision_id:
            return None
        with self._reading():
            db = self._connect()
            try:
                row = db.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
            finally:
                self._close(db)
        return Decision.from_row(row) if row is not None else None

    def for_interrupt(self, thread_id: str, interrupt_id: str) -> Decision | None:
        """Find the durable handle for one checkpoint interrupt, regardless of state."""
        with self._reading():
            db = self._connect()
            try:
                row = db.execute(
                    "SELECT * FROM decisions WHERE thread_id = ? AND interrupt_id = ?",
                    (thread_id, interrupt_id),
                ).fetchone()
            finally:
                self._close(db)
        return Decision.from_row(row) if row is not None else None

    def list(self, *, state: str | None = None, session_id: str | None = None, limit: int = 200) -> list[Decision]:
        """Pending decisions by priority, then soonest expiry and oldest; history newest first."""
        where = []
        params: list = []
        if state:
            where.append("state = ?")
            params.append(state)
        if session_id:
            where.append("session_id = ?")
            params.append(session_id.strip())
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._reading():
            db = self._connect()
            try:
                rows = db.execute(
                    f"SELECT * FROM decisions{clause} ORDER BY CASE WHEN state = 'pending' THEN 0 ELSE 1 END, "
                    "CASE WHEN state = 'pending' THEN CASE priority "
                    "WHEN 'high' THEN 0 WHEN 'low' THEN 2 ELSE 1 END END, "
                    "CASE WHEN state = 'pending' THEN expires_at IS NULL END, "
                    "CASE WHEN state = 'pending' THEN julianday(expires_at) END, "
                    "CASE WHEN state = 'pending' THEN created_at END, created_at DESC, id DESC LIMIT ?",
                    (*params, max(1, int(limit))),
                ).fetchall()
            finally:
                self._close(db)
        return [Decision.from_row(r) for r in rows]

    def undelivered_answers(self, thread_id: str) -> list[Decision]:
        """Answered no-pause decisions awaiting context delivery on this exact thread."""
        if not thread_id:
            return []
        with self._reading():
            db = self._connect()
            try:
                return [Decision.from_row(row) for row in db.execute(
                    "SELECT * FROM decisions WHERE thread_id = ? AND interrupt_id = '' "
                    "AND state = ? AND delivered_at IS NULL ORDER BY created_at, rowid",
                    (thread_id, STATE_ANSWERED),
                )]
            finally:
                self._close(db)

    def turn_mark(self) -> int:
        """Capture the ledger position at the start of a locked graph pass.

        Decisions are inserted once and closed in place, so the largest rowid
        advances with each new ask, even when the clock repeats or goes backwards.
        """
        with self._reading():
            db = self._connect()
            try:
                return db.execute("SELECT COALESCE(MAX(rowid), 0) FROM decisions").fetchone()[0]
            finally:
                self._close(db)

    def pending_unpaused_after(self, thread_id: str, mark: int) -> list[Decision]:
        """This thread's pending no-pause asks inserted after the mark, in insertion order."""
        if not thread_id:
            return []
        with self._reading():
            db = self._connect()
            try:
                return [Decision.from_row(row) for row in db.execute(
                    "SELECT * FROM decisions WHERE thread_id = ? AND interrupt_id = '' "
                    "AND state = ? AND rowid > ? ORDER BY rowid",
                    (thread_id, STATE_PENDING, mark),
                )]
            finally:
                self._close(db)

    def pending_unpaused_since(self, thread_id: str, started_at: str) -> list[Decision]:
        """Legacy timestamp lookup for callers that have not switched to turn_mark yet."""
        if not thread_id:
            return []
        with self._reading():
            db = self._connect()
            try:
                return [Decision.from_row(row) for row in db.execute(
                    "SELECT * FROM decisions WHERE thread_id = ? AND interrupt_id = '' "
                    "AND state = ? AND created_at >= ? ORDER BY created_at, rowid",
                    (thread_id, STATE_PENDING, started_at),
                )]
            finally:
                self._close(db)

    def pending_unpaused(self, thread_id: str) -> list[Decision]:
        """Every open no-pause decision on this exact thread, oldest first (#5678).

        Pause-id decisions are excluded: the checkpoint's interrupt already holds the turn.
        Queried directly, unbounded, rather than through the inbox :meth:`list`."""
        if not thread_id:
            return []
        with self._reading():
            db = self._connect()
            try:
                return [Decision.from_row(row) for row in db.execute(
                    "SELECT * FROM decisions WHERE thread_id = ? AND interrupt_id = '' "
                    "AND state = ? ORDER BY created_at, rowid",
                    (thread_id, STATE_PENDING),
                )]
            finally:
                self._close(db)

    def open_unpaused_decision(self, thread_id: str) -> Decision | None:
        """The thread's open (pending) no-pause decision — the oldest, if several."""
        records = self.pending_unpaused(thread_id)
        return records[0] if records else None

    def unreminded_unpaused_decision(self, thread_id: str) -> Decision | None:
        """The thread's oldest open no-pause decision the operator was not yet reminded of
        (``reminded_at`` unset); None once every open one carries a reminder stamp."""
        return next((rec for rec in self.pending_unpaused(thread_id) if not rec.reminded_at), None)

    def spend_cap_decision(self, day: str) -> Decision | None:
        """Pending instance pause (even across midnight), or today's durable approval."""
        with self._reading():
            db = self._connect()
            try:
                row = db.execute(
                    "SELECT * FROM decisions WHERE thread_id = '' AND interrupt_id LIKE ? "
                    "AND (state = 'pending' OR (state = 'answered' AND substr(answered_at, 1, 10) = ?)) "
                    "ORDER BY CASE WHEN state = 'pending' THEN 0 ELSE 1 END, created_at DESC LIMIT 1",
                    (SPEND_CAP_PREFIX + "%", day),
                ).fetchone()
                return Decision.from_row(row) if row else None
            finally:
                self._close(db)

    def pending_session_ids(self) -> set[str]:
        """Every session with at least one pending decision — UNBOUNDED, unlike :meth:`list`.

        The retention sweep (``server/maintenance_loops.py``) pins ``job:`` execution
        sessions on this read. ``list``'s default cap would silently drop whatever sorts
        past it — for pending rows that is the newest undated decisions — and an unpinned
        session's checkpoint could then age out while the decision's answer still needs it
        (ADR 0129: no retention policy may drop unresolved work)."""
        with self._reading():
            db = self._connect()
            try:
                rows = db.execute(
                    "SELECT DISTINCT session_id FROM decisions WHERE state = ?", (STATE_PENDING,)
                ).fetchall()
            finally:
                self._close(db)
        return {str(r["session_id"]) for r in rows if r["session_id"]}

    def answer_typed(self, session_id: str, thread_id: str, text: str, *, principal: str | None) -> Decision | None:
        """Atomically match the chat's sole open decision and save a typed operator answer.

        Share the writers' lock so another ask, answer, or cancellation cannot change
        eligibility between matching and closing the record.
        """
        from graph.decision_match import match_decision

        if not session_id:
            return None
        with self._lock:
            match = match_decision(text, self.list(state=STATE_PENDING, session_id=session_id, limit=2),
                                   principal=principal)
            if match is None:
                return None
            rec, answer = match
            if rec.thread_id != thread_id:
                return None
            return self.answer(rec.id, answer, answered_by="operator", answered_surface="chat", answer_kind="text")

    def answer(self, decision_id: str, answer: str, *, answered_by: str = "operator", answered_surface: str = "chat",
               answer_kind: str = "text") -> Decision:
        """Mark a pending decision answered with the operator's choice. Raises
        :class:`DecisionNotFound` for an unknown id and :class:`DecisionClosed` when it is
        no longer pending (answering twice is refused). ``answer_kind`` records whether a
        listed option was picked (``"option"``) or the answer was typed (``"text"``); any
        other value raises :class:`DecisionError`. Publishes ``decision.changed``."""
        if answer_kind not in ANSWER_KINDS:
            raise DecisionError(f"answer_kind must be one of {', '.join(ANSWER_KINDS)}")
        return self._close_record(decision_id, STATE_ANSWERED, answer=answer, answered_by=answered_by,
                                  answered_surface=answered_surface, answer_kind=answer_kind)

    def cancel(self, decision_id: str) -> Decision:
        """Cancel a pending decision (the operator dismissed it, or its turn was abandoned).
        Refused when it is no longer pending. Publishes ``decision.changed``."""
        return self._close_record(decision_id, STATE_CANCELLED)

    def withdraw(self, decision_id: str, reason: str = "") -> Decision:
        return self._close_record(decision_id, STATE_WITHDRAWN, withdraw_reason=reason)

    def expire(self, decision_id: str) -> Decision:
        """Close a due decision as ``expired``, recording its default option as the answer.
        Refused (:class:`DecisionError`) before its deadline, and for a paused decision with
        no default; a no-pause decision without a default expires with no answer."""
        return self._close_record(decision_id, STATE_EXPIRED)

    def reopen(self, decision_id: str) -> Decision:
        """Put an ANSWERED restart-recovery decision back to ``pending`` (ADR 0129 D7
        S7): the answer's action provably did not land — the occurrence it acts on is
        still held — so the card must come back instead of leaving the run
        answered-but-wedged with nothing to act through. Restart-recovery records only
        (an ordinary parked decision's checkpoint interrupt is consumed by its answer;
        re-asking it would fork the turn), and only from ``answered`` — a withdrawn
        card was dismissed on purpose and stays closed. Idempotent on a record already
        pending. Publishes ``decision.changed``."""
        decision_id = (decision_id or "").strip()
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
                if row is None:
                    raise DecisionNotFound(f"no decision {decision_id!r}")
                rec = Decision.from_row(row)
                if not str(rec.interrupt_id or "").startswith(RESTART_RECOVERY_PREFIX):
                    raise DecisionError(f"decision {decision_id} is not a restart-recovery record; it cannot reopen")
                if rec.pending:
                    db.rollback()
                    return rec
                if rec.state != STATE_ANSWERED:
                    raise DecisionClosed(f"decision {decision_id} is {rec.state}; only an answered one reopens")
                rec.state = STATE_PENDING
                rec.answer = None
                rec.answered_at = None
                rec.answered_by = None
                rec.answered_surface = None
                rec.answer_kind = None
                # No answer any more, so no answer can have been delivered.
                rec.delivered_at = None
                db.execute(
                    "UPDATE decisions SET state = ?, answer = NULL, answered_at = NULL, "
                    "answered_by = NULL, answered_surface = NULL, answer_kind = NULL, delivered_at = NULL "
                    "WHERE id = ? AND state = ?",
                    (STATE_PENDING, rec.id, STATE_ANSWERED),
                )
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                self._close(db)
        _publish("decision.changed", {"id": rec.id, "session_id": rec.session_id, "state": rec.state})
        return rec

    def mark_reminded(self, decision_id: str) -> Decision:
        """Stamp ``reminded_at``: the operator was told once that this decision is still
        open (#5678). The first stamp wins, so calling it again changes nothing. Raises
        :class:`DecisionNotFound` for an unknown id. Returns the record as it now stands."""
        return self._stamp(decision_id, "reminded_at")

    def claim_reminder(self, thread_id: str, created_before: int | str) -> Decision | None:
        """Atomically claim the oldest unreminded no-pause ask open before this turn.

        The turn mark includes the last row present at turn start. Legacy timestamp
        callers still use an exclusive cutoff. The claim and stamp share a transaction
        so racing replies cannot both carry the same reminder (#5678 7b).
        """
        if not thread_id:
            return None
        cutoff = ("created_at < ? ORDER BY created_at, rowid" if isinstance(created_before, str)
                  else "rowid <= ? ORDER BY rowid")
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT * FROM decisions WHERE thread_id = ? AND interrupt_id = '' AND state = ? "
                    f"AND reminded_at IS NULL AND {cutoff} LIMIT 1",
                    (thread_id, STATE_PENDING, created_before),
                ).fetchone()
                if row is not None:
                    db.execute("UPDATE decisions SET reminded_at = ? WHERE id = ?", (self._now(), row["id"]))
                    row = db.execute("SELECT * FROM decisions WHERE id = ?", (row["id"],)).fetchone()
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                self._close(db)
        return Decision.from_row(row) if row is not None else None

    def mark_delivered(self, decision_id: str) -> Decision:
        """Stamp ``delivered_at``: the answer reached the agent as a new turn (#5678). The
        first stamp wins, so calling it again changes nothing. Raises
        :class:`DecisionNotFound` for an unknown id. Returns the record as it now stands."""
        return self._stamp(decision_id, "delivered_at")

    def claim_delivery(self, decision_id: str) -> bool:
        """Stamp ``delivered_at`` on a saved answer/default only if nothing stamped it yet (#5678
        2c). Returns whether THIS call made the stamp: the chat driver calls it under the
        session lock before running a delivery turn, so two turns delivering the same saved
        answer can never both reach the agent."""
        decision_id = (decision_id or "").strip()
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                claimed = db.execute(
                    "UPDATE decisions SET delivered_at = ? WHERE id = ? AND delivered_at IS NULL "
                    "AND (state = ? OR (state = ? AND answer IS NOT NULL))",
                    (self._now(), decision_id, STATE_ANSWERED, STATE_EXPIRED),
                ).rowcount == 1
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                self._close(db)
        return claimed

    def _stamp(self, decision_id: str, column: str) -> Decision:
        """Set a nullable timestamp column once. ``column`` is a fixed name from the two
        setters above, never caller input. Not a state change, so nothing is published."""
        decision_id = (decision_id or "").strip()
        with self._lock:
            db = self._connect()
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    f"UPDATE decisions SET {column} = ? WHERE id = ? AND {column} IS NULL",
                    (self._now(), decision_id),
                )
                row = db.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
                if row is None:
                    raise DecisionNotFound(f"no decision {decision_id!r}")
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                self._close(db)
        return Decision.from_row(row)

    def _close_record(self, decision_id: str, state: str, *, answer: str | None = None,
                      answered_by: str | None = None, answered_surface: str | None = None,
                      answer_kind: str | None = None, withdraw_reason: str = "") -> Decision:
        decision_id = (decision_id or "").strip()
        with self._lock:
            db = self._connect()
            try:
                # Reserve the write before reading: the Python lock only protects this
                # process, while other processes may answer or cancel the same record.
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
                if row is None:
                    raise DecisionNotFound(f"no decision {decision_id!r}")
                rec = Decision.from_row(row)
                if not rec.pending:
                    raise DecisionClosed(f"decision {decision_id} is already {rec.state}")
                if is_spend_cap_decision(rec) and state != STATE_ANSWERED:
                    raise DecisionError("Answer the spend-cap decision to resume unattended work.")
                if state == STATE_EXPIRED:
                    # A paused decision only expires by applying its default (its turn must be
                    # resumed with something). A no-pause one (#5678) may also expire with no
                    # default: it closes with no answer and no turn is started.
                    needs_default = not is_unpaused_decision(rec)
                    if (not rec.expires_at or (needs_default and not rec.default_option)
                            or datetime.fromisoformat(rec.expires_at) > self._clock()):
                        raise DecisionError("decision is not due for expiry")
                    answer = rec.default_option
                rec.state = state
                if answer is not None:
                    rec.answer = str(answer)[:MAX_ANSWER_CHARS]
                    rec.answered_at = self._now()
                rec.answered_by = answered_by
                rec.answered_surface = answered_surface
                rec.answer_kind = answer_kind
                rec.withdraw_reason = withdraw_reason[:MAX_ANSWER_CHARS]
                updated = db.execute(
                    "UPDATE decisions SET state = ?, answer = ?, answered_at = ?, answered_by = ?, answered_surface = ?, answer_kind = ?, withdraw_reason = ? WHERE id = ? AND state = ?",
                    (rec.state, rec.answer, rec.answered_at, rec.answered_by, rec.answered_surface, rec.answer_kind, rec.withdraw_reason, rec.id, STATE_PENDING),
                )
                if updated.rowcount != 1:
                    raise DecisionClosed(f"decision {decision_id} is no longer pending")
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                self._close(db)
        _publish("decision.changed", {"id": rec.id, "session_id": rec.session_id, "state": rec.state})
        _notify_closed(rec)
        return rec


#: ``interrupt_id`` marker for a restart-recovery decision (ADR 0129 D7 S7): the Needs-you
#: item raised for an occurrence a restart left ``interrupted_needs_operator``. Such a record
#: has NO checkpoint interrupt — its answer performs Resume / Re-run / Drop on the held
#: occurrence instead of resuming a parked turn — so the marker both routes the answer and
#: keeps the stranded-record reconcile away (``thread_id`` stays empty, which reads unknown).
#: The suffix is the occurrence key as JSON, making creation idempotent per occurrence.
RESTART_RECOVERY_PREFIX = "restart-recovery:"


def restart_recovery_interrupt_id(job_id: str, next_fire: str, created_at: str, task_id: str = "") -> str:
    """The idempotency key + machine payload for one interrupted occurrence's Needs-you item."""
    return RESTART_RECOVERY_PREFIX + json.dumps(
        {"created_at": created_at, "job_id": job_id, "next_fire": next_fire, "task_id": task_id},
        sort_keys=True,
    )


def restart_recovery_ref(rec: Decision) -> dict | None:
    """The occurrence key a restart-recovery decision acts on; ``None`` for ordinary records."""
    raw = str(getattr(rec, "interrupt_id", "") or "")
    if not raw.startswith(RESTART_RECOVERY_PREFIX):
        return None
    try:
        ref = json.loads(raw[len(RESTART_RECOVERY_PREFIX):])
    except ValueError:
        return None
    return ref if isinstance(ref, dict) and ref.get("job_id") else None


def decision_store() -> DecisionStore:
    """The live store: ``STATE.decision_store`` (built once at boot — the instance root
    never changes for the life of a process), else a store over this instance's directory
    (a pre-setup console, a test). Not cached on STATE here: a lazily cached store would pin
    whatever instance root was current then (mirrors ``directives.directive_store``)."""
    from runtime.state import STATE

    store = getattr(STATE, "decision_store", None)
    return store if store is not None else DecisionStore()


def decision_turn_mark() -> int | None:
    """Best-effort turn boundary. A failed read must not look like an empty ledger (0)."""
    try:
        return decision_store().turn_mark()
    except Exception:  # noqa: BLE001 — a ledger failure must not block the turn
        log.warning("Could not read decision turn mark", exc_info=True)
        return None


def turn_decision_payloads(thread_id: str, mark: int | str | None = None, *, started_at: str | None = None) -> list[dict]:
    """Best-effort completed-turn cards, using the same payload as decision pauses."""
    # Accept positional and named timestamps until the graph pass callers migrate.
    if mark is None:
        mark = started_at
    if mark is None:
        return []
    try:
        store = decision_store()
        records = (store.pending_unpaused_since(thread_id, mark) if isinstance(mark, str)
                   else store.pending_unpaused_after(thread_id, mark))
        return [
            {"kind": "decision", "decision_id": rec.id, "question": rec.question,
             "options": rec.options, "context": rec.context,
             "default_option": rec.default_option, "default_action": rec.default_action,
             "expires_at": rec.expires_at, "requires_pick": rec.requires_pick}
            for rec in records
        ]
    except Exception:  # noqa: BLE001 — a ledger read must not fail a finished turn
        log.warning("Could not read completed-turn decisions for %s", thread_id, exc_info=True)
        return []


def push_eligible(notice_id: str) -> bool:
    """Whether a queued phone push for ``notice_id`` should still go out (#5648).

    The push transport asks before each attempt, so a decision answered, withdrawn,
    cancelled or expired while its push waited (a retry, a quiet-hours hold, a restart)
    is dropped instead of sent. Only a ``decision-<id>`` notice this store knows can be
    ineligible: any other notice passes, and so does a decision id with no record here —
    a member's relayed decision carries the member's id, which the hub's store never
    holds. A store read error propagates; the transport defers the row on an exception.
    """
    prefix = "decision-"
    if not notice_id.startswith(prefix):
        return True
    rec = decision_store().get(notice_id[len(prefix):])
    return rec is None or rec.pending


def _env_grace_s(default: float) -> float:
    raw = os.environ.get("PA_DECISION_PUSH_GRACE_S")
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


#: How long a hub decision's first phone push waits when the operator is at that chat
#: (#5669). Test seam: ``PA_DECISION_PUSH_GRACE_S``, read once at import, overrides it when
#: it is a positive finite float; anything else is ignored.
GRACE_S = _env_grace_s(75.0)


def push_delay(notice_id: str) -> float:
    """Seconds to hold the FIRST phone push for ``notice_id`` (#5669): delay, never drop.

    ``GRACE_S`` only when ``notice_id`` is a ``decision-<id>`` this hub's store holds, the
    decision is pending, and a console freshly reports the operator active in its chat
    (``operator_presence.operator_at``). Everything else is 0.0: another notice, a member's
    relayed decision (its id is not in the hub's store), nobody at the chat, or any error
    here (fail open: push at once).

    The transport reads this once, when it writes the push row, and it only moves that
    row's first ``next_at`` later. Presence is never read at send time and never makes a
    row obsolete: ``push_eligible`` alone decides that, from the decision's own state.
    """
    prefix = "decision-"
    try:
        if not notice_id.startswith(prefix):
            return 0.0
        rec = decision_store().get(notice_id[len(prefix):])
        if rec is None or not rec.pending:
            return 0.0
        from graph import operator_presence

        return GRACE_S if operator_presence.operator_at(rec.session_id) else 0.0
    except Exception:
        log.debug("push_delay(%r) failed; pushing at once", notice_id, exc_info=True)
        return 0.0
