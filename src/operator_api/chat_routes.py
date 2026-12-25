"""Chat / goal / health / OpenAI-compat routes.

The non-A2A HTTP chat surface: the operator console's `/api/chat`, session
retirement, goal-mode status/clear, the `/healthz` readiness probe (ADR 0010),
and the OpenAI-compatible `/v1/chat/completions` + `/v1/models` endpoints that
let this agent register as a model in the LiteLLM gateway / OpenWebUI. Extracted
from ``server._main`` (ADR 0023 phase 3) into a ``register_chat_routes(app, ui)``
registrar.

The turn logic lives in ``server.chat`` (``chat``); these handlers are the thin
HTTP layer over it. ``ui`` (the deployment tier) is passed in because
``/healthz`` echoes it, along with the package version and process uptime in seconds.
"""

from __future__ import annotations


import asyncio
import contextlib
import json
import logging
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, field_validator

from a2a_impl import conversation_origin, conversation_policy
from a2a_impl.conversation_policy import (
    CONVERSATION_WINDOW_DAYS as _CONVERSATION_WINDOW_DAYS,
    listed_outside_thread,
)
from a2a_impl.stores import CHAT_TOMBSTONE_TABLE, task_newest_first, task_public_filter, task_read_columns
from infra.paths import package_version
from runtime.session_ids import SessionId, require_session_id, session_id_problem
from runtime.state import STATE

log = logging.getLogger("protoagent.server")
_PROCESS_STARTED_AT = time.monotonic()

# Per-session delete locks (see _api_delete_session). An entry lives only while a delete of
# that session is running or queued, so the map never grows with deleted chats.
_DELETE_LOCKS: dict[str, tuple[asyncio.Lock, int]] = {}


class DirectiveCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: SessionId
    quote: str
    scope: str = ""
    conditions: str = ""


class DirectiveUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: str = ""
    conditions: str = ""


# ADR 0130 S6: the server-held session LIST write surface. The console registers a session
# on its first send, renames/closes it, and migrates its open tabs once; every write publishes
# a change-log event so other devices converge (``server.session_registry``).
class SessionRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str
    title: str | None = None
    created_at: str | None = None


class SessionUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # A rename (``title``) and/or a tab close/reopen (``closed`` true/false). Both optional —
    # a body setting neither is a no-op.
    title: str | None = None
    closed: bool | None = None


class SessionMigrateItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str
    title: str | None = None
    created_at: str | None = None
    # A device-local dismissal (DISMISSED_STORAGE_KEY) being migrated as CLOSED so the dismissal
    # is preserved server-side (ADR 0130 S6, r4), not silently re-opened on other devices.
    closed: bool = False


class SessionMigrateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sessions: list[SessionMigrateItem] = []


class _delete_lock:
    """``async with _delete_lock(sid)`` serializes deletes of one chat session."""

    def __init__(self, session_id: str):
        self.session_id = session_id

    async def __aenter__(self):
        lock, users = _DELETE_LOCKS.get(self.session_id) or (asyncio.Lock(), 0)
        _DELETE_LOCKS[self.session_id] = (lock, users + 1)
        try:
            await lock.acquire()
        except BaseException:  # cancelled while queued (client gone): give the slot back
            self._leave()
            raise

    async def __aexit__(self, *exc):
        _DELETE_LOCKS[self.session_id][0].release()
        self._leave()

    def _leave(self) -> None:
        lock, users = _DELETE_LOCKS[self.session_id]
        if users <= 1:
            _DELETE_LOCKS.pop(self.session_id, None)
        else:
            _DELETE_LOCKS[self.session_id] = (lock, users - 1)


from server import agent_name
from server.agent_init import _retire_thread
from server.chat import (
    _private_partition_store,
    _resolve_thread_id,
    aside_session,
    chat,
    close_chat_session_list,
    compact_session,
    delete_chat_session_list,
    export_session,
    forget_delegate_conversations,
    forget_delegate_conversations_for_session,
    fork_session,
    live_state_fields,
    migrate_chat_session_list,
    note_session_deleted,
    private_steering_enabled,
    read_chat_session_list,
    register_chat_session_list,
    rename_chat_session_list,
    reopen_chat_session_list,
    rewind_session,
    steer_or_start_turn,
    turn_error,
)


# A task producer owns its durable row and may save it again after the operator
# deletes the chat (for example, a detached turn finishing a few seconds later).
# Keep deletion intent beside the task store so discovery remains monotonic even
# across that race and across process restarts. Tombstones are intentionally not
# count-evicted: a paused producer can save arbitrarily late, so count-based eviction
# silently resurrects an explicitly deleted chat. A future collector needs a proven
# liveness/retention bound before it may remove deletion intent.
_chat_tombstone_table_holder: list[Any | None] = [None]


def _chat_tombstone_table():
    table = _chat_tombstone_table_holder[0]
    if table is None:
        from sqlalchemy import Column, DateTime, MetaData, String, Table

        metadata = MetaData()
        table = Table(
            CHAT_TOMBSTONE_TABLE,
            metadata,
            Column("context_id", String(255), primary_key=True),
            Column("deleted_at", DateTime(timezone=True), nullable=False),
        )
        _chat_tombstone_table_holder[0] = table
    return table


async def _ensure_chat_tombstones(conn) -> Any:
    table = _chat_tombstone_table()
    await conn.run_sync(table.metadata.create_all, tables=[table])
    return table


_TERMINAL_TASK_STATE = re.compile(r"completed|failed|canceled|cancelled|rejected", re.IGNORECASE)
_PAUSED_TASK_STATE = re.compile(r"input.required|auth.required", re.IGNORECASE)


def _live_turn(turns: list[dict], holder: str | None) -> dict | None:
    """The turn a reader should treat as LIVE among ``turns`` (creation order), or None
    (#3963).

    1. The task holding the session's thread lock right now (``turn_activity``), when it is
       one of these rows and not over — the ground truth while a turn runs in this process.
    2. Otherwise only the TRAILING run of unfinished rows can be live: turns on a session
       are serialized (a FIFO lock), so a row older than a finished turn is an orphan, never
       the live one. Within that run, the newest PAUSED row is live — a pause releases the
       lock and one pause per context moves to whichever task last parked (#3930) — and
       with none paused, the OLDEST row: a turn is created and marked working before it
       waits for the lock, so the rows after the running one are queued behind it.
    """
    if holder:
        held = next((t for t in turns if t["task_id"] == holder), None)
        if held is not None and held["state"] and not _TERMINAL_TASK_STATE.search(held["state"]):
            return held
    trailing: list[dict] = []
    for turn in reversed(turns):
        if not turn["state"] or _TERMINAL_TASK_STATE.search(turn["state"]):
            break
        trailing.insert(0, turn)
    paused = [t for t in trailing if _PAUSED_TASK_STATE.search(t["state"])]
    if paused:
        return paused[-1]
    return trailing[0] if trailing else None


def _mark_local_live(local_rows: list[dict], a2a_live: dict | None) -> str | None:
    """Stamp ``live`` on each local-turn row and name the live local turn, if any (#4277).

    An A2A task always wins: while one is live, no local turn is. Otherwise the OLDEST
    registered local turn — ``local_rows[0]``, since ``snapshot`` yields them in registration
    order — is the one a reader treats as live: turns on a session serialize on a FIFO lock,
    so the first-registered holds it and the later rows are queued behind it, exactly the
    none-paused rule in ``_live_turn``. (Detached #4277 and any other #4205 non-A2A driver
    alike.)"""
    chosen = local_rows[0] if (a2a_live is None and local_rows) else None
    for row in local_rows:
        row["live"] = row is chosen
    return chosen["id"] if chosen else None


async def _record_chat_tombstone(conn, session_id: str) -> None:
    """Record durable retirement without unsafe age/count eviction."""
    from sqlalchemy import delete, insert

    table = await _ensure_chat_tombstones(conn)
    # Portable upsert: the surrounding engine transaction serializes these two
    # statements on SQLite and keeps the implementation dialect-neutral.
    await conn.execute(delete(table).where(table.c.context_id == session_id))
    await conn.execute(insert(table).values(context_id=session_id, deleted_at=datetime.now(timezone.utc)))


def _newest_turn_ranked(task_model, dialect_name: str, where):
    """One row per task of the contexts ``where`` selects, each carrying its context's
    ``turn_count`` and ``last_updated`` and its ``rn`` — 1 on the context's newest-CREATED
    turn (``task_newest_first``, #3963/#3965).

    The SDK's ``tasks`` table has no ``context_id`` index, so every per-context read is a
    full scan; computing all the summaries in ONE windowed pass keeps a page of N sessions
    at one scan instead of 2·N (#3972)."""
    from sqlalchemy import func, select

    by_context = task_model.context_id
    return (
        select(
            task_model.context_id.label("context_id"),
            task_model.id.label("task_id"),
            task_model.status.label("status"),
            func.count(task_model.id).over(partition_by=by_context).label("turn_count"),
            func.max(task_model.last_updated).over(partition_by=by_context).label("last_updated"),
            func.row_number()
            .over(partition_by=by_context, order_by=task_newest_first(task_model, dialect_name))
            .label("rn"),
        )
        .where(where)
        .subquery("newest_turn")
    )


def _utc_iso(value) -> str | None:
    """A stored ``last_updated`` as zoned ISO-8601 UTC (``...+00:00``), or ``None`` (#4145).

    The A2A task store writes ``last_updated`` as a NAIVE UTC datetime, and a zoneless
    ISO string is parsed as LOCAL time by every browser (``Date.parse``), so an operator
    at UTC-7 saw a chat stamped seven hours early. Naive values are UTC by that contract;
    an aware one is converted. Every session/turn timestamp on the chat routes goes
    through here so they all agree."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _status_state(status) -> str | None:
    return ((status or {}).get("state") or None) if isinstance(status, dict) else None


# The stored spellings of a turn parked on the operator: A2A 1.0's, and 0.3's for a row
# an older store wrote.
_PARKED_STORED_STATES = (
    "TASK_STATE_INPUT_REQUIRED",
    "TASK_STATE_AUTH_REQUIRED",
    "input-required",
    "auth-required",
)


async def _parked_sessions(engine, limit: int) -> list[dict]:
    """Up to ``limit`` console chat sessions whose NEWEST turn is parked on the operator,
    newest parked first (#3957).

    A context holding a parked row is only a candidate: a pause moved to a newer task, or
    an orphan a later turn ran past, leaves the context's newest turn elsewhere — so each
    candidate is confirmed off its newest-created turn, the way ``session_summary`` reads
    ``last_state``. Candidates are bounded (``4 × limit``), so a store full of stale
    parked rows cannot turn one index read into an unbounded scan."""
    from sqlalchemy import exists, func, select

    from a2a.server.tasks.database_task_store import TaskModel

    state = TaskModel.status["state"].as_string()
    async with engine.begin() as conn:
        tombstones = await _ensure_chat_tombstones(conn)
        candidates = (
            select(TaskModel.context_id, func.max(TaskModel.last_updated).label("parked_at"))
            .where(TaskModel.context_id.like("chat-%")).where(await task_public_filter(conn))
            .where(state.in_(_PARKED_STORED_STATES))
            .where(~exists(select(1).where(tombstones.c.context_id == TaskModel.context_id)))
            .group_by(TaskModel.context_id)
            .order_by(func.max(TaskModel.last_updated).desc().nulls_last(), TaskModel.context_id.desc())
            .limit(limit * 4)
            .cte("parked_candidates")
        )
        # Each candidate is confirmed off its newest-created turn in the SAME statement
        # (#3972): one windowed pass over the candidates' rows, not 2 scans per candidate.
        newest = _newest_turn_ranked(
            TaskModel, conn.dialect.name, TaskModel.context_id.in_(select(candidates.c.context_id)) & await task_public_filter(conn)
        )
        rows = (
            await conn.execute(
                select(newest.c.context_id, newest.c.status, newest.c.turn_count, newest.c.last_updated)
                .join(candidates, candidates.c.context_id == newest.c.context_id)
                .where(newest.c.rn == 1)
                .order_by(candidates.c.parked_at.desc().nulls_last(), candidates.c.context_id.desc())
            )
        ).fetchall()
    out: list[dict] = []
    for row in rows:
        last_state = _status_state(row.status)
        if not last_state or not _PAUSED_TASK_STATE.search(last_state):
            continue
        out.append(
            {
                "session_id": row.context_id,
                "last_updated": _utc_iso(row.last_updated),
                "turn_count": int(row.turn_count or 0),
                "last_state": last_state,
            }
        )
        if len(out) >= limit:
            break
    return out


def _read_context(request: Request):
    from a2a.server.context import ServerCallContext

    return ServerCallContext(state={"principal_kind": getattr(request.state, "principal_kind", "open/unknown")})


async def _hidden_session(session_id: str, context) -> bool:
    """Unpartitioned session state cannot be disclosed when it contains private turns."""
    from a2a_impl.auth import is_human_operator
    from a2a_impl.stores import HUMAN_OPERATOR_OWNER
    from a2a.server.tasks.database_task_store import TaskModel
    from sqlalchemy import select

    if is_human_operator(context.state.get("principal_kind")):
        return False
    from graph.private_sessions import is_marked

    if is_marked(session_id):
        return True
    engine = getattr(STATE, "a2a_task_engine", None)
    if engine is None:
        return False
    try:
        async with engine.connect() as conn:
            return (await conn.execute(select(TaskModel.id).where(
                TaskModel.context_id == session_id, TaskModel.owner == HUMAN_OPERATOR_OWNER
            ).limit(1))).first() is not None
    except Exception:
        raise HTTPException(status_code=503, detail="Session read unavailable.") from None


async def _hidden_session_ids(context) -> frozenset[str]:
    """Durably private session ids in one read for listings that span sessions.

    Listings also check session markers, which remain authoritative without an engine.
    Nothing for a human operator; 503 when an existing store cannot be read.
    """
    from a2a_impl.auth import is_human_operator
    from a2a_impl.stores import HUMAN_OPERATOR_OWNER
    from a2a.server.tasks.database_task_store import TaskModel
    from sqlalchemy import select

    if is_human_operator(context.state.get("principal_kind")):
        return frozenset()
    engine = getattr(STATE, "a2a_task_engine", None)
    if engine is None:
        return frozenset()
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(
                select(TaskModel.context_id).where(TaskModel.owner == HUMAN_OPERATOR_OWNER).distinct()
            )
            return frozenset(str(row[0]) for row in rows if row[0])
    except Exception:
        raise HTTPException(status_code=503, detail="Session read unavailable.") from None


async def _guard_session_read(session_id: str, request: Request):
    if await _hidden_session(session_id, _read_context(request)):
        raise HTTPException(status_code=403, detail="Session read unavailable.")


async def session_summary(session_id: str, *, context=None) -> dict | None:
    """``{session_id, active, turn_count, last_updated, last_state, status, live_task_id,
    last_change_seq, updated_at}`` for one chat session, or ``None`` when the server has
    never seen it (no stored turn, none running) or it was deleted (tombstoned).

    ``active`` is the per-session busy signal (``runtime.turn_activity``, fed by the turn
    bracket in ``server.chat``): true while a turn is running on the session from ANY
    surface — console stream, A2A, ``/api/chat``. The Zed shim polls it before sending so
    it never interleaves a prompt with the operator's console turn. ``status`` /
    ``live_task_id`` / ``last_change_seq`` / ``updated_at`` are the ADR 0130 D1
    server-held state (``server.session_state``), derived from the same newest-turn read
    plus the turn lock. Without a task store (a headless test app) existence can't be
    checked, so the session is reported as known with ``turn_count: None``."""
    from runtime import turn_activity

    active = turn_activity.is_active(session_id)
    base = {
        "session_id": session_id,
        "active": active,
        "turn_count": None,
        "last_updated": None,
        "last_state": None,
        **live_state_fields(session_id),
    }
    engine = getattr(STATE, "a2a_task_engine", None)
    if engine is None:
        return base
    from sqlalchemy import select

    async with engine.begin() as conn:
        tombstones = await _ensure_chat_tombstones(conn)
        if (await conn.execute(select(tombstones.c.context_id).where(tombstones.c.context_id == session_id))).first():
            return None
        from a2a.server.tasks.database_task_store import TaskModel

        newest = _newest_turn_ranked(TaskModel, conn.dialect.name, (TaskModel.context_id == session_id) & await task_public_filter(conn, context=context))
        row = (
            await conn.execute(
                select(newest.c.turn_count, newest.c.last_updated, newest.c.status, newest.c.task_id).where(
                    newest.c.rn == 1
                )
            )
        ).first()
    count = int(row.turn_count or 0) if row else 0
    last = row.last_updated if row else None
    last_state = _status_state(row.status) if row else None
    if not count and not active:
        return None
    return {
        **base,
        "turn_count": count,
        "last_updated": _utc_iso(last),
        "last_state": last_state,
        **live_state_fields(
            session_id, newest_state=last_state, newest_task_id=(row.task_id if row else None), newest_updated=last
        ),
    }


# ── Other conversations list (docs/design/other-conversations.md, slice S2) ─────
# The Conversations tab lists the A2A threads this agent had with someone OTHER than the operator's
# own console chats, read-only. Everything here is DISPLAY-ONLY — never an authorization input.

_CONVERSATION_EXCLUDE_PREFIXES = conversation_policy.CONVERSATION_EXCLUDE_PREFIXES
#: Sessions the server mints for an API caller (``_mint_session_id`` / ``_v1_session_id``). With no
#: stored origin they read as "From the API" rather than the generic "From another agent" (§4.2).
_API_SESSION_PREFIXES = ("api-", "openai-compat-")
_CONVERSATION_LIMIT_CAP = 50

_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")  # [text](url) -> text
_MD_LEADING = re.compile(r"^\s*(?:[>#*+\-]|\d+[.)])+\s*")  # heading / quote / list markers
_MD_MARKS = re.compile(r"[*_`~]+")  # emphasis / inline-code marks


def _clip_one_line(text: object, limit: int) -> str:
    """Whitespace collapsed to single spaces and clipped to ``limit`` with an ellipsis — the
    one-line shape ``conversation_origin._one_line`` gives a STORED title, mirrored here so a title
    DERIVED from the first message reads the same."""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _strip_markdown(line: str) -> str:
    """One line with its common Markdown shed (spec §4.4): link text kept, leading
    heading/quote/list markers and emphasis/inline-code marks removed. Deliberately light — a title
    is a label, not a render."""
    line = _MD_LINK.sub(r"\1", line)
    line = _MD_LEADING.sub("", line)
    return _MD_MARKS.sub("", line)


def _first_user_line(history) -> str:
    """The first line of a thread's first USER message, Markdown-stripped and clipped to 80 — the
    second title fallback (spec §4.4). ``""`` when the stored history carries no user text. The SDK
    serialises the stored role as ``ROLE_USER`` (``MessageToDict``); the lowercase spelling is
    accepted defensively."""
    for msg in history or []:
        if not isinstance(msg, dict) or str(msg.get("role") or "") not in ("ROLE_USER", "user"):
            continue
        text = "".join(
            part.get("text") or ""
            for part in (msg.get("parts") or [])
            if isinstance(part, dict) and part.get("text")
        )
        if text.strip():
            return _clip_one_line(_strip_markdown(text.splitlines()[0]), 80)
    return ""


def _is_private_history(history) -> bool:
    """True when a stored turn's history carries an incognito or hidden message — the per-message
    privacy stamp the executor keeps (``a2a_impl.executor._TRANSCRIPT_METADATA_KEYS``). Read off a
    thread's OPENING turn: a conversation STARTED private is never listed (spec §2 decision 1),
    while a mid-thread hidden resume on an otherwise normal thread is not a reason to hide it."""
    for msg in history or []:
        md = msg.get("metadata") if isinstance(msg, dict) else None
        if isinstance(md, dict) and (md.get("incognito") or md.get("hidden")):
            return True
    return False


def _origin_fields_of(task_metadata) -> dict[str, str]:
    """The display-only origin dict slice S1 stored on a thread's opening turn
    (``conversation_origin.METADATA_KEY``), kept to its non-empty string fields exactly as
    ``conversation_origin.read_origin`` keeps them. ``{}`` when the turn stored none."""
    origin = task_metadata.get(conversation_origin.METADATA_KEY) if isinstance(task_metadata, dict) else None
    if not isinstance(origin, dict):
        return {}
    return {k: v for k, v in origin.items() if isinstance(v, str) and v}


def _origin_row_fields(origin: dict) -> dict[str, str]:
    """The display-only caller fields a conversation row carries (spec §8): ``caller``,
    ``caller_kind`` (only the two recognised kinds) and ``on_behalf_of``, each present ONLY when the
    thread's opening turn stored it. Display-only — NEVER an authorization input (the transport
    settled who may call before the turn ran); an absent field, and an unrecognised ``caller_kind``,
    is OMITTED rather than emitted as a null string, exactly as ``conversation_origin.origin_fields``
    drops them at write time."""
    out: dict[str, str] = {}
    caller = origin.get("caller")
    if caller:
        out["caller"] = caller
    kind = origin.get("caller_kind")
    if kind in conversation_origin.KINDS:
        out["caller_kind"] = kind
    on_behalf_of = origin.get("on_behalf_of")
    if on_behalf_of:
        out["on_behalf_of"] = on_behalf_of
    return out


def _conversation_group(origin: dict) -> str:
    """``for_you`` when a PERSON started the thread or an agent acted on a person's behalf
    (``caller_kind == "person"`` or ``on_behalf_of`` set); ``automated`` otherwise, including a
    thread with no stored metadata (spec §4.1). The server never guesses a person."""
    if origin.get("caller_kind") == "person" or origin.get("on_behalf_of"):
        return "for_you"
    return "automated"


def _origin_label(origin: dict, session_id: str) -> str:
    """The muted one-line origin copy (spec §4.2). ``caller`` + ``on_behalf_of`` → "From Claude Code
    for Josh"; an agent caller → "Delegation from protoEngineer" (``delegate_to`` is the sole sender
    that stamps ``caller_kind: agent``, slice S1); a bare caller → "From Claude Code"; an API-minted
    session with no metadata → "From the API"; nothing stored → "From another agent"."""
    caller = origin.get("caller")
    on_behalf_of = origin.get("on_behalf_of")
    if caller and on_behalf_of:
        return f"From {caller} for {on_behalf_of}"
    if caller and origin.get("caller_kind") == "agent":
        return f"Delegation from {caller}"
    if caller:
        return f"From {caller}"
    if session_id.startswith(_API_SESSION_PREFIXES):
        return "From the API"
    return "From another agent"


def _conversation_rank(active: bool, last_state: str | None) -> int:
    """The within-group sort bucket (spec §4.3): 0 needs you (parked on an answer), 1 running (a
    turn in flight — live or a stored non-terminal state), 2 everything else. Newest
    ``last_updated`` breaks ties within a bucket."""
    if last_state and _PAUSED_TASK_STATE.search(last_state):
        return 0
    if active or (last_state and not _TERMINAL_TASK_STATE.search(last_state)):
        return 1
    return 2


def _oldest_turn_ranked(task_model, dialect_name: str, where):
    """One row per task of the contexts ``where`` selects, with its context's OLDEST-created turn at
    ``rn == 1`` — the reverse of ``_newest_turn_ranked``'s ordering (``conversation_origin.read_origin``
    uses the same oldest-first rule). The opening turn is where slice S1 stored the thread's origin
    and the operator's first message."""
    from sqlalchemy import func, literal_column, select

    if dialect_name == "sqlite":
        order: tuple = (literal_column(f"{task_model.__tablename__}.rowid").asc(),)
    else:
        order = (task_model.last_updated.asc().nulls_first(), task_model.id.asc())
    return (
        select(
            task_model.context_id.label("context_id"),
            task_model.task_metadata.label("origin_meta"),
            task_model.history.label("history"),
            func.row_number().over(partition_by=task_model.context_id, order_by=order).label("rn"),
        )
        .where(where)
        .subquery("oldest_turn")
    )


def _parse_before_cursor(before: str | None):
    """A ``before`` paging cursor as a NAIVE UTC datetime, to compare against the store's naive-UTC
    ``last_updated`` (#4145), or ``None`` for the default 7-day window. An unparseable cursor
    degrades to the default window rather than erroring the read."""
    if not before:
        return None
    try:
        cursor = datetime.fromisoformat(before)
    except ValueError:
        return None
    if cursor.tzinfo is not None:
        cursor = cursor.astimezone(timezone.utc).replace(tzinfo=None)
    return cursor


async def _conversation_index(engine, *, before, cutoff, pool_cap: int):
    """Per non-excluded, non-tombstoned context: its newest-turn summary (task_id, status,
    turn_count, ``last_updated``) and its opening turn's stored origin + history, newest activity
    first and bounded to ``pool_cap``. Two windowed passes, one scan each (#3972): the contexts in
    the window, then their opening turns."""
    from sqlalchemy import exists, select

    from a2a.server.tasks.database_task_store import TaskModel

    async with engine.begin() as conn:
        tombstones = await _ensure_chat_tombstones(conn)
        where = ~exists(select(1).where(tombstones.c.context_id == TaskModel.context_id))
        where = where & listed_outside_thread(TaskModel.context_id) & await task_public_filter(conn)
        newest = _newest_turn_ranked(TaskModel, conn.dialect.name, where)
        summary_q = select(
            newest.c.context_id, newest.c.task_id, newest.c.status, newest.c.turn_count, newest.c.last_updated
        ).where(newest.c.rn == 1)
        if before is not None:
            # Paging older than the cursor (spec §4.3 "Show older"); no 7-day floor applies.
            summary_q = summary_q.where(newest.c.last_updated < before)
        elif cutoff is not None:
            summary_q = summary_q.where(newest.c.last_updated >= cutoff)
        summaries = (
            await conn.execute(
                summary_q.order_by(
                    newest.c.last_updated.desc().nulls_last(), newest.c.context_id.desc()
                ).limit(pool_cap)
            )
        ).fetchall()
        context_ids = [row.context_id for row in summaries]
        openings: dict = {}
        if context_ids:
            oldest = _oldest_turn_ranked(TaskModel, conn.dialect.name, TaskModel.context_id.in_(context_ids) & await task_public_filter(conn))
            for row in (
                await conn.execute(
                    select(oldest.c.context_id, oldest.c.origin_meta, oldest.c.history).where(oldest.c.rn == 1)
                )
            ).fetchall():
                openings[row.context_id] = row
    return summaries, openings


async def _session_started_incognito(session_id: str) -> bool:
    """True when this chat was OPENED incognito (ADR 0069 D3b) — read from the per-message
    ``incognito`` stamp the executor keeps on its stored turns (``_TRANSCRIPT_METADATA_KEYS``),
    off the OPENING turn, the same oldest-first signal ``_is_private_history`` and the
    conversations index read to keep a private thread unlisted. Scoped to ``incognito`` alone
    (not the sibling ``hidden`` mark, which also tags internal/system threads): only an incognito
    chat forces the forget (ADR 0132 D5). A thread merely resumed incognito mid-way is not one
    started that way, so it does not qualify.

    Best-effort and read-only: no task engine, no stored turn, or a failed read defaults to
    False (honour the request), exactly like the other opportunistic task-store reads here."""
    engine = getattr(STATE, "a2a_task_engine", None)
    if engine is None:
        return False
    try:
        from sqlalchemy import select

        from a2a.server.tasks.database_task_store import TaskModel

        async with engine.begin() as conn:
            oldest = _oldest_turn_ranked(TaskModel, conn.dialect.name, (TaskModel.context_id == session_id) & await task_public_filter(conn))
            row = (await conn.execute(select(oldest.c.history).where(oldest.c.rn == 1))).first()
    except Exception as exc:  # noqa: BLE001 — detection is opportunistic, like the session index
        log.warning("[chat] incognito detection failed for %s: %s", session_id, exc)
        return False
    if row is None:
        return False
    for msg in row.history or []:
        md = msg.get("metadata") if isinstance(msg, dict) else None
        if isinstance(md, dict) and md.get("incognito"):
            return True
    return False


class ChatRequest(BaseModel):
    # Omitted/blank session_id → a unique per-call id is minted (ADR 0069 D4).
    # The old literal "api-default" pooled every anonymous caller into ONE
    # checkpointer thread and ONE session-memory file.
    message: str
    interpret: bool = False  # read-only system work within the current chat
    session_id: str = ""
    model: str | None = None  # per-tab model override; None → configured default
    # Incognito thread (ADR 0069 D3b): no session-memory persistence and no
    # memory injection for this turn. Additive, default False — existing
    # callers are unaffected.
    incognito: bool = False
    # This message answers a pending HITL form/question/approval (#1560): resume
    # the parked interrupt instead of running a fresh turn. Set by the console's
    # desktop /api/chat fallback — the streaming path carries the same flag as
    # A2A message metadata (`hitl_resume`). Additive, default False.
    hitl_resume: bool = False
    # Submit-then-poll (#4277): run the turn as a background task and answer 202 at once
    # with its ``turn_id``. The turn survives the client disconnecting (operator Stop still
    # cancels it) and is polled via ``GET …/turns/{turn_id}``. Additive, default False — the
    # console's normal call keeps its #4205 cancel-on-disconnect behaviour.
    detach: bool = False

    @field_validator("session_id")
    @classmethod
    def _check_session_id(cls, value: str) -> str:
        # Blank (after strip) still means "mint one" in the route; anything else must
        # pass the same shape rule every other chat entry point applies.
        value = value.strip()
        return require_session_id(value) if value else value


_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def _mint_session_id() -> str:
    """Unique per-call session id — ``api-<epoch-ms>-<6 base36>``, mirroring the
    console's ``chat-<ts>-<rand>`` shape (apps/web chat-store ``id()``)."""
    rand = "".join(secrets.choice(_B36) for _ in range(6))
    return f"api-{int(time.time() * 1000)}-{rand}"


def _split_openai_content(content) -> tuple[str, list[tuple[str, str]]]:
    """OpenAI ``message.content`` → ``(text, [(media_type, url)])`` (#1943).

    OpenAI multimodal messages carry ``content`` as a list of typed parts
    (``{"type": "text"}`` / ``{"type": "image_url"}``); assuming a plain string
    made ``/v1`` reject any image-attaching client with a ``.strip()`` crash.
    Text parts join with newlines; image parts keep the URL as-is (``data:`` or
    remote — both are what the turn layer forwards to a vision model). The
    media_type is parsed off a ``data:`` URI and empty otherwise, matching the
    ``[(media_type, uri)]`` shape of ``a2a_impl``'s ``_extract_image_parts``.
    """
    if isinstance(content, str):
        return content, []
    texts: list[str] = []
    images: list[tuple[str, str]] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            texts.append(str(part.get("text", "")))
        elif kind == "image_url":
            url = (part.get("image_url") or {}).get("url", "")
            if isinstance(url, str) and url:
                mt = ""
                if url.startswith("data:"):
                    mt = url[5:].split(";", 1)[0].split(",", 1)[0]
                images.append((mt, url))
    return "\n".join(texts), images


def _coerce_attachment_images(raw) -> list[tuple[str, str]] | None:
    """A request body's ``images`` → the ``[(media_type, uri)]`` shape the turn layer
    takes, or ``None`` when there is nothing usable.

    Mirrors the shape ``_split_openai_content`` produces. Defensive on purpose: a steer
    (and any other) body arrives as raw JSON, so a non-list value or a malformed entry
    (a bare string, a dict, a wrong-length pair) is dropped rather than allowed to 500 at
    the media bridge or, worse, ride through as a bogus ``image_url`` block the provider
    rejects mid-turn. The URI itself is not vetted here — ``data:`` persistence and the
    vision gate handle ``data:`` vs remote as they always have."""
    if not isinstance(raw, list):
        return None
    out: list[tuple[str, str]] = []
    for part in raw:
        if isinstance(part, (list, tuple)) and len(part) == 2 and all(isinstance(x, str) for x in part):
            out.append((part[0], part[1]))
    return out or None


def _coerce_turn_settings(body: dict | None) -> dict | None:
    """A steer/interjection body's per-message turn settings — the same three keys a
    normal console send stamps on its A2A message metadata (``model`` /
    ``reasoning_effort`` / ``bypass_permissions``) — or ``None`` when the caller sent
    none (an older client). Only these keys pass: the value rides a loopback A2A send
    when the message starts a fresh turn (bd-0ad5v), and arbitrary metadata must not."""
    settings: dict = {}
    for key in ("model", "reasoning_effort"):
        value = str((body or {}).get(key) or "").strip()
        if value:
            settings[key] = value
    if (body or {}).get("bypass_permissions"):
        settings["bypass_permissions"] = True
    return settings or None


def _has_unresolved_tool_calls(msg) -> bool:
    """True when ``msg`` is an ``AIMessage`` still carrying ``tool_calls`` — the
    model requested tools but no tool ever answered, i.e. the turn was cut off
    between the request and the tool node running. Both real captures in #2234
    end in exactly this shape: a narration-bearing ``AIMessage`` with unresolved
    ``tool_calls`` as the thread's last checkpointed message."""
    from langchain_core.messages import AIMessage

    return isinstance(msg, AIMessage) and bool(getattr(msg, "tool_calls", None))


#: Caller-supplied session keys are pinned to this alphabet. A session id reaches
#: filesystem paths (``graph/middleware/memory.py`` still resolves a LEGACY raw-name read
#: path beside the encoded one), so an unsanitized `../` from a /v1 caller would escape
#: the memory dir. Sanitizing at the boundary closes that for this surface regardless of
#: what any downstream consumer does with the value.
_V1_KEY_OK = re.compile(r"[^A-Za-z0-9._-]")
_V1_KEY_MAX = 96


def _v1_session_id(req: dict, request=None) -> str:
    """The session this ``/v1`` turn continues (#2119).

    Every request used to mint ``openai-compat-<unix seconds>``, so a multi-turn
    workflow — plan, review, execute, the LE archetype's core loop — was amnesiac: turn 2
    re-scouted everything turn 1 had already read, and the caller had to paste turn 1's
    output back in to make progress. (The second-resolution clock was also a latent
    *collision*: two unrelated callers landing in the same second silently shared one
    session.)

    A caller can now pin the session, in precedence order:

    1. ``session_id`` in the body — explicit intent, and what an OpenAI client passes
       through ``extra_body``.
    2. ``X-Session-Id`` header — for clients that can't reach the body schema.
    3. ``user`` — the OpenAI-standard field, honoured as the issue proposed.

    With none of them the behaviour is unchanged in spirit but no longer collides: a
    fresh, unique session per request. Continuity is opt-in, so an existing stateless
    caller sees exactly what it saw before.
    """
    body = req or {}
    header = (request.headers.get("X-Session-Id") or "").strip() if request is not None else ""
    raw = str(body.get("session_id") or "").strip() or header or str(body.get("user") or "").strip()
    if not raw:
        # uuid4, not the wall clock: unique per request AND collision-free.
        return f"openai-compat-{uuid.uuid4().hex}"
    # Strip separators first, then collapse any run of dots. Dots are allowed (a `user`
    # is plausibly "first.last") but `..` never needs to survive into something that
    # becomes a path component — belt-and-braces, since removing `/` already defangs it.
    safe = re.sub(r"\.{2,}", "_", _V1_KEY_OK.sub("_", raw))
    return f"openai-compat-{safe[:_V1_KEY_MAX]}"


async def _run_v1_turn(prompt: str, session_id: str, **kw):
    """Run one ``/v1`` turn with **defined** disconnect semantics (#2119): the turn is
    NOT cancelled when the HTTP client goes away.

    Previously this was simply undefined from the outside — a client-side read timeout
    left the caller unable to tell whether the work had been abandoned or was still
    running, and in the reported case a 15-minute turn's entire result was unreachable.

    Run-to-completion is the right default for an agent turn: the expensive part is the
    tool work, it is already checkpointed against the session, and killing it at the
    transport layer throws that away for a reason (a client's socket) that has nothing to
    do with whether the work is still wanted. Paired with a pinned ``session_id``, a
    caller that timed out reconnects to the SAME session and finds the finished work in
    context instead of re-running it.

    The turn is shielded rather than fire-and-forget: if the client is still there it
    still awaits normally. The done-callback exists to retrieve the exception from an
    orphaned turn — without it a failure after the caller left surfaces as a bare
    "exception was never retrieved" at GC time, with no session context attached.
    """
    turn = asyncio.ensure_future(chat(prompt, session_id, **kw))

    def _drain(fut: asyncio.Future) -> None:
        if fut.cancelled():
            return
        exc = fut.exception()
        if exc is not None:
            log.warning("[v1] turn for session %s failed after the client left: %r", session_id, exc)

    turn.add_done_callback(_drain)
    return await asyncio.shield(turn)


def _v1_attachments(files: list[dict]) -> list[dict]:
    """The ``attachments`` extension field on a ``/v1`` message (#4252): ``[{url, mime_type,
    name}]``. OpenAI clients ignore an unknown key; one that knows it gets the files typed."""
    return [{"url": f["url"], "mime_type": f.get("mime") or "", "name": f.get("name") or ""} for f in files]


def _media_file_name(url: str) -> str:
    """The store filename an absolute ``…/media/<file>?…`` link names (``""`` if none)."""
    path = str(url or "").split("?", 1)[0]
    _, sep, name = path.rpartition("/media/")
    return name if sep else ""


def _v1_deliverable(content: str, files: list[dict]) -> str:
    """A ``/v1`` answer with every signed ``/media/…`` link made absolute (a ``/v1`` client has
    no origin to resolve a server-relative one against) and a link line per attached file the
    text doesn't already carry (#4252)."""
    from infra import media as _media

    # Text links to an attached file name the attachment's own (expiring) link, so the content
    # and the `attachments` field agree; other signed links get the remote-link lifetime too.
    links = {_media_file_name(f["url"]): f["url"] for f in files if f.get("url")}
    content = _media.absolutize_media_links(content or "", links=links)
    missing = [f for f in files if f.get("url") and f["url"] not in content]
    if missing:
        links = "\n".join(f"- [{f.get('name') or 'file'}]({f['url']})" for f in missing)
        content = f"{content}\n\n{links}" if content else links
    return content


def _v1_invalid_request(message: str, *, param: str | None = None) -> JSONResponse:
    """A 400 in OpenAI's error envelope for a request the endpoint can't run (#3929).

    Same ``{"error": {message, type, param, code}}`` shape as :func:`_v1_error_response`,
    so an OpenAI SDK raises its ``BadRequestError`` instead of reading a 200."""
    return JSONResponse(
        {"error": {"message": message, "type": "invalid_request_error", "param": param, "code": None}},
        status_code=400,
    )


async def _run_disconnectable_chat(request: Request, call):
    """The interactive REST fallback stops when its client leaves (#4205).

    /v1 deliberately uses _run_v1_turn instead: its documented run-to-completion
    contract survives disconnect, while the registered turn remains cancelable.
    """
    turn = asyncio.create_task(call)

    async def disconnected():
        while True:
            if (await request.receive())["type"] == "http.disconnect":
                return

    watcher = asyncio.create_task(disconnected())
    try:
        done, _ = await asyncio.wait({turn, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if turn in done:
            return await turn
        raise asyncio.CancelledError("chat client disconnected")
    finally:
        watcher.cancel()
        if not turn.done() and not turn.cancelling():
            turn.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
        # Stop or disconnect already initiated cancellation. Keep ownership of
        # cleanup without forwarding later ASGI cancellations into the driver.
        # A pending turn here means the try block is already raising cancellation.
        while not turn.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(turn)
        with contextlib.suppress(asyncio.CancelledError):
            turn.result()


def _turn_error_status(err: dict) -> tuple[int, dict[str, str] | None]:
    """The HTTP status (and headers) for a failed turn's ``turn_error`` dict — the one
    policy ``/v1`` and ``POST /api/chat`` share (#3973). See ``_v1_error_response`` for
    why each failure gets the status it does."""
    upstream = err.get("upstream_status")
    if upstream == 429:
        status = 429
    elif isinstance(upstream, int) or err.get("upstream_unreachable") or err.get("upstream_stream_closed"):
        # A provider that closed the stream mid-turn (reconnects exhausted) is the hop
        # behind us failing — most likely rate limiting — not our own fault (#3973).
        status = 502
    elif err.get("model_unavailable"):
        # The turn's model pick names a known connection that could not be set up right
        # now (#3957) — a sign-in refresh that failed, say. Retryable, not the caller's fault.
        status = 503
    elif err.get("type") == "turn_cancelled":
        status = 409
    elif err.get("type") == "invalid_request_error":
        # Our own refusal of the request as sent — e.g. a `model` naming a connection this
        # agent doesn't have (#3957). No hop failed; the caller's input did.
        status = 400
    else:
        status = 500
    # A transient model-pick failure says when to come back (#3957).
    headers = {"Retry-After": str(err["retry_after"])} if status in (429, 503) and err.get("retry_after") else None
    return status, headers


def _rate_limit_fields(err: dict) -> dict:
    """The additive cooldown fields shared by both HTTP error envelopes."""
    return {
        key: err[key] for key in ("retry_after", "retry_at", "quota_exhausted", "provider_rate_limited") if key in err
    }


def _api_chat_error(
    err: dict, session_id: str, exc: BaseException | None = None, *, raised: bool = False
) -> HTTPException:
    """``POST /api/chat``'s answer to a failed turn (#3973) — the ``/v1`` status policy
    (``_turn_error_status``: 429 mirrored, other upstream failures / an unreachable
    gateway / a provider-closed stream 502, an unavailable model 503, a refused request
    400), in this surface's ``{"detail": {code, message, upstream_status, session_id,
    error_id}}`` shape.

    The message is the turn's own for an IN-BAND failure — the driver already wrote it as
    user-facing text (``server.chat._fail_turn``) and stored it in the transcript, and
    ``/v1`` shows it too. Only when ``chat()`` itself RAISED (``raised=True``) and the
    failure is our own (500) is the exception text replaced by a generic message: that
    text never went through the driver's classifier. Either way the server log carries the
    ``error_id`` beside the real message, so a client report joins up with the log."""
    status, headers = _turn_error_status(err)
    message = err.get("message") or "the turn failed"
    error_id = uuid.uuid4().hex[:8]
    log.log(
        logging.ERROR if status == 500 else logging.WARNING,
        "[api-chat] turn for session %s failed with HTTP %s (error id %s): %s",
        session_id,
        status,
        error_id,
        message,
        exc_info=exc,
    )
    if raised and status == 500:
        message = f"The turn failed with an internal error (error id {error_id}); the details are in the server log."
    return HTTPException(
        status_code=status,
        headers=headers,
        detail={
            "code": err.get("type") or "server_error",
            "message": message,
            "upstream_status": err.get("upstream_status"),
            "session_id": session_id,
            "error_id": error_id,
            **_rate_limit_fields(err),
        },
    )


def _v1_error_response(err: dict) -> JSONResponse:
    """Map a failed turn to an OpenAI-shaped HTTP error instead of a 200 (#2578).

    Status choice, which is the whole point of the endpoint being honest:

    - **429 is mirrored.** Every OpenAI client's backoff keys on it, and a 429 from us
      means "rate limited" no matter which hop produced it.
    - **Any other upstream HTTP failure becomes 502**, deliberately NOT the upstream
      status. A 401 from this endpoint already means "your protoAgent bearer is bad"
      (``a2a_impl.auth``); echoing an upstream 401 would send callers to re-check the
      one credential that is fine. 502 says "the hop behind me failed" and the body
      names it — ``upstream_status`` carries the original.
    - **Gateway unreachable ⇒ 502** (#3946) — connection refused / DNS / timeout carries
      no HTTP status, but it is still the hop behind us failing, not our own code.
    - **The request itself was invalid ⇒ 400** (#3957) — a ``model`` naming a connection
      the agent doesn't have fails the turn before any hop is called.
    - **A known model connection that could not be set up ⇒ 503** (#3957) — e.g. its
      sign-in token failed to refresh; retryable.
    - **No HTTP status at all ⇒ 500** — that's a fault in our own turn, not a proxy hop.
    """
    upstream = err.get("upstream_status")
    status, headers = _turn_error_status(err)
    return JSONResponse(
        headers=headers,
        content={
            "error": {
                "message": err.get("message") or "the turn failed",
                "type": err.get("type") or "server_error",
                "param": err.get("param"),
                "code": str(upstream) if isinstance(upstream, int) else None,
                # Non-standard but additive: which hop actually failed, for operators
                # staring at a 502 wondering whose credential expired.
                "upstream_status": upstream,
                **_rate_limit_fields(err),
            }
        },
        status_code=status,
    )


async def _v1_finish_reason(session_id: str) -> str:
    """How a non-streaming /v1 turn terminated, as an OpenAI ``finish_reason`` (#2234).

    ``"length"`` (the OpenAI value for "ran into a limit") when the thread's
    checkpointed state shows a hard-stop — the turn ended mid-execution
    (LangGraph ``recursion_limit`` / tool-loop ``max_iterations``) rather than
    at a natural synthesis point:

    - the last checkpointed message is a ``ToolMessage`` — the loop stopped
      right after a tool resolved, before the model synthesized; or
    - the last message is an ``AIMessage`` with unresolved ``tool_calls``
      (``_has_unresolved_tool_calls``) — cut off after the model requested
      tools but before the tool node ran.

    ``"stop"`` for a clean synthesis, and as the FAIL-SAFE whenever the state
    can't be read (no graph / no ``aget_state`` / snapshot error / empty
    thread) — introspection must never fail or misflag a good response."""
    from langchain_core.messages import ToolMessage

    aget_state = getattr(STATE.graph, "aget_state", None)
    if aget_state is None:
        return "stop"
    try:
        config = {"configurable": {"thread_id": _resolve_thread_id(None, session_id)}}
        snapshot = await aget_state(config)
        messages = (getattr(snapshot, "values", None) or {}).get("messages") or []
    except Exception:  # noqa: BLE001 — fail-safe; see docstring
        return "stop"
    if not messages:
        return "stop"
    last = messages[-1]
    if isinstance(last, ToolMessage):
        return "length"
    if _has_unresolved_tool_calls(last):
        return "length"
    return "stop"


_PRIVATE_STEER_UNAVAILABLE = "Private steering is not available for this request."
_PRIVATE_STEER_TEXT_ONLY = "A private steer carries text only: no attachments, no incognito."
_PRIVATE_STEER_UNDELIVERED = "The private steer could not be delivered. Nothing was sent publicly."


async def _private_steer(session_id: str, request: Request, body: dict, text: str, msg_id: str | None) -> dict:
    """The steer route's ``private: true`` branch (ADR 0131 P1h.3): private, or refused.

    Every refusal happens BEFORE anything is stored, queued or started, with a fixed message
    that never echoes the text. The caller's kind is the one the auth middleware verified
    (``request.state.principal_kind``), never anything in the body: the fleet service token,
    an ``agent`` device, a federation peer, a legacy API key and an open instance are all
    refused. Images cannot ride the private path and incognito is not carried by it, so both
    are refused rather than dropped. A private steer that then fails closed inside
    ``steer_or_start_turn`` (no partition, an unwritable record, a turn that would not start)
    answers 503 — it is never retried as an ordinary steer."""
    from a2a.server.context import ServerCallContext

    from a2a_impl.auth import is_human_operator

    kind = getattr(request.state, "principal_kind", "open/unknown")
    if not private_steering_enabled() or not is_human_operator(kind):
        raise HTTPException(status_code=403, detail=_PRIVATE_STEER_UNAVAILABLE)
    if body.get("images") or body.get("incognito"):
        raise HTTPException(status_code=400, detail=_PRIVATE_STEER_TEXT_ONLY)
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    result = await steer_or_start_turn(
        session_id,
        text,
        msg_id,
        settings=_coerce_turn_settings(body),
        private=True,
        private_store=_private_partition_store(),
        private_context=ServerCallContext(state={"principal_kind": kind}),
    )
    if not result.get("ok"):
        raise HTTPException(status_code=503, detail=_PRIVATE_STEER_UNDELIVERED)
    return result


async def _peer_started(session_id: str) -> bool:
    """Whether ``session_id`` is a conversation a PEER started, not an operator chat (#5400).

    A conversation belongs to whoever STARTED it: its first-created stored task (the idea
    behind ``stores.context_foreign``, read here over every stored row). It is peer-started when that task is federation-owned, or
    when the context is outside the console and API chat namespaces. API-minted sessions
    may appear in From others, but ordinary operator-owned API chats remain public.
    A fleet peer saves under the operator's owner, so the
    context id is the only stored signal telling its thread from an operator chat. A context
    with no stored task yet, or one the operator opened with a private steer, is not a peer's.
    (A thread's first turn is stored with its first frame; until then it is not listed either.)

    A failed read answers True for EVERY context id: a federation thread can sit under a
    console-shaped id (``chat-…``), so the id alone cannot clear it. The steer then goes
    private or is refused, and is never delivered as an ordinary, peer-readable one."""
    outside = not session_id.startswith(conversation_policy.CONVERSATION_EXCLUDE_PREFIXES + _API_SESSION_PREFIXES)
    engine = getattr(STATE, "a2a_task_engine", None)
    if engine is None:
        return False
    try:
        from sqlalchemy import literal_column, select

        from a2a.server.tasks.database_task_store import TaskModel
        from a2a_impl.stores import FEDERATION_OWNER, HUMAN_OPERATOR_OWNER

        async with engine.begin() as conn:
            # Creation order is the SQLite ``rowid`` (the only store this runtime builds); any
            # other dialect falls back to last-change order, as ``read_origin`` does.
            if conn.dialect.name == "sqlite":
                order: tuple = (literal_column(f"{TaskModel.__tablename__}.rowid").asc(),)
            else:
                order = (TaskModel.last_updated.asc().nulls_first(), TaskModel.id.asc())
            first = (
                await conn.execute(select(TaskModel.owner).where(TaskModel.context_id == session_id).order_by(*order).limit(1))
            ).first()
    except Exception as exc:  # noqa: BLE001 — a failed read must not downgrade a peer's thread
        log.warning("[steer] could not read who started %s, steering it privately: %s", session_id, exc)
        return True
    if first is None:
        return False
    return first.owner == FEDERATION_OWNER or (outside and first.owner != HUMAN_OPERATOR_OWNER)


def register_chat_routes(app, ui: str) -> None:
    """Register the chat / goal / health / OpenAI-compat routes on ``app``.

    ``ui`` is the active deployment tier (full/console/none); ``/healthz`` echoes
    it so probes can see which surface is running.
    """

    # --- Chat API -----------------------------------------------------------
    @app.post("/api/chat")
    async def _api_chat(req: ChatRequest, request: Request):
        # Echo the (possibly minted) session_id so callers can continue the
        # session — additive key, existing consumers unaffected.
        session_id = req.session_id.strip() or _mint_session_id()
        if req.detach:
            # Submit-then-poll (#4277): the SAME driver, but launched as a background turn
            # NOT wrapped in _run_disconnectable_chat — a client disconnect never cancels it
            # (operator Stop via local_turns.cancel still does). Answer 202 at once with the
            # id to poll at GET …/turns/{turn_id}. The outcome (and never the prompt) is
            # retained in local_turns; turn_error shapes a raised failure the same way the
            # synchronous branch below does. The concurrent-detached cap is enforced in
            # start_detached, which refuses an over-cap admission before scheduling any work
            # and closes the coroutine it was handed, so a 429 here leaks nothing (#4446).
            from runtime import local_turns

            try:
                turn_id = local_turns.start_detached(
                    chat(
                        req.message,
                        session_id,
                        model=req.model,
                        incognito=req.incognito,
                        hitl_resume=req.hitl_resume,
                        **({"interpret": True} if req.interpret else {}),
                        origin="api-chat",
                    ),
                    session_id=session_id,
                    origin="api-chat",
                    incognito=req.incognito,
                    error_adapter=turn_error,
                )
            except local_turns.DetachedAdmissionError as exc:
                raise HTTPException(
                    status_code=429,
                    headers={"Retry-After": "5"},
                    detail={
                        "code": "too_many_detached_turns",
                        "message": str(exc),
                        "session_id": session_id,
                    },
                ) from exc
            return JSONResponse(
                {"turn_id": turn_id, "session_id": session_id, "state": "working"},
                status_code=202,
            )
        # A failed turn is a real HTTP error, mapped the way /v1 maps it (#3973): a turn
        # that raised used to be a bare 500 carrying the exception text, and one that came
        # back as a structured error bubble a 200 a client counted as an answer. The
        # console's /api/chat fallback already reads a non-2xx `detail` as a failed turn.
        try:
            result = await _run_disconnectable_chat(
                request,
                chat(
                    req.message,
                    session_id,
                    model=req.model,
                    incognito=req.incognito,
                    hitl_resume=req.hitl_resume,
                    **({"interpret": True} if req.interpret else {}),
                    origin="api-chat",
                ),
            )
        except Exception as exc:
            raise _api_chat_error(turn_error(exc), session_id, exc, raised=True) from exc
        turn_err = next((m["error"] for m in result if isinstance(m.get("error"), dict)), None)
        if turn_err:
            raise _api_chat_error(turn_err, session_id)
        parts = [
            m["content"]
            for m in result
            if m.get("content")
            and (m.get("role") == "assistant" or (req.interpret and m.get("metadata", {}).get("interpret")))
        ]
        return {"response": "\n\n".join(parts), "messages": result, "session_id": session_id}

    @app.delete("/api/chat/sessions/{session_id}")
    async def _api_delete_session(
        session_id: SessionId, harvest: bool = False, retire: bool = True, forget: bool = False
    ):
        """See :func:`_delete_session` — registered as in flight for the orphaned-forget
        sweep (#3957), which must never settle a forget a running delete still owns."""
        from graph import conversation_harvest as _harvest

        # One delete per chat at a time. A delete with "save to memory" runs a model call
        # first, so a slow one invites a retry; two retirements of the same thread then
        # contend for the checkpoint DB write lock and one fails "database is locked". The
        # retry now waits and finds nothing left to remove.
        async with _delete_lock(session_id):
            # ADR 0132 D5 (S2): deleting OR clearing an incognito chat always forgets its
            # memory rows, whatever the request asked. S1 stops new incognito writes; before
            # it, memory_save/knowledge_ingest wrote freely from incognito turns, so forcing
            # forget here cleans up anything left behind. Decided before the FORGETS_IN_FLIGHT
            # branch so a forced forget registers in flight like any other (the orphaned-forget
            # sweep must never settle a forget a running delete still owns).
            if not forget and await _session_started_incognito(session_id):
                forget = True
            if not forget:
                return await _delete_session(session_id, harvest=harvest, retire=retire, forget=False)
            _harvest.FORGETS_IN_FLIGHT.add(session_id)
            try:
                return await _delete_session(session_id, harvest=harvest, retire=retire, forget=True)
            finally:
                _harvest.FORGETS_IN_FLIGHT.discard(session_id)

    async def _delete_session(session_id: str, *, harvest: bool, retire: bool, forget: bool):
        """Purge a chat session's checkpoints for both the A2A and chat prefix,
        optionally harvesting the conversation into the knowledge base first.
        The default ``retire=true`` permanently hides the id from durable
        recovery; ``retire=false`` is clear-history for a tab that remains live.

        Harvest is OPT-IN (``?harvest=true`` — the delete dialog's checkbox):
        deleting a chat must not silently copy it into searchable memory; the
        operator may be deleting it precisely to get rid of it. The TTL prune
        sweep keeps its own config-driven default (``checkpoint_harvest_enabled``).

        Forget is OPT-IN too (``?forget=true`` — the dialog's second switch, #3493):
        remove what this chat already wrote to memory, which harvest and the
        checkpoint purge never touch. Exactly two kinds of row: the compaction
        archives (``chat-archive:<session_id>``) and the summaries/facts harvested
        with one of this chat's threads as their ``source``. Not the memories the
        agent was asked to keep (``memory_save``, hot memory), and not rows
        written before provenance existed (a fact stored with the legacy
        ``source="harvest"`` names no thread). Two phases around retirement (#3957):
        the rows are hidden first and hard-deleted last, so a failed retirement
        forgets nothing and a harvest ticked alongside keeps exactly what it derives.

        Both ``a2a:{session_id}`` and the legacy ``chat:{session_id}`` threads are
        retired (non-streaming turns keyed ``chat:`` before ADR 0069 unified the
        prefix) with cascade so goal-mode ``:goal-iter-N`` sub-threads are not
        orphaned."""
        # Forget in two phases around retirement (#3957; graph.conversation_harvest):
        # hide the chat's memory rows, retire (a harvest ticked alongside runs against a
        # store that no longer shows them, so it writes everything it derives afresh),
        # and hard-delete exactly the hidden rows as the LAST step. A failed retirement
        # un-hides them; any later failure leaves them hidden for the retry to finish.
        from graph import conversation_harvest as _harvest

        store = STATE.knowledge_store
        forget_store = _harvest.conversation_forget_store(store, STATE.history_store, STATE.memory_store)
        forget = forget and forget_store is not None
        # Resolved only when forgetting: a resolver replay without request metadata is a
        # best-effort call this route otherwise makes exactly where it always did.
        forget_tids = (
            # dict.fromkeys: ordered dedupe — the default resolver answers `a2a:<id>` again.
            list(dict.fromkeys([f"a2a:{session_id}", f"chat:{session_id}", _resolve_thread_id(None, session_id)]))
            if forget
            else []
        )
        # Not best-effort: if this raises, the delete fails before anything is retired.
        marker = (
            await asyncio.to_thread(_harvest.begin_forget, forget_store, session_id, forget_tids) if forget else None
        )
        try:
            chunk_id = await _retire_thread(f"a2a:{session_id}", harvest=harvest, cascade=True)
            await _retire_thread(f"chat:{session_id}", harvest=False, cascade=True)  # only harvest once
        except BaseException:
            if marker:
                # Restore only if retirement never completed — the same checkpoint-age rule
                # as the orphan sweep. A resumed marker proves nothing: a retry can fail
                # after the first attempt's retirement deleted the checkpoints, and restoring
                # then would let the NEXT attempt hide and delete that attempt's harvest.
                await asyncio.to_thread(
                    _harvest.settle_failed_retirement,
                    forget_store,
                    marker,
                    thread_ids=forget_tids,
                    checkpoint_path=STATE.checkpoint_path,
                    checkpointer=STATE.checkpointer,
                )
            raise
        # Ephemeral chat attachments are session-scoped (ADR 0021) — drop them so a
        # deleted chat leaves nothing indexed behind.
        if store is not None and hasattr(store, "delete_by_namespace"):
            try:
                await asyncio.to_thread(store.delete_by_namespace, f"attach:{session_id}")
            except Exception as exc:  # noqa: BLE001 — cleanup is best-effort
                log.warning("[chat] attachment cleanup failed for %s: %s", session_id, exc)
        # Prompt snapshots are conversation-scoped forensics (#2243) — purge them
        # here so a deleted chat's prompts never outlive the conversation.
        try:
            from observability.prompt_snapshots import prompt_snapshots

            await asyncio.to_thread(prompt_snapshots().purge_session, session_id)
        except Exception as exc:  # noqa: BLE001 — cleanup is best-effort
            log.warning("[chat] prompt-snapshot cleanup failed for %s: %s", session_id, exc)
        # A room hands an `a2a` participant this thread as its conversation key, and the
        # peer keeps its own side of that conversation under an A2A contextId (#3360).
        # Same argument as the session-summary purge below: leaving the pointer alive
        # would let the next address rejoin the deleted conversation on the peer, so the
        # history the dialog promised to remove comes back in the participant's voice.
        #
        # Two cleanups, because a room's continuity is reachable two independent ways:
        #
        # * KEY-scoped (unchanged, #571/#3360): both retired prefixes, plus whatever the
        #   installed thread-id resolver answers for this session. For the template default
        #   that last one is the `a2a:` id again; for a fork whose resolver derives the key
        #   from the SESSION id it is the only handle that reaches an entry recorded WITHOUT
        #   an origin (a pre-#3362 row, or any caller that never knew the session). It stays
        #   best effort: a resolver that scopes threads off REQUEST METADATA cannot be
        #   replayed from a DELETE route, which carries none — and closing THAT gap is what
        #   the origin cleanup below is for. (rewind/fork forget the metadata-resolved id
        #   directly, because they hold it.)
        # * ORIGIN-scoped (#3362): drops every context an answered room dispatch recorded as
        #   originating from this session, under whatever arbitrary key the resolver minted
        #   it — matched on the recorded origin EXACTLY, never inferred from a key's shape.
        forget_delegate_conversations(f"a2a:{session_id}", f"chat:{session_id}", _resolve_thread_id(None, session_id))
        forget_delegate_conversations_for_session(session_id)
        # The session-summary memory (#2482) — without this, a digest of the
        # deleted conversation kept riding <prior_sessions> into future prompts,
        # violating the delete dialog's "its history will be removed".
        try:
            from graph.middleware.memory import delete_session_summary

            # ADR 0132 D3b: "Save a summary" keeps the chat's "closed" digest record; only
            # an Erase (forget) drops it — Shift+click / bulk close harvest nothing, so they
            # have none to drop. Forced-forget incognito deletes drop it too.
            await asyncio.to_thread(delete_session_summary, session_id, including_closed=forget)
        except Exception as exc:  # noqa: BLE001 — cleanup is best-effort
            log.warning("[chat] session-summary cleanup failed for %s: %s", session_id, exc)
        # The durable-turn reader indexes the A2A task store by context_id. Record
        # retirement in the SAME database transaction that removes today's rows:
        # an already-running producer owns its row and can save it again after
        # this request. The tombstone keeps that late save out of discovery.
        # `retire=false` is the console's clear-but-keep-tab operation: it wipes
        # today's history without permanently hiding future turns under the same id.
        engine = getattr(STATE, "a2a_task_engine", None)
        if engine is not None:
            try:
                from sqlalchemy import delete

                from a2a.server.tasks.database_task_store import TaskModel

                async with engine.begin() as conn:
                    if retire:
                        await _record_chat_tombstone(conn, session_id)
                    await conn.execute(delete(TaskModel).where(TaskModel.context_id == session_id))
            except Exception as exc:  # noqa: BLE001 — clear degrades; retirement must be honest
                log.warning("[chat] durable-turn cleanup failed for %s: %s", session_id, exc)
                if retire:
                    # Do not claim durable retirement when its race-safety marker
                    # could not be written. The other cleanup is idempotent, so a
                    # caller may retry this partially completed deletion safely.
                    raise
        # Mid-turn steering state is per session: a queued message nobody can act on any
        # more, and the log of what earlier turns folded in (which answers "did the agent
        # read this?" for a console that is asking — a deleted chat has no one asking).
        from graph import steering

        steering.forget(session_id)
        # The chat's directive ledger (ADR 0127 D6) goes with its history — on a clear
        # (`retire=false`) too. A compaction must never erase an approval, but an operator
        # who empties the chat to start over must not find the agent still acting on
        # approvals from the conversation they threw away.
        try:
            from graph.directives import directive_store

            await asyncio.to_thread(directive_store().forget, session_id)
        except Exception as exc:  # noqa: BLE001 — cleanup is best-effort
            log.warning("[chat] directive cleanup failed for %s: %s", session_id, exc)
        # Phase 2 of the forget, last: nothing after it can fail and strand a retry that
        # would then hide (and delete) what this attempt's harvest just wrote.
        forgotten = 0
        if marker and store is not None and not callable(getattr(store, "mark_forget_pending", None)):
            forgotten += await asyncio.to_thread(_harvest.forget_conversation_memory, store, session_id, forget_tids)
        if marker:
            forgotten += await asyncio.to_thread(_harvest.finish_forget, forget_store, marker)
        elif forget:
            # A store that can't hide rows (a plugin backend): the one-step delete, after
            # retirement so a failed retirement still forgets nothing.
            forgotten = await asyncio.to_thread(_harvest.forget_conversation_memory, store, session_id, forget_tids)
        # ADR 0130 S2: the session's rows are gone (a `retire=false` clear included — the
        # API answers 404 until a new turn lands), so every other device must refetch.
        note_session_deleted(session_id)
        # ADR 0130 S6: drop the session's LIST row and publish ``session.deleted`` so every
        # device removes the tab. On a `retire=false` clear the tab stays (the id is reusable),
        # so leave the list row — only a real retirement removes the chat everywhere.
        if retire:
            await delete_chat_session_list(session_id)
        return {"deleted": True, "harvested": chunk_id is not None, "forgotten": forgotten}

    @app.post("/api/chat/sessions/{session_id}/compact")
    async def _api_compact_session(session_id: SessionId):
        """Compact a chat session's live context (#1527): archive the raw history
        into searchable memory, summarize it, and rewrite the LangGraph checkpoint
        to ``[summary, recent tail]`` so the agent keeps context at lower token
        cost. Runs SERVER-SIDE — the checkpoint is the agent's real context, so a
        client-only compaction would do nothing.

        Never-lossy: if there's no store or the archive write yields nothing, the
        checkpoint is left untouched and ``refused`` is true (the console then
        keeps the full thread rather than dropping anything).

        Generally available since #2785 (ADR 0101 D5): the ``chat.compact`` dev
        flag expired past its own remove_by — and gating the LOSSLESS path while
        lossy auto-compaction ran by default was exactly backwards."""
        return await compact_session(session_id)

    @app.get("/api/chat/sessions/{session_id}/export")
    async def _api_export_session(session_id: SessionId, request: Request, title: str | None = None):
        """Export a chat session's conversation as Markdown (#2158 P1) — the
        "share this thread" gesture.

        **Read-only**: unlike its compact/rewind siblings this never touches the
        checkpoint, so it needs no developer-flag gate. Returns
        ``{found, markdown, message_count, redactions, reason, message}``.

        Secrets are scrubbed before the Markdown is produced (see
        ``graph.export_op``) and the kinds found are reported in ``redactions``
        AND disclosed in the document itself — an export is meant to leave the
        machine, so the operator reviews rather than trusting a silent filter.
        Redaction is a safety net, not a guarantee."""
        await _guard_session_read(session_id, request)
        result = await export_session(session_id, title=title)
        await _guard_session_read(session_id, request)
        return result

    @app.get("/api/chat/sessions")
    async def _api_chat_sessions(limit: int = 50, parked: bool = False):
        """Recent server-known chat sessions from the A2A task store (#2888).

        This is the bounded discovery half of ADR 0104: a fresh browser has no
        local session ids with which to call the per-session ``/turns`` reader.
        Newest activity comes first; the console decides which missing/empty
        local sessions need the heavier turn payloads.

        ``parked=true`` (#3957) lists instead only the sessions PARKED on the operator —
        whose newest turn waits on an ``ask_human`` answer, an approval or an auth grant —
        newest first, each row also carrying ``last_state``. The newest-``limit`` index
        alone can leave an older parked session out, and a fresh browser would then never
        draw the question still waiting for its answer.
        """
        engine = getattr(STATE, "a2a_task_engine", None)
        if engine is None:
            return {"sessions": [], "reason": "task store not initialized"}
        limit = max(1, min(int(limit), 200))
        if parked:
            try:
                return {"sessions": await _parked_sessions(engine, limit)}
            except Exception as exc:  # noqa: BLE001 — discovery is opportunistic
                log.warning("[chat] parked session index read failed: %s", exc)
                return {"sessions": [], "reason": f"read failed: {type(exc).__name__}"}
        # ADR 0130 S6: read the server-held session LIST (title + open/closed) FIRST so the
        # CLOSED ids can be excluded from the windowed task-store query below. If they stayed in
        # the window, a closed chat would consume one of the ``limit`` slots and could push an
        # open, turn-bearing chat that has no S6 registry row (a pre-S6 chat) out of the newest-N
        # window before the Python closed-skip ever runs — the behaviour that worked before S6.
        reason: str | None = None
        # The server-held list read SIGNALS its own failure rather than returning ``{}`` (an empty
        # registry and a failed read are different). On a failure we CANNOT know which sessions are
        # closed, so we must not publish a (necessarily empty) authoritative ``closed`` array that a
        # client would read as "nothing is closed" and use to clear its tabs' dismissals. Instead,
        # degrade to a registry-less listing and OMIT ``closed`` from the response below so the
        # client leaves its dismissals alone until a trustworthy read lands (ADR 0130 S6, r5).
        registry: dict[str, Any] = {}
        registry_ok = True
        try:
            registry = await read_chat_session_list()
        except Exception as exc:  # noqa: BLE001 — a list-read failure must be SIGNALLED, not hidden
            log.warning("[chat] session list read failed: %s", exc)
            registry_ok = False
            reason = f"session list read failed: {type(exc).__name__}"
        closed_ids = [sid for sid, meta in registry.items() if meta["closed"]]
        rows: list = []
        try:
            from sqlalchemy import exists, select

            from a2a.server.tasks.database_task_store import TaskModel

            async with engine.begin() as conn:
                tombstones = await _ensure_chat_tombstones(conn)
                # One windowed pass (#3972) that also names each session's newest-created
                # turn: a client compares ``last_task_id`` against the turns it holds to
                # tell it is behind even when it still remembers turns the store has
                # already swept, which a bare count cannot (ADR 0104).
                window_filter = (
                    # The task store also contains delegation, Activity,
                    # fleet-room, and API contexts. Only console-created
                    # chat tabs use the stable ``chat-`` id prefix.
                    TaskModel.context_id.like("chat-%") & await task_public_filter(conn)
                    & ~exists(select(1).where(tombstones.c.context_id == TaskModel.context_id))
                )
                if closed_ids:
                    # Drop the server-CLOSED sessions BEFORE ``.limit(limit)`` so they never
                    # occupy a window slot (the open list hides them anyway); their ids still
                    # ride the top-level ``closed`` array below.
                    window_filter = window_filter & ~TaskModel.context_id.in_(closed_ids)
                newest = _newest_turn_ranked(TaskModel, conn.dialect.name, window_filter)
                rows = (
                    await conn.execute(
                        select(
                            newest.c.context_id,
                            newest.c.task_id,
                            newest.c.last_updated,
                            newest.c.turn_count,
                            newest.c.status,
                        )
                        .where(newest.c.rn == 1)
                        .order_by(newest.c.last_updated.desc().nulls_last(), newest.c.context_id.desc())
                        .limit(limit)
                    )
                ).fetchall()
        except Exception as exc:  # noqa: BLE001 — discovery is opportunistic
            log.warning("[chat] session index read failed: %s", exc)
            # Degrade, don't bail: a fresh instance with no task table yet (or a transient
            # read error) must still return the server-held session LIST below — a registered
            # turnless session has no task row to depend on (ADR 0130 S6, r1).
            rows = []
            reason = f"read failed: {type(exc).__name__}"
        # ADR 0130 S6: fold in the server-held session LIST (``registry``, read above). A row the
        # registry marks CLOSED is already out of the window (excluded before ``.limit``) and out
        # of the open list (its tab is hidden everywhere, the chat kept); every open row carries
        # its server title; and a registered session with no durable turn yet (a just-created tab
        # from another device) is added even though the task-store window has nothing for it.
        # ``closed`` names the closed sessions so a client reconciling on boot removes those tabs
        # too, and the Work surface keeps reading their directives (useWorkItems.ts).
        sessions: list[dict] = []
        seen: set[str] = set()
        for r in rows:
            meta = registry.get(r.context_id)
            if meta and meta["closed"]:
                continue
            seen.add(r.context_id)
            sessions.append(
                {
                    "session_id": r.context_id,
                    "last_updated": _utc_iso(r.last_updated),
                    "turn_count": r.turn_count,
                    "last_task_id": r.task_id,
                    "title": (meta or {}).get("title"),
                    # ADR 0130 D1 server-held state, from the same windowed row + the
                    # turn lock — no extra query per session.
                    **live_state_fields(
                        r.context_id,
                        newest_state=_status_state(r.status),
                        newest_task_id=r.task_id,
                        newest_updated=r.last_updated,
                    ),
                }
            )
        # Open registry rows the newest-N turn window didn't reach. Two corrections over a
        # bare turnless fold:
        #  * DELETED chats must not resurface (r1): a leftover list row from a stale
        #    register/rename/migrate would otherwise reappear as an open, empty tab everywhere,
        #    so drop any the operator has tombstoned.
        #  * a registered chat can have DURABLE turns outside the window (an older but still-open
        #    tab): reporting turn_count 0 / last_task_id None for it would make the client record
        #    serverTurnCount 0 and believe the chat is empty, so read each survivor's real
        #    newest-turn summary rather than hardcoding zero.
        candidate_ids = [sid for sid, meta in registry.items() if not meta["closed"] and sid not in seen]
        extra_turns: dict[str, Any] = {}
        tombstoned: set[str] = set()
        if candidate_ids:
            try:
                from sqlalchemy import select

                from a2a.server.tasks.database_task_store import TaskModel

                async with engine.begin() as conn:
                    tombstones = await _ensure_chat_tombstones(conn)
                    tombstoned = {
                        r.context_id
                        for r in (
                            await conn.execute(
                                select(tombstones.c.context_id).where(tombstones.c.context_id.in_(candidate_ids))
                            )
                        ).fetchall()
                    }
                    live_ids = [sid for sid in candidate_ids if sid not in tombstoned]
                    if live_ids:
                        newest = _newest_turn_ranked(
                            TaskModel, conn.dialect.name, TaskModel.context_id.in_(live_ids) & await task_public_filter(conn)
                        )
                        for r in (
                            await conn.execute(
                                select(
                                    newest.c.context_id,
                                    newest.c.task_id,
                                    newest.c.last_updated,
                                    newest.c.turn_count,
                                    newest.c.status,
                                ).where(newest.c.rn == 1)
                            )
                        ).fetchall():
                            extra_turns[r.context_id] = r
            except Exception as exc:  # noqa: BLE001 — opportunistic, same as the window read
                log.warning("[chat] turnless session fold read failed: %s", exc)
        turnless = sorted(
            (
                (sid, meta)
                for sid, meta in registry.items()
                if not meta["closed"] and sid not in seen and sid not in tombstoned
            ),
            key=lambda kv: kv[1]["created_at"] or "",
            reverse=True,
        )
        # Build the open registry rows the window didn't reach as full session dicts. A row with
        # durable turns outside the window carries its REAL newest-turn summary (``extra_turns``,
        # read above); a genuinely turnless just-created tab carries turn_count 0 and its
        # ``created_at`` as the effective activity stamp.
        turnless_sessions: list[dict] = []
        for sid, meta in turnless:
            turn = extra_turns.get(sid)
            if turn is not None:
                turnless_sessions.append(
                    {
                        "session_id": sid,
                        "last_updated": _utc_iso(turn.last_updated),
                        "turn_count": turn.turn_count,
                        "last_task_id": turn.task_id,
                        "title": meta["title"],
                        **live_state_fields(
                            sid,
                            newest_state=_status_state(turn.status),
                            newest_task_id=turn.task_id,
                            newest_updated=turn.last_updated,
                        ),
                    }
                )
            else:
                turnless_sessions.append(
                    {
                        "session_id": sid,
                        "last_updated": meta["created_at"],
                        "turn_count": 0,
                        "last_task_id": None,
                        "title": meta["title"],
                        **live_state_fields(sid),
                    }
                )
        # Honour ``limit`` across the WHOLE response (ADR 0130 S6, r6/r7) WITHOUT starving a
        # just-created turnless tab (r8): MERGE the turn-bearing window with the turnless rows,
        # re-rank the combined list newest-activity-first (``last_updated`` desc, nulls last, then
        # id desc — the same order the SQL window used), and slice ONCE to ``limit``. A brand-new
        # chat created on another device (``created_at`` = now) therefore ranks at the top and is
        # returned even when the turn window was already full, instead of being dropped by a
        # ``remaining = limit - len(window)`` budget that a full window zeroes out. Any out-of-window
        # turn-bearing row is older than every windowed row, so it only surfaces when the window has
        # spare budget — the cap and the newest-first order both hold.
        sessions = sorted(
            sessions + turnless_sessions,
            key=lambda s: (s["last_updated"] is not None, s["last_updated"] or "", s["session_id"]),
            reverse=True,
        )[:limit]
        result: dict[str, Any] = {"sessions": sessions}
        # Only carry the authoritative ``closed`` array when the list read SUCCEEDED. On a failure
        # it would be empty-by-construction (registry is ``{}``) and indistinguishable from "nothing
        # is closed", so the client would clear the dismissals of tabs that are in fact closed and
        # un-hide them (ADR 0130 S6, r5). Omitting it tells the client the closed list is unknown
        # this read, so it leaves its dismissals untouched — the same shape a pre-S6 server returns.
        if registry_ok:
            result["closed"] = [sid for sid, meta in registry.items() if meta["closed"]]
        if reason is not None:
            result["reason"] = reason
        return result

    @app.get("/api/conversations")
    async def _api_conversations(group: str | None = None, before: str | None = None, limit: int = 50):
        """The agent's OTHER conversations — every A2A thread that is NOT one of the operator's own
        console chats (docs/design/other-conversations.md, slice S2). One row per context id, each
        carrying ``session_id``, ``title``, ``origin_label``, ``group`` (``for_you`` | ``automated``),
        ``last_updated``, ``turn_count``, ``active`` and ``last_state`` (the same meaning as
        ``GET /api/chat/sessions/{id}``). Rows with open bound tasks also carry ``tasks`` summaries
        (``id``, ``title``, ``status``).

        Never listed (spec §2 decision 1): the console chats (``chat-``), background jobs, the
        command palette, the Fleet Room, the Activity thread, and any thread opened incognito or
        hidden. Ordered ``for_you`` before ``automated`` and, within a group, needs-you then running
        then newest. The default window is the last 7 days; ``before=<iso>`` pages older, 50 at a
        time (``limit`` caps at 50). ``group=for_you`` / ``group=automated`` filters to one group.

        Read-only over the A2A task store; degrades to an empty list with a ``reason`` rather than
        erroring, exactly like the session index."""
        from runtime import turn_activity

        engine = getattr(STATE, "a2a_task_engine", None)
        if engine is None:
            return {"conversations": [], "reason": "task store not initialized"}
        limit = max(1, min(int(limit), _CONVERSATION_LIMIT_CAP))
        want_group = group if group in ("for_you", "automated") else None
        before_cursor = _parse_before_cursor(before)
        cutoff = (
            None
            if before_cursor is not None
            else datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=_CONVERSATION_WINDOW_DAYS)
        )
        try:
            # Over-fetch the newest window (bounded) so dropping private threads and filtering to one
            # group still fills a page of ``limit``.
            summaries, openings = await _conversation_index(
                engine, before=before_cursor, cutoff=cutoff, pool_cap=_CONVERSATION_LIMIT_CAP * 4
            )
        except Exception as exc:  # noqa: BLE001 — discovery is opportunistic, like the session index
            log.warning("[chat] conversation index read failed: %s", exc)
            return {"conversations": [], "reason": f"read failed: {type(exc).__name__}"}
        rows: list[dict] = []
        for row in summaries:
            opening = openings.get(row.context_id)
            history = (getattr(opening, "history", None) or []) if opening is not None else []
            # A thread opened incognito or hidden is private and never listed (spec §2 decision 1).
            if _is_private_history(history):
                continue
            origin = _origin_fields_of(getattr(opening, "origin_meta", None)) if opening is not None else {}
            grp = _conversation_group(origin)
            if want_group is not None and grp != want_group:
                continue
            label = _origin_label(origin, row.context_id)
            # Title: the stored title, else the first line of the first message, else from the origin
            # (spec §4.4, "<origin>" being the label without its leading "From ").
            title = (
                origin.get("title")
                or _first_user_line(history)
                or f"Conversation from {label.removeprefix('From ')}"
            )
            last_state = _status_state(row.status)
            active = turn_activity.is_active(row.context_id)
            rows.append(
                {
                    "session_id": row.context_id,
                    "title": title,
                    "origin_label": label,
                    "group": grp,
                    "last_updated": _utc_iso(row.last_updated),
                    "turn_count": int(row.turn_count or 0),
                    "active": active,
                    "last_state": last_state,
                    # Display-only who-started-it fields (spec §8), omitted when the opening turn
                    # stored none — never an authorization input, never emitted as null strings.
                    **_origin_row_fields(origin),
                    "_rank": _conversation_rank(active, last_state),
                }
            )
        # Needs you, then running, then newest — within each group, and ``for_you`` before
        # ``automated`` (spec §4.3). Two STABLE passes: newest activity first (id desc tiebreak),
        # then bucket by (group, rank) so the newest-first order survives within each bucket.
        rows.sort(key=lambda s: (s["last_updated"] or "", s["session_id"]), reverse=True)
        rows.sort(key=lambda s: (0 if s["group"] == "for_you" else 1, s["_rank"]))
        rows = rows[:limit]
        tasks_by_session: dict[str, list[dict[str, Any]]] = {}
        tasks_store = getattr(STATE, "tasks_store", None)
        if tasks_store is not None:
            try:
                # One snapshot for the page; keep synchronous store I/O off the event loop.
                open_tasks = await asyncio.to_thread(tasks_store.list, include_closed=False)
                for task in open_tasks:
                    if session_id := task.get("session_id"):
                        tasks_by_session.setdefault(session_id, []).append(
                            {key: task[key] for key in ("id", "title", "status")}
                        )
            except Exception as exc:  # noqa: BLE001 — task enrichment must not hide conversations
                log.warning("[chat] conversation tasks read failed: %s", exc)
        for s in rows:
            del s["_rank"]
            if tasks := tasks_by_session.get(s["session_id"]):
                s["tasks"] = tasks
        return {"conversations": rows}

    @app.post("/api/chat/sessions")
    async def _api_register_session(req: SessionRegisterRequest):
        """Register a chat session in the server-held list (ADR 0130 S6): the console calls
        this on a session's FIRST send so its title and open state become server-held and
        every device sees the tab. Idempotent — create, or reopen a closed one, or rename on a
        changed title (``server.session_registry.register_session``)."""
        await register_chat_session_list(req.session_id, title=req.title, created_at=req.created_at)
        return {"ok": True, "session_id": req.session_id}

    @app.post("/api/chat/sessions/migrate")
    async def _api_migrate_sessions(req: SessionMigrateRequest):
        """One-time migration of a client's device-local open tabs + titles into the
        server-held list (ADR 0130 S6, r4), so nobody loses a chat when the list becomes
        server-authoritative. Only creates rows that don't already exist — the server copy
        wins after the first migrate. Returns how many new sessions were registered.

        A store failure answers 503 (NOT a 200 ``ok: true``): the client latches this one-time
        migration only on a successful call, so a swallowed failure would make it latch a LOSS —
        this device's tabs + dismissals would never reach the server list. A non-2xx lets the
        client retry on a later boot (ADR 0130 S6, r4)."""
        from fastapi import HTTPException

        try:
            migrated = await migrate_chat_session_list([item.model_dump() for item in req.sessions])
        except Exception as exc:  # noqa: BLE001 — translate a store failure into a retryable 503
            log.warning("[chat] session-list migrate failed: %s", exc)
            raise HTTPException(
                status_code=503,
                detail={"code": "migrate_failed", "reason": f"migrate failed: {type(exc).__name__}"},
            ) from exc
        return {"ok": True, "migrated": migrated}

    @app.patch("/api/chat/sessions/{session_id}")
    async def _api_update_session(session_id: SessionId, req: SessionUpdateRequest):
        """Rename a session and/or close/reopen its tab (ADR 0130 S6). ``title`` renames it;
        ``closed: true`` closes the tab everywhere (kept retrievable, not deleted);
        ``closed: false`` reopens it. Each change publishes its change-log event so every
        device converges."""
        if req.title is not None:
            await rename_chat_session_list(session_id, req.title)
        if req.closed is True:
            await close_chat_session_list(session_id)
        elif req.closed is False:
            await reopen_chat_session_list(session_id)
        return {"ok": True, "session_id": session_id}

    @app.get("/api/chat/sessions/{session_id}")
    async def _api_chat_session(session_id: SessionId, request: Request):
        """One session's summary + BUSY SIGNAL: ``{session_id, active, turn_count,
        last_updated, last_state}``. ``active`` is true while a turn is running on the
        session (any surface). Unknown or deleted → 404 ``{detail: {code: "not_found"}}``.
        Cheap enough to poll (the Zed shim does, ≤ every 2 s, while it waits for a busy
        console turn to finish)."""
        from fastapi import HTTPException

        context = _read_context(request)
        try:
            summary = await session_summary(session_id, context=context)
        except Exception as exc:  # noqa: BLE001 — a read API must degrade, not 500 the caller
            log.warning("[chat] session summary read failed for %s: %s", session_id, exc)
            from runtime import turn_activity

            summary = {
                "session_id": session_id,
                "active": turn_activity.is_active(session_id),
                "turn_count": None,
                "last_updated": None,
                "last_state": None,
                **live_state_fields(session_id),
                "reason": f"read failed: {type(exc).__name__}",
            }
        if summary is None:
            raise HTTPException(
                status_code=404, detail={"code": "not_found", "reason": f"unknown session: {session_id}"}
            )
        if await _hidden_session(session_id, context):
            summary["live_task_id"] = None
        return summary

    @app.get("/api/chat/sessions/{session_id}/local-turns")
    async def _api_local_turns(session_id: SessionId, request: Request):
        from runtime import local_turns

        await _guard_session_read(session_id, request)
        return {"turns": local_turns.snapshot(session_id)}

    @app.post("/api/chat/sessions/{session_id}/local-turns/{turn_id}/cancel")
    async def _api_cancel_local_turn(session_id: SessionId, turn_id: str):
        from runtime import local_turns

        try:
            stopped = await local_turns.cancel(session_id, turn_id)
        except TimeoutError:
            raise HTTPException(status_code=409, detail="Turn is still stopping; retry shortly.") from None
        return {"stopped": stopped}

    @app.get("/api/chat/sessions/{session_id}/turns")
    async def _api_session_turns(session_id: SessionId, request: Request, limit: int = 50):
        """The session's durable turns from the A2A task store (ADR 0104, Swap &
        Resume S5) — status/artifacts/history untransformed (the same wire shapes
        the console's frame dispatcher replays) plus a joined ``text`` convenience.
        Turns are keyed by ``context_id`` = the console session id; an in-flight
        turn appears with its accumulated pieces and a non-terminal state.

        Turns are in CREATION order (when each began), and ``live_task_id`` names the one
        running or waiting on the operator, or is null; each row carries ``live`` to match
        (#3963, ``_live_turn``). When no A2A task is live but a non-A2A local turn (a
        detached #4277 or other #4205 ``/api/chat`` / ``/v1`` driver) is running, that local
        turn is named as ``live_task_id`` and its ``local_turns`` row carries ``live: true``.

        **Read-only** over the store the SDK already persists; no checkpoint
        access, no flag gate (the export sibling's rule)."""
        from runtime.state import STATE

        from runtime import local_turns

        context = _read_context(request)
        hidden = await _hidden_session(session_id, context)
        local = [] if hidden else local_turns.snapshot(session_id)
        engine = getattr(STATE, "a2a_task_engine", None)
        if engine is None:
            return {
                "turns": [],
                "local_turns": local,
                "live_task_id": _mark_local_live(local, None),
                "reason": "task store not initialized",
            }
        limit = max(1, min(int(limit), 200))
        try:
            from sqlalchemy import exists, select

            from a2a.server.tasks.database_task_store import TaskModel

            async with engine.begin() as conn:
                tombstones = await _ensure_chat_tombstones(conn)
                rows = (
                    await conn.execute(
                        select(
                            *(await task_read_columns(conn, context=context)),
                            # Rewind is recorded on the task row, outside the private SDK payload.
                            TaskModel.task_metadata["protoagent_rewound"].as_boolean().label("rewound"),
                        )
                        .where(TaskModel.context_id == session_id).where(await task_public_filter(conn, context=context))
                        .where(~exists(select(1).where(tombstones.c.context_id == TaskModel.context_id)))
                        # Read the NEWEST bounded tail so catch-up always includes
                        # a current HITL/in-flight turn, then restore chronology below.
                        # Newest = most recently CREATED, never most recently updated: a
                        # superseded pause completes after the task that took it over
                        # (#3963), and a turn's place in the chat is when it began.
                        .order_by(*task_newest_first(TaskModel, conn.dialect.name))
                        .limit(limit)
                    )
                ).fetchall()
                rows.reverse()
        except Exception as exc:  # noqa: BLE001 — a read API must degrade, not 500 the console
            log.warning("[chat] session turns read failed for %s: %s", session_id, exc)
            return {
                "turns": [],
                "local_turns": local,
                "live_task_id": _mark_local_live(local, None),
                "reason": f"read failed: {type(exc).__name__}",
            }

        def _text(artifacts) -> str:
            # One paragraph per artifact: a task resumed after a HITL pause answers in one
            # artifact per leg (#3930), and the legs must not run together. An ordinary
            # single-artifact turn is unchanged. Mirrors the console's joinArtifactTexts.
            out: list[str] = []
            for artifact in artifacts or []:
                texts = [
                    part.get("text")
                    for part in (artifact or {}).get("parts") or []
                    if isinstance(part, dict) and part.get("text")
                ]
                if texts:
                    out.append("".join(texts))
            return "\n\n".join(out)

        turns = [
            {
                "task_id": r.id,
                # Keep the full transcript, but distinguish local rewinds from missed turns.
                "rewound": r.rewound is True,
                "state": ((r.status or {}).get("state") or "") if isinstance(r.status, dict) else "",
                "last_updated": _utc_iso(r.last_updated),
                "text": _text(r.artifacts),
                "status": r.status,
                "artifacts": r.artifacts or [],
                "history": r.history or [],
            }
            for r in rows
        ]
        # The turn a reader should treat as LIVE (see _live_turn), named outright — list
        # position alone cannot say it: a turn queued behind the running one is a newer row,
        # and a superseded pause can be the row that changed last (#3963). Each row also says
        # whether it is the one, for readers that walk rows (the deck).
        from runtime import turn_activity

        live = _live_turn(turns, turn_activity.holding_task(session_id))
        for turn in turns:
            turn["live"] = turn is live
        # No A2A task live → the oldest (first-registered) running local turn (detached
        # #4277 / other #4205 non-A2A driver) is the live one; A2A liveness always wins.
        local_rows = [] if hidden else local_turns.snapshot(session_id)
        local_live_id = _mark_local_live(local_rows, live)
        return {"turns": turns, "local_turns": local_rows, "live_task_id": live["task_id"] if live else local_live_id}

    @app.get("/api/chat/sessions/{session_id}/turns/{turn_id}")
    async def _api_session_turn(session_id: SessionId, turn_id: str, request: Request):
        """Poll one detached ``/api/chat`` turn by id (#4277).

        ``state`` is ``working`` while it runs, then its retained outcome: ``completed`` with
        the ``response`` and ``messages``, ``failed`` with the ``error`` (the same
        ``turn_error`` shape the synchronous turn would have raised), or ``canceled`` after an
        operator Stop. An unknown (or expired) id is 404. Read-only; the prompt is never
        stored, so it is never returned."""
        from runtime import local_turns

        await _guard_session_read(session_id, request)
        result = local_turns.get_turn(session_id, turn_id)
        if result is None:
            raise HTTPException(status_code=404, detail={"code": "not_found", "reason": f"unknown turn: {turn_id}"})
        return result

    @app.post("/api/chat/sessions/{session_id}/aside")
    async def _api_aside_session(session_id: SessionId, body: dict | None = None):
        """`/btw` (#2180) — answer a side question about this session's context WITHOUT
        touching it. The turn runs incognito on a fresh EPHEMERAL thread seeded with the
        main thread's messages; the main thread's checkpoint is never written (the
        isolation is structural — see graph/aside_op). Returns
        ``{found, answer, reason, message}``. Body: ``{"question": "..."}``.

        A model/provider failure (``reason: "model_error"``) is the same shape at
        status 502, with ``detail`` mirroring ``message`` for generic HTTP clients
        (#3929) — it used to escape as a plain-text 500."""
        question = str((body or {}).get("question") or "")
        result = await aside_session(session_id, question)
        if result.get("reason") == "model_error":
            return JSONResponse(status_code=502, content={**result, "detail": result.get("message", "")})
        return result

    @app.post("/api/chat/sessions/{session_id}/rewind")
    async def _api_rewind_session(session_id: SessionId, body: dict | None = None):
        """Rewind a chat session to a target message (#1535): discard everything
        AFTER it and rewrite the LangGraph checkpoint IN PLACE. Runs SERVER-SIDE —
        the checkpoint is the agent's real context, so a client-only truncate would
        leave the agent's memory intact.

        The body carries the target: ``message_id`` and/or ``content`` (the console
        sends the visible bubble's text, since its client-side message ids never
        appear in the checkpoint), or an explicit ``index``. Intentionally
        DESTRUCTIVE (no archive) but never corrupting — the kept prefix is trimmed
        to a safe tool-call boundary so no orphaned tool_call is left behind."""
        body = body or {}
        idx = body.get("index")
        occ = body.get("occurrence")
        return await rewind_session(
            session_id,
            message_id=body.get("message_id"),
            index=int(idx) if idx is not None else None,
            content=body.get("content"),
            occurrence=int(occ) if occ is not None else None,
            # Exclusive cut (#2491): Regenerate discards the last user+assistant
            # pair so its resend REPLACES the turn instead of appending a duplicate.
            before=bool(body.get("before", False)),
        )

    @app.post("/api/chat/sessions/{session_id}/fork")
    async def _api_fork_session(session_id: SessionId, body: dict | None = None):
        """Fork a chat session at a target message (#2803): copy the checkpoint
        prefix through the target onto ``new_session_id``'s (fresh) thread. The
        SOURCE is untouched — this is rewind's non-destructive sibling, and it is
        what makes "Fork from here" real memory instead of a display copy the
        agent can't see. Body: ``new_session_id`` (required) + the same target
        spec as /rewind (``message_id`` / ``content``+``occurrence`` / ``index``)."""
        body = body or {}
        idx = body.get("index")
        occ = body.get("occurrence")
        new_session_id = str(body.get("new_session_id") or "").strip()
        # The fork's TARGET is a caller-chosen id too: same shape rule as the path's.
        # (Blank falls through to fork_session's own ``no_target`` answer.)
        problem = session_id_problem(new_session_id) if new_session_id else None
        if problem is not None:
            from fastapi import HTTPException

            raise HTTPException(status_code=422, detail={"code": "invalid_session_id", "reason": problem})
        return await fork_session(
            session_id,
            new_session_id,
            message_id=body.get("message_id"),
            index=int(idx) if idx is not None else None,
            content=body.get("content"),
            occurrence=int(occ) if occ is not None else None,
        )

    @app.post("/api/chat/sessions/{session_id}/steer")
    async def _api_steer(session_id: SessionId, request: Request, body: dict | None = None):
        """Queue a user message into a RUNNING turn (mid-turn steering).

        The next model call folds it in via ``SteeringMiddleware``, so the user
        can redirect or reset ongoing work without stopping the live stream. The
        in-flight turn picks it up at its next model call (i.e. after the current
        tool finishes). The client may pass its own ``id`` so it can reconcile at
        turn-end.

        With NO live turn on the session (and nothing HITL-parked) there is nothing
        left to drain a queued message — a console steering off a stale 'streaming'
        bubble used to strand its text ``pending`` forever (bd-0ad5v). Such a message
        now STARTS an ordinary operator turn instead, over the same path as a normal
        send, and the reply carries ``started_turn: <task_id>`` so the console can
        attach to it and drop its stale streaming state. A duplicate POST of the same
        ``id`` answers with the same task. ``server.chat.steer_or_start_turn`` decides;
        incognito (ADR 0069 D3b) is asserted by the console exactly as on a normal send,
        and so are the tab's per-message ``model`` / ``reasoning_effort`` /
        ``bypass_permissions`` — a turn started (now or at turn-end) for this message
        runs under them, not under the configured defaults.

        ``private: true`` (ADR 0131 P1h.3) asks for a PRIVATE steer: the text is recorded
        only in the private partition and the turn carries an opaque reference
        (``_private_steer_or_start``). It is honored only with ``private_steering.enabled``
        on, a verified human-operator credential (the shared bearer or a paired ``device``)
        and no attachments. Anything else is refused: a steer asked to be private is NEVER
        downgraded to an ordinary, peer-readable one.

        A steer into a conversation a PEER started (``_peer_started``) ALWAYS takes that same
        private branch, flag or no flag (#5400, #5401): the peer reads its own thread's stream
        and history, so an ordinary steer there would hand it the operator's words. The same
        refusals apply and nothing is downgraded. In an operator-started chat, without
        ``private``, nothing changes."""
        from fastapi import HTTPException

        text = str((body or {}).get("text", "")).strip()
        msg_id = str((body or {}).get("id", "")).strip() or None
        # Any truthy value asks for privacy — a malformed flag must refuse, not go public.
        if (body or {}).get("private") or await _peer_started(session_id):
            return await _private_steer(session_id, request, body or {}, text, msg_id)
        # Optional attachments in the same shape a normal send takes; malformed input is
        # dropped here (not 500'd at the bridge, not folded as a bogus image block).
        images = _coerce_attachment_images((body or {}).get("images"))
        if not text and not images:
            raise HTTPException(status_code=400, detail="text is required")
        incognito = bool((body or {}).get("incognito", False))
        return await steer_or_start_turn(
            session_id,
            text,
            msg_id,
            images=images,
            incognito=incognito,
            settings=_coerce_turn_settings(body),
        )

    @app.get("/api/chat/sessions/{session_id}/steer")
    async def _api_steer_pending(session_id: SessionId, request: Request):
        """Items still queued for ``session_id`` — i.e. steering messages that
        arrived after the turn's last model call and weren't folded in. The
        console reads this at turn-end: it settles the consumed ones into the
        thread and re-sends these un-consumed ones as a fresh turn.

        ``drained`` names the ids a turn actually FOLDED IN (recently). Absence from
        ``pending`` alone can't tell "the agent read it" from "it never arrived" — the
        queue is in-memory and the live boundary marker is best-effort — and the console
        must not guess between settling a message the agent never saw and re-offering one
        it already used. This is the server answering that question directly.

        ``started`` maps msg id → task id for messages the server ran as a FRESH turn of
        their own instead (bd-0ad5v — an idle-session steer, or a steer left undrained at
        turn-end), ``""`` while that turn's start is still in flight. The reply for such a
        message comes from that task, not from any turn that drained the queue, so the
        console attaches to it rather than settling or re-sending."""
        from graph import steering

        context = _read_context(request)
        started = steering.started_map(session_id)
        if await _hidden_session(session_id, context):
            from sqlalchemy import select
            from a2a.server.tasks.database_task_store import TaskModel

            async with STATE.a2a_task_engine.connect() as conn:
                visible = set((await conn.execute(select(TaskModel.id).where(
                    TaskModel.context_id == session_id, await task_public_filter(conn, context=context)
                ))).scalars())
            started = {mid: tid for mid, tid in started.items() if tid in visible}
        return {
            "pending": steering.pending_items(session_id),
            "drained": steering.drained(session_id),
            "started": started,
        }

    @app.post("/api/chat/sessions/{session_id}/server-turns/{task_id}/interject")
    async def _api_server_turn_interject(session_id: SessionId, task_id: str, body: dict | None = None):
        """Queue a normal operator interjection into an attended server-originated turn.

        The addressed turn is identified by its durable A2A task id plus the origin chat
        session. The helper rejects stale, terminal, wrong-session, unattended, and
        duplicate submissions without acquiring the graph lock or starting a competing
        turn; accepted text enters the ordinary steering queue.
        """
        from fastapi import HTTPException

        from server.chat import submit_server_turn_interjection

        text = str((body or {}).get("text", "")).strip()
        if not text:
            raise HTTPException(status_code=400, detail="text is required")
        msg_id = str((body or {}).get("id", "")).strip() or None
        return submit_server_turn_interjection(
            session_id, task_id, text, msg_id=msg_id, settings=_coerce_turn_settings(body)
        )

    @app.delete("/api/chat/sessions/{session_id}/steer/{msg_id}")
    async def _api_steer_cancel(session_id: SessionId, msg_id: str):
        """Cancel a still-queued steer before it folds into the turn (the ✕ on a
        pending bubble). ``removed: true`` means it was dropped from the queue and
        the agent never sees it; ``removed: false`` means it had already been
        drained into the running turn (too late — the agent will still act on it)
        or was never queued. The console settles a not-removed steer into the
        thread instead of pretending it never happened."""
        from graph import steering

        removed = steering.dequeue(session_id, msg_id)
        return {"removed": removed, "pending": steering.pending(session_id)}

    @app.get("/api/chat/sessions/{session_id}/delegations")
    async def _api_delegations(session_id: SessionId, request: Request):
        """In-flight foreground subagent delegations for ``session_id`` —
        ``[{"id", "label"}]``. ``id`` is the running ``task`` tool-call id; the
        console surfaces a Cancel affordance on each running ``task`` card and this
        is the authoritative list that affordance acts on."""
        from graph import delegations

        await _guard_session_read(session_id, request)
        return {"running": delegations.running_items(session_id)}

    @app.post("/api/chat/sessions/{session_id}/delegations/{delegation_id}/cancel")
    async def _api_delegation_cancel(session_id: SessionId, delegation_id: str):
        """Abort ONE running foreground delegation (the Stop on a running ``task``
        card) — cancels just that subagent, NOT the whole turn: the lead continues
        with a 'cancelled' result. Contrast the composer Stop, which A2A-CancelTasks
        the entire turn. ``cancelled: false`` means the delegation already finished,
        was already cancelling, or was never running (too late / nothing to do)."""
        from graph import delegations

        cancelled = delegations.cancel(session_id, delegation_id)
        return {"cancelled": cancelled, "running": delegations.running(session_id)}

    # --- Directive ledger (ADR 0127 D6) ------------------------------------
    # The operator's view of what the agent holds as standing approval in a chat, and the
    # way to create, edit or withdraw one. Agent tools and the `/directives` chat
    # command share the same ledger; legacy scoped GET/DELETE remain available.
    @app.post("/api/directives", status_code=201)
    async def _api_create_directive(body: DirectiveCreateRequest):
        from graph.directives import DirectiveError, directive_store

        try:
            d = await asyncio.to_thread(directive_store().record, **body.model_dump(), author="operator")
        except DirectiveError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"directive": d.to_dict()}

    def _directive_ledger(session_id: str | None, instance_wide: bool) -> str:
        """Which ledger a by-id directive request addresses: exactly one of
        ``?session_id=`` (that chat's) or ``?instance_wide=true`` (the instance-wide one,
        ADR 0135 D13). Returns the session id ("" for the instance ledger); 422 otherwise."""
        if instance_wide == bool(session_id):
            raise HTTPException(
                status_code=422, detail="give exactly one of session_id (a chat's directive) or instance_wide=true"
            )
        return session_id or ""

    @app.get("/api/directives")
    async def _api_instance_directives(status: str | None = None):
        """The instance-wide directives (ADR 0135 D13), oldest first — the same
        ``{"directives": [...], "in_force": N}`` shape as a chat's list, with the same
        ``?status=`` filter. A chat's own directives stay on
        ``/api/chat/sessions/{id}/directives``."""
        from graph.directives import STATUSES, directive_store

        if status is not None and status not in STATUSES:
            raise HTTPException(status_code=400, detail=f"status must be one of {', '.join(STATUSES)}")
        items = await asyncio.to_thread(lambda: directive_store().list("", instance_wide=True))
        in_force = sum(1 for d in items if d.in_force)
        if status is not None:
            items = [d for d in items if d.status == status]
        return {"directives": [d.to_dict() for d in items], "in_force": in_force}

    @app.patch("/api/directives/{directive_id}")
    async def _api_update_directive(
        directive_id: str,
        body: DirectiveUpdateRequest,
        session_id: SessionId | None = None,
        instance_wide: bool = False,
    ):
        """The session query parameter scopes the id (``?instance_wide=true`` instead for an
        instance-wide directive); the body only edits scope/conditions."""
        from graph.directives import DirectiveClosed, DirectiveNotFound, directive_store

        session_id = _directive_ledger(session_id, instance_wide)
        try:
            d = await asyncio.to_thread(
                directive_store().update,
                session_id,
                directive_id,
                **body.model_dump(exclude_unset=True),
                instance_wide=instance_wide,
            )
        except DirectiveNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except DirectiveClosed as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"directive": d.to_dict()}

    @app.post("/api/directives/{directive_id}/withdraw")
    async def _api_withdraw_directive(
        directive_id: str,
        session_id: SessionId | None = None,
        reason: str | None = None,
        instance_wide: bool = False,
    ):
        """Withdraw one directive as the operator: a chat's (``?session_id=``) or an
        instance-wide one (``?instance_wide=true``), which then stops rendering for every
        chat and unattended turn."""
        session_id = _directive_ledger(session_id, instance_wide)
        if not instance_wide:
            return await _api_revoke_directive(session_id, directive_id, reason)
        from graph.directives import STATUS_REVOKED, DirectiveClosed, DirectiveNotFound, directive_store

        try:
            d = await asyncio.to_thread(
                directive_store().close,
                "",
                directive_id,
                status=STATUS_REVOKED,
                reason=(reason or "").strip() or "revoked by the operator",
                closed_by="operator",
                instance_wide=True,
            )
        except DirectiveNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except DirectiveClosed as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        # Same withdrawal note as a chat directive (#4861), in the chat the order was given
        # in — its transcript still carries the operator's original words. An instance-wide
        # directive outlives that chat, so skip the note once the chat is gone: appending
        # would write a message into a deleted thread. Best effort, like the note itself.
        try:
            origin_known = bool(d.session_id) and await session_summary(d.session_id) is not None
        except Exception:  # noqa: BLE001 — bookkeeping must never fail a good withdraw
            log.warning("[chat] could not check the origin chat of directive %s", d.id, exc_info=True)
            origin_known = False
        if origin_known:
            from server.chat import record_directive_withdrawal

            await record_directive_withdrawal(d.session_id, d, (reason or "").strip())
        return {"directive": d.to_dict()}

    @app.get("/api/chat/sessions/{session_id}/directives")
    async def _api_directives(session_id: SessionId, request: Request, status: str | None = None):
        """This chat's directives, oldest first — ``{"directives": [...], "in_force": N}``.
        ``?status=in_force|fulfilled|revoked`` narrows the list. A chat with none answers
        an empty list, not 404: the ledger is per chat and starts empty."""
        from graph.directives import STATUSES, directive_store

        await _guard_session_read(session_id, request)
        if status is not None and status not in STATUSES:
            raise HTTPException(status_code=400, detail=f"status must be one of {', '.join(STATUSES)}")
        items = await asyncio.to_thread(directive_store().list, session_id)
        await _guard_session_read(session_id, request)
        in_force = sum(1 for d in items if d.in_force)
        if status is not None:
            items = [d for d in items if d.status == status]
        return {"directives": [d.to_dict() for d in items], "in_force": in_force}

    @app.delete("/api/chat/sessions/{session_id}/directives/{directive_id}")
    async def _api_revoke_directive(session_id: SessionId, directive_id: str, reason: str | None = None):
        """Revoke one directive as the operator (``closed_by: "operator"``). 404 when this
        chat holds no directive with that id — another chat's id included; 409 when it is
        already fulfilled or revoked. Answers the closed directive."""
        from graph.directives import STATUS_REVOKED, DirectiveClosed, DirectiveNotFound, directive_store

        try:
            d = await asyncio.to_thread(
                directive_store().close,
                session_id,
                directive_id,
                status=STATUS_REVOKED,
                reason=(reason or "").strip() or "revoked by the operator",
                closed_by="operator",
            )
        except DirectiveNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except DirectiveClosed as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        # The revoke succeeded (never on the 404/409 above). Append one operator-originated
        # withdrawal note to the chat thread so a compaction carries it next to the original
        # approval (ADR 0127 D3, #4861). Pass the raw `reason` query param — a blank one adds
        # no suffix and the stored default "revoked by the operator" never appears. Best
        # effort: a failed append is logged inside and never turns a good revoke into an error.
        from server.chat import record_directive_withdrawal

        await record_directive_withdrawal(session_id, d, (reason or "").strip())
        return {"directive": d.to_dict()}

    # Goal-mode read/clear moved to the canonical plural `/api/goals*` in
    # operator_api/routes.py (D4 dedupe, ADR 0075): `GET /api/goals` (list),
    # `GET /api/goals/{session_id}` (one), `DELETE /api/goals/{session_id}` (clear).
    # The singular `/api/goal/{session_id}` duplicates were retired here.

    # --- Health / readiness (ADR 0010) -------------------------------------
    # Reflects whether the graph actually compiled — the only readiness signal
    # in the 'none' tier (no UI to eyeball). 503 until ready, for k8s probes.
    # Both states include the public package version and monotonic uptime_s.
    @app.get("/healthz", include_in_schema=False)
    async def _healthz():
        from graph.config_io import is_setup_complete

        ready = STATE.graph is not None
        return JSONResponse(
            {
                "ok": ready,
                "graph_compiled": ready,
                "setup_complete": is_setup_complete(),
                "ui": ui,
                "version": package_version(),
                "uptime_s": int(time.monotonic() - _PROCESS_STARTED_AT),
                # Surface the active model so eval reports can be tagged with the
                # model under test without guessing (evals.runner auto-detects).
                "model": STATE.graph_config.model_name if STATE.graph_config else None,
            },
            status_code=200 if ready else 503,
        )

    # --- OpenAI-compatible chat completions --------------------------------
    # Lets this agent be registered as a model in the LiteLLM gateway /
    # OpenWebUI without any protocol adapter.
    @app.post("/v1/chat/completions")
    async def _openai_chat_completions(req: dict, request: Request):
        """OpenAI-compatible chat completion over one agent turn.

        Non-streaming ``finish_reason`` semantics (#2234): ``"stop"`` means the
        turn ended at its natural synthesis point and the message is the final
        answer; ``"length"`` (the OpenAI value for "ran into a limit") means the
        turn was cut off by a hard-stop — LangGraph ``recursion_limit`` or the
        tool loop's ``max_iterations`` — so the content is the last thing said
        mid-turn, NOT a completed answer, and a stateless driver must not treat
        it as one. Detection reads the thread's checkpointed state (see
        ``_v1_finish_reason``). The non-streaming message carries only the LAST
        assistant message of the turn — intermediate narrations between tool
        calls are never joined in. The streaming path is unchanged.

        **Session continuity (#2119).** Pin a session with ``session_id`` in the
        body, an ``X-Session-Id`` header, or the OpenAI ``user`` field (that
        precedence) and consecutive requests resume the same context — so a
        multi-turn workflow (plan → review → execute) doesn't re-scout from
        scratch every turn. Omit all three and you get a fresh, unique session
        per request, as before. See ``_v1_session_id``.

        **Disconnect semantics (#2119).** Defined, where they used to be
        undefined: the turn is NOT cancelled when the HTTP client goes away. It
        runs to completion server-side and is checkpointed against its session
        (see ``_run_v1_turn``). So a caller whose read timeout fired reconnects
        with the SAME session key and finds the finished work already in
        context, instead of re-running it — which only works if the session was
        pinned, the other half of why continuity matters here.

        **Failure semantics (#2578).** A turn that raises returns an OpenAI-shaped
        ``{"error": {...}}`` body with a non-2xx status — 429 mirrored, any other
        upstream HTTP failure or an unreachable gateway as 502 (#3946), an internal
        fault as 500 (see
        ``_v1_error_response``). It used to answer 200 with the exception text as the
        assistant's content and ``finish_reason: "stop"``, so an SDK client counted a
        hard auth failure as a successful completion."""
        # Malformed input is an OpenAI-shaped 400 (#3929). It used to return a Flask-style
        # `(body, 400)` tuple, which FastAPI serialised as a 200 `[{…}, 400]`, and a
        # non-list `messages` raised AttributeError → plain-text 500.
        messages = req.get("messages", [])
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            return _v1_invalid_request("'messages' must be an array of message objects", param="messages")
        user_msgs = [m for m in messages if m.get("role") == "user"]
        if not user_msgs:
            return _v1_invalid_request("No user message provided", param="messages")
        prompt, images = _split_openai_content(user_msgs[-1].get("content", ""))
        session_id = _v1_session_id(req, request)
        stream = req.get("stream", False)

        # Honor the OpenAI `model` field as a per-request override — unless it's
        # this agent's own advertised id (the default model from /v1/models), in
        # which case use the configured default. Lets an OpenAI client target a
        # specific gateway model.
        req_model = (req.get("model") or "").strip()
        model = req_model if req_model and req_model != agent_name() else None

        # Incognito (ADR 0069): opt-in per request via an `incognito` field (OpenAI
        # clients pass it through `extra_body`). Off by default — unchanged behavior —
        # so a programmatic caller (e.g. an eval/benchmark harness) can run a turn with
        # no memory injection, persistence, or harvest, for reproducible, uncontaminated
        # runs. A2A and /api/chat already expose this; /v1 was the gap.
        incognito = bool(req.get("incognito", False))

        # Files a tool attaches to this answer (#4252, `graph.sdk.attach_file`): armed for the
        # turn's context — `_run_v1_turn`'s task copies it, sharing the one list — then read
        # back as absolute links. /v1 has no file part, so they ride the content (+ a field).
        from infra import media as _media

        _files_token = _media.begin_turn_files()
        try:
            result = await _run_v1_turn(
                prompt, session_id, model=model, incognito=incognito, images=images or None, origin="v1"
            )
            attachments = _media.close_turn_files()
        finally:
            _media.end_turn_files(_files_token)

        # A turn that raised comes back as an assistant bubble carrying a structured
        # `error` (server.chat.turn_error). Answering 200 with that text as the content
        # made an upstream 401/429 indistinguishable from a real answer (#2578). Checked
        # before the stream branch — nothing has been sent yet, so BOTH modes can still
        # return a proper status rather than an SSE frame the client reads as success.
        turn_err = next((m["error"] for m in result if isinstance(m.get("error"), dict)), None)
        if turn_err:
            return _v1_error_response(turn_err)

        # Joined parts feed the streaming path only (its historical shape); the
        # non-streaming body is rebuilt below from the LAST assistant message.
        parts = [m["content"] for m in result if m.get("role") == "assistant" and m.get("content")]
        content = _v1_deliverable("\n\n".join(parts), attachments)
        created = int(time.time())
        completion_id = f"{agent_name()}-{session_id}"

        # Real token usage, summed from the assistant turn(s) (server.chat._sum_usage
        # already folds every model call — lead + goal continuations + subagents — into the
        # OpenAI `{prompt,completion,total}_tokens` shape). Absent (a short-circuit / older
        # reply) ⇒ zeros, same as before (ADR 0075 D4).
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        for _m in result:
            _u = _m.get("usage")
            if isinstance(_u, dict):
                for _k in usage:
                    usage[_k] += int(_u.get(_k, 0) or 0)

        if stream:
            # OpenAI streams usage only when the client opts in, in a final chunk with
            # empty `choices` (stream_options.include_usage).
            include_usage = bool((req.get("stream_options") or {}).get("include_usage"))

            async def _stream():
                chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": agent_name(),
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "role": "assistant",
                                "content": content,
                                **({"attachments": _v1_attachments(attachments)} if attachments else {}),
                            },
                            "finish_reason": None,
                        }
                    ],
                }
                yield f"data: {json.dumps(chunk)}\n\n"
                done_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": agent_name(),
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                yield f"data: {json.dumps(done_chunk)}\n\n"
                if include_usage:
                    usage_chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": agent_name(),
                        "choices": [],
                        "usage": usage,
                    }
                    yield f"data: {json.dumps(usage_chunk)}\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(_stream(), media_type="text/event-stream")

        # Non-streaming (#2234): the turn's answer is the LAST assistant message
        # ONLY. A limit-terminated turn returns several assistant messages — the
        # earlier ones are mid-loop narrations between tool calls, and joining
        # them presented a fragment as if it were the completed answer.
        final = next((m for m in reversed(result) if m.get("role") == "assistant" and m.get("content")), None)
        content = _v1_deliverable(str(final["content"]) if final else "", attachments)
        message: dict[str, Any] = {"role": "assistant", "content": content}
        if attachments:
            message["attachments"] = _v1_attachments(attachments)
        return {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": agent_name(),
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    # "length" when the turn hit a limit mid-execution; "stop"
                    # only for a clean synthesis (docstring above).
                    "finish_reason": await _v1_finish_reason(session_id),
                }
            ],
            "usage": usage,
        }

    @app.get("/v1/models")
    async def _openai_models():
        return {
            "object": "list",
            "data": [{"id": agent_name(), "object": "model", "created": 1774600000, "owned_by": "protolabs"}],
        }
