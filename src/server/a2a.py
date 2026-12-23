"""A2A surface: agent-card building, skill declarations, per-turn telemetry, and
the executor terminal hook.

Extracted from ``server/__init__.py`` (ADR 0023, phase 2). These functions build
the A2A 1.0 agent card served at ``/.well-known/agent-card.json``, declare the
agent's skills, record a telemetry row per terminal turn, and surface the
Activity thread's answer on the event bus when a turn ends. The a2a-sdk route
wiring itself still lives in ``server.__init__._main`` (it calls these); only the
logic moved here.

``server/__init__.py`` re-exports every public name below so ``server.<symbol>``
keeps resolving for ``_main`` and the test suite. The symbols this module
imports from ``server`` (``agent_name``, ``_event_bus``) are all defined in
``__init__`` before its re-export line, so the import is not a cycle.
"""

import asyncio
import hashlib
import logging
import os
import re
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

from a2a_impl.wire import task_id_from_response
from events import ACTIVITY_CONTEXT, JOB_CONTEXT_PREFIX
from graph.conversation_harvest import _DEFAULT_HISTORY_STORE, resolve_history_store
from graph.output_format import extract_output
from inbox.store import needs_operator_attention
from runtime.state import STATE
from server import _event_bus, agent_name
from server import session_state as _session_state

log = logging.getLogger("protoagent.server")

# Holds the fire-and-forget background-wake/-resume/-index tasks (ADR 0050 Phase 2,
# ADR 0070) so they aren't GC'd mid-flight; the done callback discards each on completion.
_BG_WAKE_TASKS: set = set()

# ADR 0070 D2 — results at or under this size just drain inline; anything bigger is
# also indexed into the history store so the full report stays searchable after
# the drain notification truncates it.
_BG_INDEX_MIN_CHARS = 800

_A2A_ACCEPTED_STATES = {
    "TASK_STATE_SUBMITTED",
    "TASK_STATE_WORKING",
    "TASK_STATE_INPUT_REQUIRED",
    "TASK_STATE_COMPLETED",
    "submitted",
    "working",
    "input-required",
    "input_required",
    "completed",
}


def _background_wake_enabled() -> bool:
    """Whether a finished background job should autonomously wake the agent (ADR 0050
    Phase 2). On by default; ``BACKGROUND_WAKE=0`` opts out (parity with
    ``BACKGROUND_DISABLED``)."""
    return os.environ.get("BACKGROUND_WAKE", "1").strip().lower() not in ("0", "false", "no")


def _background_auto_resume_enabled() -> bool:
    """Whether a finished background job push-resumes its origin session (ADR 0070 D1).
    Config ``background.auto_resume``; default on. ``false`` restores pull-only delivery
    (the drain on the origin session's next manual turn)."""
    cfg = STATE.graph_config
    return bool(getattr(cfg, "background_auto_resume", True)) if cfg is not None else True


def _a2a_result_state(payload: dict) -> str:
    """Best-effort extraction of task state from an A2A response frame.

    The SDK has returned both bare Task payloads and ``{"task": Task}`` envelopes in
    different A2A paths, so accept either shape. A missing state is deliberately not an
    acceptance signal: the caller is about to mark a durable inbox item delivered.
    """
    result = payload.get("result")
    if not isinstance(result, dict):
        return ""
    status_update = result.get("statusUpdate")
    if isinstance(status_update, dict):
        status = status_update.get("status")
        if isinstance(status, dict):
            return str(status.get("state") or "")
    task = result.get("task")
    if isinstance(task, dict):
        result = task
    status = result.get("status")
    if not isinstance(status, dict):
        return ""
    return str(status.get("state") or "")


def _a2a_send_accepted(payload: dict) -> bool:
    """Whether an A2A response proves the A2A layer owns the turn."""
    if payload.get("error"):
        return False
    return _a2a_result_state(payload) in _A2A_ACCEPTED_STATES


def _inbox_execution_identity(item: dict) -> dict:
    """The durable per-item execution identity an inbox fire runs under (ADR 0129).

    Read-or-assign from the inbox store, so the first delivery and every retry (the
    startup recovery drain included) present the same isolated ``job:`` context and the
    same message id — the A2A layer then joins the already-accepted turn instead of
    running the item twice. When the store can't assign one (no store wired, a read
    failure), fall back to a fresh ephemeral pair: still an isolated job session, never
    the shared Activity context — Activity stays a summary/feed surface.
    """
    from uuid import uuid4

    store = getattr(STATE, "inbox_store", None)
    item_id = item.get("id")
    if store is not None and item_id is not None:
        try:
            return store.execution_identity(int(item_id))
        except Exception:  # noqa: BLE001 — a bookkeeping failure must not lose the delivery
            log.exception("[inbox] could not read the durable execution identity for item %s", item_id)
    return {"context_id": f"{JOB_CONTEXT_PREFIX}{uuid4()}", "message_id": str(uuid4()), "task_id": ""}


def _record_inbox_acceptance(item: dict, task_id: str) -> None:
    """Persist the accepted task handle on the item's execution identity. Best-effort."""
    store = getattr(STATE, "inbox_store", None)
    if store is None or item.get("id") is None or not task_id:
        return
    try:
        store.record_execution_acceptance(int(item["id"]), task_id)
    except Exception:  # noqa: BLE001 — acceptance already watched in-process; identity stays stable
        log.exception("[inbox] could not record acceptance for item %s", item.get("id"))


# An inbox item that waited longer than this before delivery is prefixed with a one-line
# age note (#5241). On restart, now-recovery drains items that may be more than a day old;
# without the note the agent reads a stale `next`/`later` item as a current instruction and
# can act against newer standing arrangements that have since replaced it.
_INBOX_LATE_DELIVERY_THRESHOLD = timedelta(hours=1)


def _inbox_late_delivery_notice(created_at: Any, *, now: datetime | None = None) -> str | None:
    """A one-line staleness note for an inbox item queued at ``created_at``, or ``None``.

    Returns the prefix line only when the item has waited strictly longer than
    ``_INBOX_LATE_DELIVERY_THRESHOLD``; returns ``None`` when it is within the threshold, or
    when ``created_at`` is missing or unparseable (the item is then delivered unchanged and
    nothing raises). The line names the queued time in UTC and how many whole hours late the
    delivery is, and warns that newer instructions may supersede it. Pure (no I/O) so it is
    unit-testable."""
    if not isinstance(created_at, str) or not created_at.strip():
        return None
    try:
        queued = datetime.fromisoformat(created_at.strip())
    except ValueError:
        return None
    if queued.tzinfo is None:
        queued = queued.replace(tzinfo=UTC)
    queued = queued.astimezone(UTC)
    now = now or datetime.now(UTC)
    late = now - queued
    if late <= _INBOX_LATE_DELIVERY_THRESHOLD:
        return None
    hours = int(late.total_seconds() // 3600)
    return (
        f"[Queued {queued.strftime('%Y-%m-%d %H:%M UTC')} — delivered {hours}h late. "
        "Newer instructions may replace it; check before acting.]"
    )


async def _fire_activity_from_inbox(item: dict) -> bool:
    """Self-A2A fire for a newly received now-priority inbox item.

    This lives in ``server`` rather than ``operator_api`` because the acceptance
    check is server/A2A protocol knowledge. Returns True only once the self-POST is
    accepted as an owned turn; HTTP reachability, JSON-RPC errors, explicit failed
    states, and missing task evidence are all refusal/failure for inbox delivery
    purposes.

    ADR 0129: the turn executes on the item's own durable ``job:`` session — never the
    shared Activity thread, which is now a summary/feed surface — and every delivery
    attempt reuses the item's stable message identity, so a retry after an uncertain
    send joins the accepted turn (the A2A layer dedups on ``(contextId, messageId)``)
    instead of processing the item twice. Item provenance (origin/inbox_id/source/
    priority) is unchanged on the wire.
    """
    import httpx

    from a2a_impl.auth import self_invocation_headers

    identity = _inbox_execution_identity(item)
    mid = identity["message_id"]
    # A late-delivered item (restart recovery can drain day-old pages) gets a one-line age
    # note so the agent weighs it against newer instructions instead of treating it as
    # current (#5241). The note prefixes only the wire TEXT — the message identity
    # (``mid``/``contextId``) is unchanged, so dedup still joins an already-accepted turn.
    created_at = item.get("created_at")
    notice = _inbox_late_delivery_notice(created_at)
    message_text = f"{notice}\n\n{item['text']}" if notice else item["text"]
    body = {
        "jsonrpc": "2.0",
        "id": mid,
        "method": "SendMessage",
        "params": {
            # Answer on ACCEPTANCE (the SUBMITTED task), not on completion (#5106). The
            # acceptance check below already treats SUBMITTED/WORKING as owned; without
            # this flag the SDK held the response until the turn ended. The turn keeps
            # running in the background, exactly like a scheduler fire — on its own
            # isolated session, so it no longer queues behind the Activity thread either.
            "configuration": {"returnImmediately": True},
            "message": {
                "role": "ROLE_USER",
                "parts": [{"text": message_text}],
                "messageId": mid,
                "contextId": identity["context_id"],
                "metadata": {
                    "origin": "inbox",
                    "inbox_id": item.get("id"),
                    "inbox_source": item.get("source", ""),
                    "priority": item.get("priority", "now"),
                    "created_at": created_at,
                },
            },
        },
    }
    headers = {"Content-Type": "application/json", "A2A-Version": A2A_PROTOCOL_VERSION}
    headers.update(self_invocation_headers())
    app = getattr(STATE, "fastapi_app", None)
    base_url = f"http://127.0.0.1:{STATE.active_port}"
    client_kwargs = {"timeout": 30}
    if app is not None:
        client_kwargs.update({"transport": httpx.ASGITransport(app=app), "base_url": base_url})
        url = "/a2a"
    else:
        url = f"{base_url}/a2a"
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            r = await client.post(url, headers=headers, json=body)
        if r.status_code >= 400:
            log.warning(
                "[inbox] now-fire rejected for item %s: HTTP %d %s",
                item.get("id"),
                r.status_code,
                r.text[:200],
            )
            return False
        ctype = r.headers.get("content-type", "")
        if not ctype.startswith("application/json"):
            log.warning(
                "[inbox] now-fire rejected for item %s: non-JSON A2A response %s %s",
                item.get("id"),
                ctype or "<missing-content-type>",
                r.text[:200],
            )
            return False
        payload = r.json()
        if _a2a_send_accepted(payload):
            # Accepted is not finished (#5106): the turn runs in the background now, so
            # watch it and give the item back to the pull queue if the turn fails.
            task_id = task_id_from_response(payload)
            # Durable acceptance record (ADR 0129): a later retry sees the item already
            # owns a turn and, reusing the same message identity, joins it.
            _record_inbox_acceptance(item, task_id)
            _watch_inbox_turn(task_id, item)
            return True
        err = payload.get("error")
        state = _a2a_result_state(payload)
        if err:
            log.warning("[inbox] now-fire rejected for item %s: %s", item.get("id"), err)
        elif state:
            log.warning("[inbox] now-fire not accepted for item %s: task state %s", item.get("id"), state)
            # A terminal non-accepted state proves THIS identity's invocation already
            # settled — a dedup echo of a dead task (e.g. the turn failed during a
            # restart, before the in-process watch could retire it). Retire the identity
            # so the restored item's next delivery runs as a fresh invocation instead of
            # joining the dead task forever (ADR 0129). An UNCERTAIN send keeps it.
            if state.lower().removeprefix("task_state_") in ("failed", "rejected", "canceled", "cancelled"):
                _retire_inbox_execution(item.get("id"))
        else:
            log.warning("[inbox] now-fire rejected for item %s: A2A response had no task status", item.get("id"))
        return False
    except Exception:
        log.exception("[inbox] now-fire failed for item %s", item.get("id"))
        return False


def _inbox_batch_snapshot(members: list[dict], *, now: datetime | None = None) -> dict:
    """The frozen dispatch snapshot of a batched inbox turn (ADR 0129 amendment, #5519):
    one message text holding every member's full text — labelled by inbox id in
    ascending id order, each with its queued time and its own late-delivery notice —
    plus the batch's wire metadata. Persisted with the binding, so a retry re-sends
    exactly this (the A2A layer dedups on the identity, not the text)."""
    ordered = sorted(members, key=lambda m: int(m["id"]))
    first = ordered[0]
    source = str(first.get("source") or "")
    priority = str(first.get("priority") or "now")
    ids = [int(m["id"]) for m in ordered]
    header = (
        f"{len(ordered)} inbox items arrived together"
        + (f" from {source}" if source else "")
        + f" (priority {priority}). Read them all, then respond ONCE to the group — "
        "not once per item."
    )
    sections = [header]
    for m in ordered:
        created_at = m.get("created_at")
        label = f"--- Inbox item {m['id']}" + (f" (queued {created_at})" if created_at else "") + " ---"
        notice = _inbox_late_delivery_notice(created_at, now=now)
        body = f"{notice}\n\n{m['text']}" if notice else str(m["text"])
        sections.append(f"{label}\n{body}")
    return {
        "text": "\n\n".join(sections),
        "metadata": {
            "origin": "inbox",
            "inbox_source": source,
            "priority": priority,
            "inbox_ids": ids,
            # Stable representative for singular attribution consumers; inbox_ids
            # remains the authoritative full membership.
            "inbox_id": ids[0],
            "created_at": first.get("created_at"),
        },
    }


async def _fire_activity_from_inbox_batch(members: list[dict], binding: dict | None = None) -> bool:
    """Self-A2A fire for a GROUP of claimed inbox items as ONE turn (ADR 0129 amendment).

    ``members`` are the claimed rows of one same-source/priority/origin group. With no
    ``binding`` the batch is new: its snapshot is composed and the membership frozen
    under one deterministic identity on every member's ``inbox_executions`` row
    (:meth:`InboxStore.bind_batch_identity`); an aborted binding (a claim changed, a
    member got bound meanwhile) sends nothing and returns False. With a ``binding``
    (a prior send of this frozen set was uncertain) the persisted snapshot is re-sent
    under the SAME ``(contextId, messageId)`` so the A2A layer joins the accepted turn.

    Returns True only on accepted ownership, recording the task handle on the batch and
    every member and watching the turn for a later failure. A terminal failed dedup echo
    retires the whole batch identity (one settlement); an uncertain send keeps it."""
    import httpx

    from a2a_impl.auth import self_invocation_headers

    store = getattr(STATE, "inbox_store", None)
    if store is None or not members:
        return False
    if binding is None:
        binding = store.bind_batch_identity(members, _inbox_batch_snapshot(members))
        if binding is None:
            log.warning(
                "[inbox] batch binding aborted for items %s (a claim changed or a member was bound)",
                sorted(int(m["id"]) for m in members),
            )
            return False
    ctx = binding["context_id"]
    mid = binding["message_id"]
    ids = list(binding.get("member_ids") or [])
    snapshot = binding.get("snapshot") or {}
    metadata = dict(snapshot.get("metadata") or {})
    metadata.setdefault("origin", "inbox")
    metadata.setdefault("inbox_ids", ids)
    # Older frozen snapshots predate the compatibility attribution key.
    if ids:
        metadata.setdefault("inbox_id", min(ids))
    body = {
        "jsonrpc": "2.0",
        "id": mid,
        "method": "SendMessage",
        "params": {
            "configuration": {"returnImmediately": True},
            "message": {
                "role": "ROLE_USER",
                "parts": [{"text": str(snapshot.get("text") or "")}],
                "messageId": mid,
                "contextId": ctx,
                "metadata": metadata,
            },
        },
    }
    headers = {"Content-Type": "application/json", "A2A-Version": A2A_PROTOCOL_VERSION}
    headers.update(self_invocation_headers())
    app = getattr(STATE, "fastapi_app", None)
    base_url = f"http://127.0.0.1:{STATE.active_port}"
    client_kwargs = {"timeout": 30}
    if app is not None:
        client_kwargs.update({"transport": httpx.ASGITransport(app=app), "base_url": base_url})
        url = "/a2a"
    else:
        url = f"{base_url}/a2a"
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            r = await client.post(url, headers=headers, json=body)
        if r.status_code >= 400:
            log.warning("[inbox] batch now-fire rejected for items %s: HTTP %d %s", ids, r.status_code, r.text[:200])
            return False
        if not r.headers.get("content-type", "").startswith("application/json"):
            log.warning("[inbox] batch now-fire rejected for items %s: non-JSON A2A response", ids)
            return False
        payload = r.json()
        if _a2a_send_accepted(payload):
            task_id = task_id_from_response(payload)
            if task_id:
                try:
                    store.record_batch_acceptance(ctx, task_id)
                except Exception:  # noqa: BLE001 — the identity is stable; a retry joins it anyway
                    log.exception("[inbox] could not record acceptance for batch %s", ids)
            _watch_inbox_batch_turn(task_id, ctx, ids, members)
            return True
        err = payload.get("error")
        state = _a2a_result_state(payload)
        if err:
            log.warning("[inbox] batch now-fire rejected for items %s: %s", ids, err)
        elif state:
            log.warning("[inbox] batch now-fire not accepted for items %s: task state %s", ids, state)
            # A terminal dedup echo proves this batch's invocation already died: retire the
            # whole batch identity once, so the restored members run fresh (ADR 0129).
            if state.lower().removeprefix("task_state_") in ("failed", "rejected", "canceled", "cancelled"):
                try:
                    store.retire_batch(ctx)
                except Exception:  # noqa: BLE001 — members still restore; pull fallback remains
                    log.exception("[inbox] could not retire batch identity for items %s", ids)
        else:
            log.warning("[inbox] batch now-fire rejected for items %s: A2A response had no task status", ids)
        return False
    except Exception:
        log.exception("[inbox] batch now-fire failed for items %s", ids)
        return False


# ── an accepted now-item whose turn then fails is restored (#5106) ─────────────
#
# The now-fire answers on acceptance, so its turn's outcome arrives later, at the
# executor's terminal hook (`_a2a_terminal`). Only a turn that ENDED badly gives its item
# back — `check_inbox` is the fallback delivery path, exactly as for a fire that was never
# accepted. Keyed by task id; each entry is consumed once, so an item is restored at most
# once per fire. A terminal that lands before the watch is registered (a turn that fails
# instantly) is remembered briefly in `_INBOX_EARLY_TERMINALS` and settled at registration.

_INBOX_TURN_WATCH: dict[str, dict] = {}
# Items whose turn failed before their delivered mark was written (the startup-recovery
# path marks delivered only AFTER the fire is accepted, so an instantly failing turn can
# settle first). The restore is OWED: the caller settles it right after its mark lands
# (``settle_owed_inbox_restore``), so a later "delivered" write can never bury a failure.
# Every restore runs under ``_INBOX_RESTORE_LOCK`` so the two orders cannot interleave.
_INBOX_RESTORE_OWED: dict[int, tuple[dict, str]] = {}
_INBOX_RESTORE_LOCK = threading.Lock()
_INBOX_EARLY_TERMINALS: dict[str, str] = {}
# A watch FIFO-evicted from _INBOX_TURN_WATCH stays reachable here so its turn's later
# terminal can still restore the item. Without it, an evicted watch's failure landed in
# _INBOX_EARLY_TERMINALS keyed for a registration that already happened and never repeats,
# was never consumed, and the now-item stayed marked delivered though its turn failed
# (#5126). Bounded like the watch table itself.
_INBOX_EVICTED_WATCH: dict[str, dict] = {}
_INBOX_WATCH_MAX = 1024
_INBOX_RESTORE_STATES = {"failed", "canceled", "rejected"}


def _watch_inbox_turn(task_id: str, item: dict) -> None:
    if not task_id or item.get("id") is None:
        return
    early = _INBOX_EARLY_TERMINALS.pop(task_id, None)
    if early is not None:
        _settle_inbox_turn(item, early)
        return
    _INBOX_TURN_WATCH[task_id] = item
    while len(_INBOX_TURN_WATCH) > _INBOX_WATCH_MAX:
        evicted_id = next(iter(_INBOX_TURN_WATCH))
        # Keep the evicted item reachable (not dropped) so its turn's later terminal can
        # still restore it; the evicted map is bounded the same way.
        _INBOX_EVICTED_WATCH[evicted_id] = _INBOX_TURN_WATCH.pop(evicted_id)
        while len(_INBOX_EVICTED_WATCH) > _INBOX_WATCH_MAX:
            _INBOX_EVICTED_WATCH.pop(next(iter(_INBOX_EVICTED_WATCH)))


def _watch_inbox_batch_turn(task_id: str, context_id: str, member_ids: list[int], members: list[dict]) -> None:
    """Watch a batched turn: ONE entry tracking every frozen member, so a turn that later
    fails restores each of them (and retires the batch identity once). Members not
    claimed by this pass are read back from the store for their restore badge."""
    if not task_id:
        return
    by_id = {int(m["id"]): m for m in members if m.get("id") is not None}
    store = getattr(STATE, "inbox_store", None)
    tracked: list[dict] = []
    for item_id in member_ids or sorted(by_id):
        row = by_id.get(int(item_id))
        if row is None and store is not None:
            try:
                row = store.get(int(item_id))
            except Exception:  # noqa: BLE001 — a bare id still restores the member
                row = None
        tracked.append({**(row or {"id": int(item_id)}), "_inbox_context_id": context_id})
    _watch_inbox_turn(task_id, {"id": f"batch:{context_id}", "_inbox_batch_members": tracked})


def _inbox_turn_ended(outcome) -> None:
    """Terminal-hook half of the watch: settle the watched now-item for this task."""
    if str(getattr(outcome, "origin", "") or "") != "inbox":
        return
    task_id = str(getattr(outcome, "task_id", "") or "")
    if not task_id:
        return
    state = str(getattr(outcome, "state", "") or "")
    item = _INBOX_TURN_WATCH.pop(task_id, None)
    if item is None:
        # An evicted watch keeps its restore: a terminal for it must still settle, never
        # fall through to the early-terminal map (which only a future registration reads,
        # and an evicted item is already past registration) (#5126).
        item = _INBOX_EVICTED_WATCH.pop(task_id, None)
    if item is None:
        # Not registered yet (or not a now-fire of ours): remember it for registration.
        _INBOX_EARLY_TERMINALS[task_id] = state
        while len(_INBOX_EARLY_TERMINALS) > _INBOX_WATCH_MAX:
            _INBOX_EARLY_TERMINALS.pop(next(iter(_INBOX_EARLY_TERMINALS)))
        return
    _settle_inbox_turn(item, state)


def _settle_inbox_turn(item: dict, state: str) -> None:
    if state not in _INBOX_RESTORE_STATES:
        return
    # A batched turn's watch tracks every member: each is restored on its own (its own
    # owed-restore ordering), and the shared identity is retired once.
    targets = item.get("_inbox_batch_members") or [item]
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _restore_inbox_items(targets, state)
        return
    t = loop.create_task(asyncio.to_thread(_restore_inbox_items, targets, state))
    _BG_WAKE_TASKS.add(t)
    t.add_done_callback(_BG_WAKE_TASKS.discard)


def _retire_inbox_execution(item_id, context_id: str | None = None) -> None:
    """Retire a restored item's execution identity (ADR 0129): its invocation settled
    terminally, so the next delivery is a NEW invocation under a fresh identity — the
    retired one would only dedup into the dead task. A batch member retires its whole
    batch; ``context_id`` (a batch watch knows it) scopes the retire to that binding so
    a late settlement never clears a newer one. Best-effort; never raises."""
    store = getattr(STATE, "inbox_store", None)
    retire = getattr(store, "retire_execution", None)
    if not callable(retire) or item_id is None:
        return
    try:
        if context_id:
            retire(int(item_id), context_id=context_id)
        else:
            retire(int(item_id))
    except Exception:  # noqa: BLE001 — the item is already pending; retry still falls back to pull
        log.exception("[inbox] could not retire the execution identity for item %s", item_id)


def _restore_inbox_items(items: list[dict], state: str) -> None:
    for item in items:
        _restore_inbox_item(item, state)


def _restore_inbox_item(item: dict, state: str) -> None:
    """Un-deliver the item so `check_inbox` hands it to a later turn, and badge it the
    way an unfired item is badged. Best-effort; never raises."""
    store = getattr(STATE, "inbox_store", None)
    if store is None:
        return
    with _INBOX_RESTORE_LOCK:
        try:
            restored = store.mark_pending([item["id"]])
        except Exception:  # noqa: BLE001
            log.exception("[inbox] could not restore now-item %s after its turn %s", item.get("id"), state)
            return
        if not restored:
            # Not delivered (yet): owe the restore to the delivered mark that follows.
            _INBOX_RESTORE_OWED[int(item["id"])] = (item, state)
            while len(_INBOX_RESTORE_OWED) > _INBOX_WATCH_MAX:
                _INBOX_RESTORE_OWED.pop(next(iter(_INBOX_RESTORE_OWED)))
            return
        _INBOX_RESTORE_OWED.pop(int(item["id"]), None)
        # The watched turn ended terminally (that is what put us here): the identity is
        # settled, so retire it — the restored item retries as a fresh invocation.
        _retire_inbox_execution(item.get("id"), item.get("_inbox_context_id"))
    _badge_restored(item, state)


def settle_owed_inbox_restore(item_id: int) -> bool:
    """Call right after marking a fired now-item delivered: if its turn already failed,
    un-deliver it now. Returns whether it was restored. Sync (sqlite); never raises."""
    store = getattr(STATE, "inbox_store", None)
    if store is None:
        return False
    with _INBOX_RESTORE_LOCK:
        owed = _INBOX_RESTORE_OWED.pop(int(item_id), None)
        if owed is None:
            return False
        item, state = owed
        try:
            restored = store.mark_pending([item["id"]])
        except Exception:  # noqa: BLE001
            log.exception("[inbox] could not restore now-item %s after its turn %s", item_id, state)
            return False
        if restored:
            # Same retire as _restore_inbox_item: the owed restore proves the turn ended
            # terminally, so the next delivery must be a fresh invocation (ADR 0129).
            _retire_inbox_execution(item.get("id"), item.get("_inbox_context_id"))
    if restored:
        _badge_restored(item, state)
    return bool(restored)


def _badge_restored(item: dict, state: str) -> None:
    log.warning("[inbox] now-item %s: its Activity turn %s — restored to the pending queue", item.get("id"), state)
    try:
        _event_bus.publish(
            "inbox.item",
            {
                "id": item["id"],
                "priority": item.get("priority") or "now",
                "source": item.get("source") or "",
                "text": item.get("text") or "",
                "delivery": item.get("delivery") or "",
                "session": item.get("target_session") or "",
                # A restored page is queued for retry-when-free, not an operator alert —
                # only an operator-class page (a declared needs_human, or a known
                # operator-class source like a board block page) may raise Needs-you.
                "needs_human": needs_operator_attention(item),
            },
        )
    except Exception:  # noqa: BLE001
        log.debug("[inbox] restore badge publish failed", exc_info=True)


# The real hook advertises batch support (ADR 0129 amendment, #5519): the recovery pass
# groups same-source claims into one turn only through a hook that carries
# ``deliver_batch``; a substituted per-item hook keeps strictly per-item delivery.
_fire_activity_from_inbox.deliver_batch = _fire_activity_from_inbox_batch


def install_inbox_now_delivery() -> None:
    """Register the server-owned now-inbox delivery hook for operator handlers."""
    STATE.inbox_now_delivery = _fire_activity_from_inbox


install_inbox_now_delivery()


def _should_auto_resume(job) -> bool:
    """The ADR 0070 D1 guards: push-resume a completed/failed job into its origin
    session unless the feature is off, the job was canceled (the operator already
    intervened), there is no origin chat session or it is itself a background
    context (no resume chains), or the spawning thread was incognito (no memory
    trail — the report still drains normally)."""
    if job.status == "canceled":
        return False
    origin = job.origin_session or ""
    if not origin or origin.startswith("background:"):
        return False
    if getattr(job, "origin_incognito", False):
        return False
    return _background_auto_resume_enabled()


def _background_wake_text(job) -> str:
    """The stimulus the agent wakes to when a background job finishes."""
    result = job.result or ""
    if len(result) > 4000:
        result = result[:4000] + "\n\n…[truncated]"
    where = f" (you spawned it from session {job.origin_session})" if job.origin_session else ""
    verb = "failed" if job.status == "failed" else "finished"
    return (
        f"A background task you delegated has {verb}{where} — decide whether to act on it.\n\n"
        f"Job: {job.description} [{job.subagent_type}]\n"
        f"Status: {job.status}\n"
        f"Result:\n{result}\n\n"
        "If this calls for follow-up action, take it now. Otherwise acknowledge it briefly "
        "and stop — don't re-run the task."
    )


async def _background_wake(job) -> bool:
    """Wake the agent on a completion by adding a now-priority inbox item (ADR 0050
    Phase 2) — which fires a turn into the Activity thread via the existing inbox→
    Activity path (storm-guarded). Returns whether the fire was dispatched. The Activity
    response surfaces live in the console's Activity feed (server-driven, unlike the
    localStorage chat view)."""
    if STATE.inbox_store is None:
        return False
    from operator_api.console_handlers import _operator_inbox_add

    res = await _operator_inbox_add(
        {
            "text": _background_wake_text(job),
            "priority": "now",
            "source": "background",
            "dedup_key": f"background-wake:{job.id}",
        }
    )
    return bool(res.get("fired"))


def _spawn_background_wake(job) -> None:
    """Schedule the (async) wake fire-and-forget on the running loop. No-op off-loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _go() -> None:
        try:
            await _background_wake(job)
        except Exception:  # noqa: BLE001 — best-effort; never breaks the terminal hook
            log.exception("[background] wake fire failed for %s", getattr(job, "id", "?"))

    t = loop.create_task(_go())
    _BG_WAKE_TASKS.add(t)
    t.add_done_callback(_BG_WAKE_TASKS.discard)


def _spawn_background_resume(mgr, job) -> None:
    """Schedule the push-resume nudge (ADR 0070 D1) fire-and-forget on the running
    loop, batch-aware (#1766). Routes through ``mgr.resume_for_terminal(job)``:

    - a SINGLETON (no batch / batch of one) push-resumes exactly as before;
    - the LAST member of a fan-out fires ONE coalesced batch nudge (siblings' reports
      ride the same drained turn);
    - a non-last member returns ``None`` — HELD, nothing delivered — and we do nothing
      (no wake, no failure); the last member will deliver for the whole batch.

    On a delivered-vs-not bool (singleton or fired batch), a non-delivery falls back to
    the ADR 0050 Phase 2 Activity wake (when enabled) so the completion still reaches the
    agent somewhere. Either way ``notified`` is untouched — the report(s) always drain
    into the origin session, exactly once. No-op off-loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _go() -> None:
        try:
            delivered = await mgr.resume_for_terminal(job)
        except Exception:  # noqa: BLE001 — resume_for_terminal is never-raises by contract; belt and braces
            log.exception("[background] push-resume failed for %s", getattr(job, "id", "?"))
            delivered = False
        if delivered is None:
            return  # held for still-outstanding batch siblings — the last member delivers
        if not delivered and _background_wake_enabled():
            try:
                await _background_wake(job)
            except Exception:  # noqa: BLE001 — best-effort fallback
                log.exception("[background] wake fallback failed for %s", getattr(job, "id", "?"))

    t = loop.create_task(_go())
    _BG_WAKE_TASKS.add(t)
    t.add_done_callback(_BG_WAKE_TASKS.discard)


def _should_index_report(job, *, history_store=_DEFAULT_HISTORY_STORE) -> bool:
    """The ADR 0070 D2 guards: index a *completed* job's report when it is substantial
    (> ``_BG_INDEX_MIN_CHARS`` — smaller results just drain inline), the history
    store is up, and the spawning thread wasn't incognito (no memory trail)."""
    if job is None or job.status != "completed":
        return False
    if getattr(job, "origin_incognito", False):
        return False
    # A CHAINED job — spawned from another background worker's turn — is never
    # indexed: its origin is a disposable worker identity (D3 — worker sessions are
    # never memory), its content flows into the parent worker's own report (which is
    # indexed, or not, under the REAL origin session's rules), and the worker turn
    # runs non-incognito so an incognito root's no-memory-trail contract (ADR 0069
    # D3b) would otherwise leak transitively through the chain.
    if (job.origin_session or "").startswith("background:"):
        return False
    if len(job.result or "") <= _BG_INDEX_MIN_CHARS:
        return False
    return resolve_history_store(history_store) is not None


def _spawn_report_index(job, *, history_store=_DEFAULT_HISTORY_STORE) -> None:
    """Save a full report in history under its origin session (ADR 0070 D2).

    Best-effort; never raises into the terminal hook. No-op off-loop.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _go() -> None:
        try:
            entry_id = await asyncio.to_thread(
                resolve_history_store(history_store).add,
                job.result,
                kind="report",
                session_id=job.origin_session or f"background:{job.id}",
                surface="background",
                heading=f"Background report: {job.description} ({job.id})",
            )
            log.info("[background] indexed report for %s → history entry %s", job.id, entry_id)
        except Exception:  # noqa: BLE001 — indexing is best-effort; jobs.db stays the record
            log.exception("[background] report indexing failed for %s", getattr(job, "id", "?"))

    t = loop.create_task(_go())
    _BG_WAKE_TASKS.add(t)
    t.add_done_callback(_BG_WAKE_TASKS.discard)


def _bearer_configured() -> bool:
    """Whether THIS server requires a bearer — read from the guard that enforces it.

    This used to re-derive the answer from ``A2A_AUTH_TOKEN`` + ``graph_config.auth_token``,
    which is a second derivation of a fact ``a2a_impl.auth`` already owns. It drifted:
    the guard resolves those two sources with its own precedence and can be rotated live
    via ``set_bearer_token``, so a card built from the env could advertise a credential the
    server did not enforce (#2620).

    ``auth.bearer_configured()`` exists for precisely this reason — ADR 0087 D6 learned the
    same lesson from the other side (a client's cached token says nothing about what the
    server accepts). Delegating here means the card, the bind guard and the middleware all
    answer from one place. Safe at every call site: ``auth.install()`` runs before both the
    card build and the bind guard in ``server._main``.
    """
    from a2a_impl import auth

    return auth.bearer_configured()


# Skill declarations (ADR-0006 addendum / #476). A skill MAY declare an
# ``output_schema`` (JSON Schema) + ``result_mime`` — when present, the agent
# enforces the schema via a forced-tool-call finalizer in the executor and emits
# the result as a typed DataPart (``protolabs_a2a.emit_skill_result``), and the
# card advertises the MIME in that skill's ``output_modes``. No schema ⇒ free
# text (today's default). The schema lives HERE (skill config), not on the card
# — ``AgentSkill`` only carries ``output_modes`` (the MIME), per the A2A spec.
#
# This is the TEMPLATE DEFAULT — one free-text placeholder so a fresh clone is
# callable. Forks declare their real skills WITHOUT editing this file (#570):
# either in ``langgraph-config.yaml`` (``a2a.skills: [...]``) or via a plugin
# (``registry.register_a2a_skill(spec)``). ``_resolved_skill_specs()`` merges
# both and falls back here when neither is set.
_SKILL_SPECS: list[dict] = [
    {
        "id": "chat",
        "name": "Chat",
        "description": "General-purpose chat interface. Replace with your agent's real skills.",
        "tags": ["template"],
        "examples": ["hello", "what can you do?"],
        # To make a skill return schema-enforced structured output, add:
        #   "output_schema": {"type": "object", "properties": {...}, "required": [...]},
        #   "result_mime": "application/vnd.protolabs.<your-skill>-v1+json",
    },
]


def _resolved_skill_specs() -> list[dict]:
    """The agent's advertised A2A skills, resolved at runtime (#570) so a fork
    never edits this file. Sources, in order: ``a2a.skills`` from
    ``langgraph-config.yaml`` (``STATE.graph_config.a2a_skills``), then
    plugin-contributed skills (``register_a2a_skill`` → ``STATE.plugin_a2a_skills``).
    Falls back to the template placeholder ``_SKILL_SPECS`` when neither is set,
    so a fresh clone stays callable."""
    cfg = STATE.graph_config
    merged: list[dict] = []
    if cfg is not None:
        merged.extend(getattr(cfg, "a2a_skills", None) or [])
    merged.extend(getattr(STATE, "plugin_a2a_skills", None) or [])
    # Unique by id, first occurrence wins — config precedes plugins, so on a
    # YAML-vs-plugin collision the operator's entry is the one advertised AND the
    # one the structured finalizer enforces (#2754). Plugin-vs-plugin collisions
    # were already rejected (with a warning) at load.
    seen: set = set()
    resolved = [s for s in merged if not (s.get("id") in seen or seen.add(s.get("id")))]
    return resolved or _SKILL_SPECS


def _agent_skills():
    """Build the card's ``AgentSkill`` list from the resolved skill specs. A spec
    with a ``result_mime`` advertises it in ``output_modes`` (the A2A-native way
    to tell consumers the skill emits that structured type)."""
    from a2a.types import AgentSkill

    skills = []
    for s in _resolved_skill_specs():
        kwargs = dict(
            id=s["id"],
            name=s["name"],
            description=s["description"],
            tags=s.get("tags", []),
            examples=s.get("examples", []),
        )
        if s.get("result_mime"):
            kwargs["output_modes"] = [s["result_mime"]]
        skills.append(AgentSkill(**kwargs))
    return skills


def structured_skill_schema(skill_id: str) -> dict | None:
    """For a skill that declares structured output, return
    ``{"schema": <JSON Schema>, "mime": <result_mime>}``; else ``None`` (free
    text). The executor's structured finalizer (#476) reads this to run the
    forced-tool-call against the schema and emit the validated object as a
    ``result_mime`` DataPart. The schema isn't on the card (``AgentSkill`` has no
    schema field) — it lives in the resolved skill specs."""
    for s in _resolved_skill_specs():
        if s["id"] == skill_id and s.get("output_schema") and s.get("result_mime"):
            return {"schema": s["output_schema"], "mime": s["result_mime"]}
    return None


def _package_version() -> str:
    """Single-source the agent-card version.

    Delegates to ``paths.package_version()`` (one source of truth — the
    pyproject ``[project].version`` the release pipeline bumps) so the card,
    the plugin ``min_protoagent_version`` gate (``graph/plugins/loader.py``),
    the runtime status, and the fleet version handshake can never disagree (#1644).
    Kept as a name here for its existing importers (``server.__init__`` re-exports it).
    """
    from infra.paths import package_version

    return package_version()


def _a2a_card_url() -> str:
    """The reachable JSON-RPC endpoint to advertise in the A2A card's interface.

    The card tells other agents *where to send* ``message/send``, so this must
    be the agent's externally-reachable address — not the bind host. Prefer an
    explicit ``A2A_PUBLIC_URL`` (set this for any deployed agent: behind a proxy
    / in a container the public address isn't the bound port). Fall back to the
    actually-bound loopback port (``STATE.active_port``) for local + desktop runs —
    correct there because the client is on the same host (and the desktop's port
    is dynamic). The ``/a2a`` suffix is the JSON-RPC route.
    """
    # One derivation shared with the absolute media links an answer carries (#4252), so a
    # file part never names a host the card doesn't.
    from infra.media import public_base_url

    base = public_base_url() or f"http://127.0.0.1:{STATE.active_port}"
    return f"{base}/a2a"


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0", ""}


def assert_routable_card_url() -> None:
    """Fail fast at startup if the card would advertise a loopback URL (opt-in).

    A *deployed* agent that advertises ``http://127.0.0.1:.../a2a`` — e.g. because
    ``A2A_PUBLIC_URL`` wasn't set after a redeploy — is silently unreachable to any
    remote consumer that dials the card's interface URL. That's a deployment-config
    regression no test catches; it surfaces only at first cross-host dispatch.

    When ``a2a.require_routable_url`` is set, refuse to start (exit non-zero) rather
    than discover it later. **Off by default** — local + desktop runs *should*
    advertise loopback (the client is same-host, and the desktop port is dynamic).
    Deployed agents opt in via config.
    """
    cfg = STATE.graph_config
    if not (cfg and getattr(cfg, "a2a_require_routable_url", False)):
        return
    from urllib.parse import urlparse

    url = _a2a_card_url()
    host = (urlparse(url).hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        log.critical(
            "[a2a] refusing to start: the agent card would advertise a loopback "
            "URL %r (host=%r), unreachable to remote consumers. "
            "a2a.require_routable_url is set — a deployed agent must advertise its "
            "externally-reachable address. Set A2A_PUBLIC_URL to the host other "
            "agents reach (e.g. http://roxy:7870).",
            url,
            host or "<empty>",
        )
        raise SystemExit(1)
    log.info("[a2a] card URL %s is routable (require_routable_url check passed)", url)


# Default card description — used when an instance sets no ``a2a.description`` in
# config (#570). It describes the runtime itself, since that is what an unconfigured
# install IS (and what a stranger curling ``/.well-known/agent-card.json`` sees).
# Forks override via config, not by editing this file.
_DEFAULT_CARD_DESCRIPTION = (
    "protoAgent — an open-source (MIT), self-hosted LangGraph agent runtime. "
    "Speaks A2A 1.0 and an OpenAI-compatible /v1 API, and is extended with tools, "
    "skills, subagents and console views through drop-in plugins."
)


def _emitted_extension_uris(pa) -> list[str]:
    """The extension URIs this runtime actually emits, in card order.

    Deliberately narrower than ``pa.ALL_EXTENSION_URIS``: that constant is the
    fleet-wide *vocabulary*, while the card must state this agent's *behavior*.
    Declaring an extension nothing emits is a broken promise a consumer can't
    detect except by waiting for a payload that never comes — so anything added
    here must have a live emission path (see ``a2a_impl/executor.py``).
    """
    return [pa.COST_EXT_URI, pa.WORLDSTATE_DELTA_EXT_URI, pa.TOOL_CALL_EXT_URI]


def _apply_real_security(card, pa) -> None:
    """Rewrite the card's security block to describe what the guard actually enforces (#2620).

    ``pa.build_agent_card`` always advertises the ``apiKey`` scheme and, when a bearer is
    configured, appends ``bearer`` as a SECOND requirement — i.e. as an OR-alternative.
    Both halves of that were wrong against this server:

    * **apiKey was advertised even when no API key exists.** ``X-API-Key`` is enforced only
      when ``<AGENT>_API_KEY`` is set. On a bearer-only agent — the normal deployment — a
      standards-following client is entitled to pick the advertised apiKey scheme, and gets
      401 from an agent that is healthy and correctly configured.
    * **The two behaved as an AND.** The guard checked them independently and sequentially,
      so with both configured neither credential alone was accepted, while the card
      promised either would do. That conjunction was accidental rather than chosen, and is
      now genuinely an OR (see ``auth._classify_request``) — so the card's OR shape became
      the truth instead of the lie.

    Each configured credential is therefore its own requirement: the A2A requirements list
    is a set of alternatives, which is exactly what the guard now implements. An agent that
    enforces nothing advertises nothing.

    Best-effort: a card that fails to rewrite is worse than one that does, but not worse
    than no card at all, so a proto shape change degrades to the builder's output rather
    than taking down the well-known endpoint.
    """
    from a2a.types import SecurityRequirement, StringList

    from a2a_impl.auth import enforced_schemes

    bearer, api_key = enforced_schemes()
    try:
        # Build EVERYTHING first, mutate the card second. Clearing the fields up front
        # and constructing as we went meant a failure midway left the card with its
        # security block wiped — an agent advertising no auth at all, which is a worse
        # lie than the one this function exists to fix.
        schemes, requirements = {}, []
        for name, scheme in (
            (pa.API_KEY_SCHEME_NAME, pa.api_key_scheme() if api_key else None),
            (pa.BEARER_SCHEME_NAME, pa.bearer_scheme() if bearer else None),
        ):
            if scheme is None:
                continue
            schemes[name] = scheme
            # One requirement PER credential — the requirements list is a set of
            # alternatives, and any one of these authenticates. (Naming several schemes
            # inside a single requirement would mean "present all of them".)
            requirements.append(SecurityRequirement(schemes={name: StringList(list=[])}))

        card.ClearField("security_schemes")
        card.ClearField("security_requirements")
        for name, scheme in schemes.items():
            card.security_schemes[name].CopyFrom(scheme)
        card.security_requirements.extend(requirements)
    except Exception:  # noqa: BLE001 — never let card polish break /.well-known
        log.warning("[a2a] could not rewrite the card security block; serving the builder's", exc_info=True)


def _build_agent_card_proto():
    """Build the A2A 1.0 ``AgentCard`` (proto) served at
    ``/.well-known/agent-card.json``, applying the protoLabs fleet conventions
    via ``protolabs_a2a.build_agent_card``.

    Identity is config/plugin-driven (#570), so a fork shouldn't edit this file:
    ``name`` resolves from identity (``agent_name()``), ``description`` from
    ``a2a.description`` in ``langgraph-config.yaml`` (falling back to the template
    default below), and ``skills`` from config/plugins (``_resolved_skill_specs``).
    The card declares exactly the extensions this runtime actually emits
    (``_EMITTED_EXTENSION_URIS``) — **not** ``pa.ALL_EXTENSION_URIS``:

    * ``cost-v1`` — emitted on every terminal artifact (``_terminal_parts``).
    * ``worldstate-delta-v1`` — emitted when a tool yields ``delta`` events.
    * ``tool-call-v1`` — emitted on status frames as tools run.

    ``confidence-v1`` is deliberately NOT declared. A card is a contract: a
    consumer that sees the URI is entitled to build a calibration pipeline on
    it, and this agent has no ``<confidence>`` self-report to populate it with,
    so declaring it would strand that consumer on a field that never arrives.
    A fork that wants it should emit the tag, merge
    ``pa.confidence_metadata(...)`` in ``_terminal_parts``, and add the URI back
    here — in that order.

    The interface ``url`` (``_a2a_card_url``) targets the JSON-RPC endpoint
    (``/a2a``) at the agent's reachable address — set ``A2A_PUBLIC_URL`` when
    deployed; otherwise it's the bound loopback port.
    """
    import protolabs_a2a as pa

    cfg = STATE.graph_config
    description = (getattr(cfg, "a2a_description", "") or "").strip() or _DEFAULT_CARD_DESCRIPTION
    card = pa.build_agent_card(
        name=agent_name(),
        description=description,
        url=_a2a_card_url(),
        version=_package_version(),
        skills=_agent_skills(),
        extension_uris=_emitted_extension_uris(pa),
        # No `bearer=` — _apply_real_security below owns the whole security block and
        # would discard whatever the builder produced. Passing it would be dead input in
        # the very function this change gave a single owner. (Once protolabs-a2a#7 ships
        # `api_key=`, both flags move here and the post-processing goes away.)
    )
    _apply_real_security(card, pa)
    # Card polish (ADR 0051 Slice 3) — build_agent_card doesn't set these, but the
    # 1.0 proto AgentCard has them: a docs link + an icon for consumers/registries.
    # Overridable via a2a.documentation_url / a2a.icon_url config; default to the
    # public docs + the served brand mark.
    doc_url = (getattr(cfg, "a2a_documentation_url", "") or "").strip() or "https://protolabsai.github.io/protoAgent/"
    icon_url = (getattr(cfg, "a2a_icon_url", "") or "").strip()
    try:
        card.documentation_url = doc_url
        if icon_url:
            card.icon_url = icon_url
    except Exception:  # noqa: BLE001 — card polish is best-effort, never break the card
        pass
    return card


# The A2A *protocol* version this agent speaks — distinct from the agent's app
# version (``_package_version`` → the card's ``version``). It mirrors the a2a-sdk
# ``PROTOCOL_VERSION_1_0`` that ``build_agent_card`` writes into
# ``supported_interfaces[].protocol_version`` and the ``A2A-Version: 1.0`` header
# the runtime sends everywhere. One value, advertised in two shapes (see below).
A2A_PROTOCOL_VERSION = "1.0"
A2A_SUPPORTED_VERSIONS = (A2A_PROTOCOL_VERSION,)


def agent_card_dict(card) -> dict:
    """The JSON served at ``/.well-known/agent-card.json`` — a2a-sdk's canonical
    camelCase card dict plus a small, proto-free protocol-version hint.

    The proto ``AgentCard`` already carries the protocol version natively in
    ``supportedInterfaces[].protocolVersion`` (``build_agent_card`` sets it to
    1.0), but that's nested inside the proto-shaped interface list. We ALSO surface
    a top-level ``protocolVersion`` + ``supportedVersions`` so a delegating peer can
    pre-check version compatibility — and fail fast on a mismatch — without proto
    knowledge or walking ``supportedInterfaces``. The proto card has no slot for
    these extra top-level keys, so they're injected into the served JSON here
    (``setdefault`` — never clobber a native key the sdk may add later)."""
    from a2a.server.routes.agent_card_routes import agent_card_to_dict

    d = agent_card_to_dict(card)
    d.setdefault("protocolVersion", A2A_PROTOCOL_VERSION)
    d.setdefault("supportedVersions", list(A2A_SUPPORTED_VERSIONS))
    return d


def agent_card_routes(card) -> list:
    """Starlette route(s) for the agent card — like a2a-sdk's
    ``create_agent_card_routes`` but serving ``agent_card_dict`` so the JSON carries
    the proto-free protocol-version hint. Same well-known path + GET, so
    ``add_a2a_routes_to_fastapi`` mounts it identically.

    The route reads the LIVE card from ``_served_card`` (seeded with ``card``
    here) instead of closing over the boot-time object, so a hot reload that
    changes the skill set (``refresh_served_card``) is visible to callers
    without a restart (#2754)."""
    from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    _served_card["card"] = card

    async def _get_agent_card(_request) -> JSONResponse:
        return JSONResponse(agent_card_dict(_served_card["card"]))

    return [Route(path=AGENT_CARD_WELL_KNOWN_PATH, endpoint=_get_agent_card, methods=["GET"])]


# The live served card + the SDK objects that hold a private copy of it. The
# card route above reads ``card`` per-request; ``consumers`` are request
# handlers whose ``_agent_card`` must follow (the SDK captures the card at
# construction — same class of boot-time capture #2754 fixes for the route).
_served_card: dict = {"card": None, "consumers": []}


def register_card_consumer(handler) -> None:
    """Track an a2a-sdk request handler so ``refresh_served_card`` can swap its
    captured ``_agent_card`` alongside the served route's copy. Private-attr
    reach-in — remove if the SDK grows a setter."""
    _served_card["consumers"].append(handler)


def refresh_served_card() -> None:
    """Rebuild the agent card from live state (#2754). Called by the reload path
    after it swaps ``STATE.plugin_a2a_skills``: before this, hot-enabling a
    plugin refreshed the structured finalizer's view of the skills but left the
    SERVED card frozen at its boot-time build — the card advertised a skill set
    the runtime no longer had (or hid one it did). No-op before the server has
    built its first card."""
    if _served_card["card"] is None:
        return
    try:
        card = _build_agent_card_proto()
    except Exception:  # the reload must survive a cosmetic rebuild failure
        log.exception("[a2a] card rebuild after reload failed — serving the previous card")
        return
    _served_card["card"] = card
    for handler in _served_card["consumers"]:
        handler._agent_card = card


def _record_a2a_telemetry(outcome) -> None:
    """Write one per-turn telemetry row from an executor ``TurnOutcome``
    (ADR 0006 Slice 2).

    The A2A adapter over the shared writer: unpack the outcome, hand its fields to
    ``server.turn_telemetry.record_turn``, then do the one thing that is genuinely
    A2A-only (fleet trace export, which needs the outcome object itself). The
    non-streaming driver calls the same writer with its own fields, so the two
    surfaces cannot drift into recording different shapes (#3000).

    Best-effort throughout — a failure never affects the turn.
    """
    from server.turn_telemetry import record_turn

    record_turn(
        task_id=getattr(outcome, "task_id", "") or "",
        session_id=getattr(outcome, "context_id", "") or "",
        state=getattr(outcome, "state", "") or "",
        models=list(getattr(outcome, "models", None) or []),
        usage=outcome.usage or {},
        cost_usd=float(getattr(outcome, "cost_usd", 0.0) or 0.0),
        duration_ms=int(getattr(outcome, "duration_ms", 0) or 0),
        llm_calls=int(outcome.llm_calls),
        tool_calls=int(outcome.tool_calls),
        # Captured by the executor DURING the stream (the trace contextvar is already
        # reset by the time this hook runs) — lets the console pivot a telemetry row
        # straight to its Langfuse trace tree.
        trace_id=getattr(outcome, "trace_id", "") or "",
        tool_durations=getattr(outcome, "tool_durations", None),
        # getattr-guarded like trace_id: an older/alternate producer's outcome object
        # may predate the field.
        context_tokens=int(getattr(outcome, "context_tokens", 0) or 0),
        # What the caller asked for — the row's model when no call reported one (#3957).
        requested_model=str(getattr(outcome, "requested_model", "") or ""),
        # Why a failed leg ended — the task's terminal status text, the stall guard's
        # message for a wedged turn (#4726). getattr-guarded like the fields above.
        error=str(getattr(outcome, "error", "") or ""),
        incognito=bool(getattr(outcome, "incognito", False)),
        # What triggered the turn — the spend cap meters unattended origins from this
        # column (ADR 0135 D12, #5540). getattr-guarded like the fields above.
        origin=str(getattr(outcome, "origin", "") or ""),
    )

    # Fleet trace export → lab (the flywheel Observe, #1897). Off unless
    # PROTOAGENT_FLEET_TRACE_EXPORT is set; best-effort, never touches the turn.
    try:
        from observability import trace_export

        if trace_export.is_enabled():
            trace_export.export_turn(
                outcome,
                checkpointer=STATE.checkpointer,
                graph_config=STATE.graph_config,
                bound_tools=getattr(STATE.graph, "bound_tools", None),
            )
    except Exception:  # noqa: BLE001 — export is best-effort
        log.exception("[trace_export] failed to export turn %s", outcome.task_id)


# How much of one streamed narration chunk rides the bus. The executor already batches
# text to its own flush threshold, so this is a backstop against a single pathological
# flush (a tool that returns a novel, echoed into the answer), not the normal path.
_CHAT_PROGRESS_TEXT_LIMIT = 2000
# Tool output on a live card is a preview — the full result is in the turn's history.
_CHAT_PROGRESS_OUTPUT_LIMIT = 500


def _server_turn_control(context_id: str, task_id: str, frame: dict) -> dict | None:
    """Return/register the session-scoped control payload for a server-fired chat turn."""
    from server.chat import live_server_turn_control, register_live_server_turn

    if frame.get("phase") == "turn_started":
        return register_live_server_turn(
            context_id,
            task_id,
            origin=frame.get("origin"),
            trigger=frame.get("trigger"),
            attended=frame.get("attended"),
        )
    return live_server_turn_control(context_id, task_id)


def _publish_chat_progress(context_id: str, task_id: str, frame: dict) -> None:
    """Republish a SERVER-FIRED turn's frames into its chat session as ``chat.progress``
    (#2361), so an open console can watch the turn happen instead of staring at a typing
    indicator for minutes.

    A scheduled fire, a watch reaction, or a background push-resume runs by self-POSTing
    into a session. The server holds that A2A stream, so the browser — which only renders
    turns IT streamed — sees nothing until the terminal ``chat.resumed`` lands. #1767 gave
    these turns a typing indicator; this gives them their content.

    **Gated on origin, not on context shape.** A turn the browser is streaming itself must
    NOT be republished — the console would render every tool card and narration chunk
    twice, once from its own stream and once from the bus. ``is_autonomous_origin`` covers
    exactly the set of turns nobody is holding a stream for, and the executor stamps each
    frame with the origin it read from request metadata.

    Published UNRETAINED: these frames are live-only. The replay ring holds 128 events
    total, so one long turn would evict the durable events a reconnecting client needs —
    and a replayed progress frame from a finished turn renders work that is already over.

    Best-effort — never raises into the executor.
    """
    from server.chat import is_autonomous_origin  # local: server.chat imports heavy graph deps

    if not is_autonomous_origin(frame.get("origin")):
        return
    phase = frame.get("phase")
    control = _server_turn_control(context_id, task_id, frame)
    if phase == "turn_started":
        if control is None:
            return
        data = {"phase": "turn_started"}
    elif phase == "text":
        text = str(frame.get("text") or "")
        if not text:
            return
        data = {"phase": "text", "text": text[:_CHAT_PROGRESS_TEXT_LIMIT]}
    elif phase in ("tool_start", "tool_end"):
        out = frame.get("output")
        if isinstance(out, str) and len(out) > _CHAT_PROGRESS_OUTPUT_LIMIT:
            out = out[:_CHAT_PROGRESS_OUTPUT_LIMIT] + "…"
        data = {
            "phase": phase,
            "tool": frame.get("name"),
            "tool_call_id": frame.get("id"),
            "output": out,
            "error": bool(frame.get("error")),
        }
    elif phase == "room_reply":
        author = str(frame.get("author") or "")
        addressed_to = str(frame.get("addressed_to") or "")
        text = str(frame.get("text") or "")
        if author:
            # `message_id` is the emitter's own id and NOTHING synthesises one here, which
            # is what keeps an `@`-addressed turn safe on this path: the mention exchange
            # frames carry no `id`, so `parseProgress` drops them and the preview renders
            # the turn's answer once, from `chat.resumed`. Do not give this branch the
            # content-hash fallback the ask below has (#3447) without first teaching the
            # preview about `in_answer` — a scheduled or watch-fired `@name` turn would
            # then draw the participant's bubble AND the final answer, which is #3449 all
            # over again on a path that has no room-v1 decoder. Pinned by
            # test_a2a_handler.py::test_an_addressed_exchange_is_not_republished_as_a_preview_bubble.
            data = {
                "phase": "room_reply",
                "message_id": str(frame.get("id") or ""),
                "author": author,
                "from": str(frame.get("from") or "assistant"),
                # A delegate deliverable is intentionally whole (#2363), just like the
                # foreground room-reply frame. Background transport must not silently
                # turn an authored answer back into a preview.
                "text": text,
                "ok": bool(frame.get("ok")),
                # The reply's text ↔ tool-call order (graph/delegate_progress.py), when known.
                **({"timeline": frame["timeline"]} if isinstance(frame.get("timeline"), list) else {}),
            }
        elif addressed_to:
            # The lead's outgoing delegation ask — a delegation made DURING a server-fired
            # turn (answering background reports by delegating again) gets the same row a
            # browser-streamed one does. Ids dedupe the live bus copy, so they must be per
            # DELEGATION: the emitter's run id, else its background job, and only then the
            # ask's content (a pre-#3447 emitter, where two identical asks would collapse).
            job_id = str(frame.get("job_id") or "")
            ask_key = (
                str(frame.get("id") or "")
                or job_id
                or hashlib.sha1(f"{addressed_to}\0{text}".encode()).hexdigest()[:12]
            )
            data = {
                "phase": "room_reply",
                "message_id": f"ask-{ask_key}",
                "addressed_to": addressed_to,
                "text": text,
                "ok": frame.get("ok") is not False,
                **{k: frame[k] for k in ("summary", "background", "job_id", "error") if frame.get(k) not in (None, "")},
            }
        else:
            return
    elif phase == "steer_consumed":
        # The model-call boundary where an operator interjection was folded in. A
        # browser-owned stream carries this inline; a server-fired turn's stream is held
        # by the server, so this frame is the console's ONLY acknowledgement that the
        # queued message reached the agent — without it the bubble stays "queued" under
        # an answer that already used it. Ids + text travel whole: the console settles
        # the operator's exact words at this point in the turn. Live-only like the rest;
        # a console that misses it settles off the steer queue when the turn ends.
        items = [
            {"id": str(item["id"]), "text": str(item["text"])}
            for item in (frame.get("items") or [])
            if isinstance(item, dict) and item.get("id") and item.get("text")
        ]
        if not items:
            return
        data = {"phase": "steer_consumed", "items": items}
    else:
        return
    _event_bus.publish(
        "chat.progress",
        {
            "session_id": context_id,
            "task_id": task_id,
            **data,
            **({"control": control} if control else {}),
        },
        retain=False,
    )


# How much of a delegated turn's ask rides its `turn.started` (#4290): a one-line "what is
# it working on" for the Fleet Room roster, not the task. The full ask stays in the task.
_DELEGATED_SUMMARY_LIMIT = 140
# A caller name is the delegating agent's self-reported identity — bound it like one.
_DELEGATED_CALLER_LIMIT = 64


def _one_line(text: object, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _publish_delegated_lifecycle(context_id: str, task_id: str, frame: dict) -> None:
    """Bracket an A2A-DELEGATED turn with ``turn.started`` / ``turn.finished`` (#4290).

    A turn another agent handed this one over A2A (``origin: "a2a"``, which protoAgent's
    delegate client stamps) is held by that caller's stream, so nothing on THIS agent's bus
    said it was running — only the terminal ``turn.usage`` landed, and the hub's Fleet Room
    (which reads members' buses) logged "finished a turn" without ever showing the member
    busy. The executor's ``turn_started`` / ``turn_ended`` frames are exactly the pair the
    room needs: ``turn_ended`` fires on every exit — completed, failed, canceled, parked,
    and the crash paths — so a member never stays "busy" past its turn.

    Only ``a2a`` turns: the console streams its own turns (no origin) and server-fired ones
    already publish their own lifecycle (scheduler, background resume), so either would be
    doubled. A HITL park splits one task into two ``execute()`` legs; the pair spans them —
    ``turn.started`` on the first leg only (a resumed leg is ``turn.resumed``'s, published
    below) and ``turn.finished`` only off a non-park exit (a park is
    ``turn.input_required``'s) — so a consumer counting starts against finishes stays
    balanced, and one that treats ``turn.finished`` as "this task is over" is never told a
    parked task ended. The summary is a one-line clip of the ask, withheld from an incognito/hidden
    turn; whoever can read this bus is this agent's operator, who can already read the task.
    """
    if frame.get("origin") != "a2a":
        return
    phase = frame.get("phase")
    if phase == "turn_started" and not frame.get("resumed"):
        _event_bus.publish(
            "turn.started",
            {
                "session_id": context_id,
                "task_id": task_id,
                "origin": "a2a",
                "trigger": str(frame.get("trigger") or ""),
                "caller": _one_line(frame.get("caller"), _DELEGATED_CALLER_LIMIT),
                "summary": "" if frame.get("private") else _one_line(frame.get("stimulus"), _DELEGATED_SUMMARY_LIMIT),
            },
        )
    elif phase == "turn_ended" and frame.get("state") != "input_required":
        state = str(frame.get("state") or "")
        _event_bus.publish(
            "turn.finished",
            {
                "session_id": context_id,
                "task_id": task_id,
                "origin": "a2a",
                "state": state,
                # The scheduler's `turn.finished` vocabulary: False marks a failed turn, None
                # (a cancel) says nothing about how it went.
                "ok": True if state == "completed" else False if state == "failed" else None,
            },
        )


def _a2a_progress(context_id: str, task_id: str, frame: dict) -> None:
    """Per-frame progress hook (ADR 0051). A HITL pause (``input_required``) is published
    for EVERY context as ``turn.input_required`` so a fleet console can surface "needs your
    approval" without polling. Otherwise only background turns get a bus push — live turns
    already stream over their own SSE. On the opening ``turn_started`` frame it records the
    A2A task id on the job row (the handle ``stop_task`` needs); on tool frames it
    republishes ``background.progress`` for the console's live job card.
    Best-effort — never raises into the executor."""
    try:
        _publish_delegated_lifecycle(context_id, task_id, frame)
    except Exception:  # noqa: BLE001 — a lifecycle event must never break the turn
        log.exception("[a2a] failed to publish delegated turn lifecycle for %s", task_id)
    if frame.get("phase") == "turn_ended":
        # The executor's guaranteed exit signal (#3933): whatever path the turn took out —
        # including a crash before its terminal hook fired — forget its control entry.
        # Nothing is published: the terminal / park frames already told every consumer.
        from server.chat import finish_live_server_turn, restart_undrained_steers

        finish_live_server_turn(context_id, task_id)
        # A steer still queued when its turn ended terminally has nothing left to drain
        # it (the bd-0ad5v stuck chat) — run it as ONE fresh turn instead of leaving it
        # pending. The helper itself skips parks, cancels, busy sessions and backgrounds.
        restart_undrained_steers(context_id, str(frame.get("state") or ""))
        return
    if frame.get("phase") == "input_required":
        from server.chat import finish_live_server_turn

        finish_live_server_turn(context_id, task_id)
        # The session's paused transition (ADR 0130 S2): one `session.changed` per park,
        # whatever kind of pause (HITL form / approval / request_decision) and whatever
        # origin drove the turn. The bracket's turn-end settle then confirms (and
        # dedupes against) this state instead of calling the session idle.
        _session_state.note_paused(context_id, task_id)
        # The turn is parked awaiting a human answer/approval. Carries a short prompt so a
        # consumer can render "needs your approval — <what>" without fetching the task.
        _event_bus.publish(
            "turn.input_required",
            {
                "task_id": task_id,
                "context_id": context_id,
                "prompt": str(frame.get("prompt") or "")[:300],
            },
        )
        return
    if frame.get("phase") == "turn_started" and frame.get("resumed"):
        # The parked turn got its answer and is running again — lets a console flip
        # "needs approval" back to "running" without waiting for the terminal frame.
        # Falls through: a resumed BACKGROUND turn still records its task id below.
        _event_bus.publish("turn.resumed", {"task_id": task_id, "context_id": context_id})
    if frame.get("phase") == "steer_consumed":
        # Queued operator input folded into the running turn (ADR 0130 S2): the status
        # doesn't change, but every client holding a "queued" bubble must resettle, so
        # the session's change feed carries the boundary — for EVERY origin (the
        # chat.progress mirror below stays server-fired-only; a browser-held stream
        # carries its own inline frame, but other devices only have the feed).
        _session_state.note_steer_consumed(context_id, task_id)
    if not context_id.startswith("background:"):
        _publish_chat_progress(context_id, task_id, frame)
        return
    mgr = getattr(STATE, "background_mgr", None)
    if mgr is None:
        return
    job_id = context_id.split(":", 1)[1]
    if not job_id:
        return
    phase = frame.get("phase")
    if phase == "turn_started":
        try:
            mgr.store.set_a2a_task_id(job_id, task_id)
        except Exception:  # noqa: BLE001
            log.exception("[background] failed to record task id for %s", job_id)
        return
    out = frame.get("output")
    if isinstance(out, str) and len(out) > 500:
        out = out[:500] + "…"
    _event_bus.publish(
        "background.progress",
        {
            "job_id": job_id,
            "task_id": task_id,
            "phase": phase,  # "tool_start" | "tool_end"
            "tool": frame.get("name"),
            "tool_call_id": frame.get("id"),
            "output": out,
            "error": bool(frame.get("error")),
        },
        # Live-only (#2692), same treatment as _publish_chat_progress just above: a
        # busy background job's own tool_start/tool_end chatter was crowding
        # background.completed — the event the replay ring most needs to protect —
        # out of the shared 128-slot ring before a reconnecting client could replay it.
        retain=False,
    )


def _handle_background_terminal(outcome, *, recovered: bool = False) -> None:
    """Settle a finished background subagent job (ADR 0050).

    Marks the store row terminal with the turn's final text and publishes a
    ``background.completed`` event for the console (the model learns separately, via
    the drain into the spawning session's next turn). Best-effort."""
    mgr = getattr(STATE, "background_mgr", None)
    if mgr is None:
        return
    _ctx = str(getattr(outcome, "context_id", "") or "")
    job_id = (getattr(outcome, "trigger", "") or "").strip()
    if not job_id and _ctx.startswith("background:"):
        job_id = _ctx.split(":", 1)[1]
    if not job_id:
        return
    state = getattr(outcome, "state", "completed")
    status = state if state in ("completed", "canceled") else "failed"
    text = extract_output(outcome.text) or outcome.text or ""
    # Why a job that did not complete ended (#3945). The outcome's `text` is only what
    # the turn managed to say — for a turn the provider rejected (a 429) that is nothing,
    # so storing it alone left the job with an empty result and the agent inventing a
    # cause ("likely a transient issue"). The executor's terminal error names the real one.
    error = str(getattr(outcome, "error", "") or "").strip()
    if status != "completed" and not error and state not in ("failed", "canceled"):
        # A background turn has no one to answer it, so a park is a failure — say so.
        error = f"the background turn ended in state {state!r}"
    # Stored, published on `background.completed` and shown in the console, so redacted
    # first. The helper never raises, so the settle below always runs (#4726).
    from observability.error_text import safe_error_text

    error = safe_error_text(error, max_len=2000)
    # The background turn's own priced spend, onto its ledger edge (#3565). The executor
    # reports 0.0 when no call reported usage — unknown, not free — so only a positive
    # total is recorded (the same rule its cost-v1 extension applies).
    cost = float(getattr(outcome, "cost_usd", 0.0) or 0.0)
    try:
        transitioned = mgr.store.mark_complete(
            job_id, status, text, cost_usd=cost if cost > 0 else None, error=error, record_duration=not recovered
        )
        if recovered and not transitioned:
            return  # an operator stop won the race with the drive
    except Exception:  # noqa: BLE001
        log.exception("[background] failed to settle job %s", job_id)
        return
    job = None
    try:
        job = mgr.store.get(job_id)
    except Exception:  # noqa: BLE001 — read is best-effort for the event payload
        pass
    # Carry a trimmed result so a still-open spawning chat can render the outcome
    # live without a refetch (the model learns separately, via the next-turn drain).
    # The console chat card offers "Read full report" for the full text, so the
    # preview just marks that it's clipped — no panel CTA.
    result_preview = text if len(text) <= 2000 else text[:2000] + "\n\n…_[truncated]_"
    _event_bus.publish(
        "background.completed",
        {
            "job_id": job_id,
            "status": status,
            "subagent_type": getattr(job, "subagent_type", "") if job else "",
            "description": getattr(job, "description", "") if job else "",
            "origin_session": getattr(job, "origin_session", "") if job else "",
            "result": result_preview,
            "error": error if status != "completed" else "",
        },
    )
    # Index the full report into the history store (ADR 0070 D2) BEFORE any resume
    # turn runs. The drained notification points to recall_session with the origin
    # session ID; indexing is best-effort and the jobs DB remains the record.
    if _should_index_report(job):
        _spawn_report_index(job)
    # Delivery (ADR 0070 D1): push-resume the ORIGIN session — the nudge turn's drain
    # injects the <task-notification> and the agent briefs the operator right where
    # the work was requested. That one turn IS the reaction, so the ADR 0050 Phase 2
    # Activity wake only fires when the resume doesn't apply (feature off, canceled,
    # incognito, no/background origin) or couldn't be delivered (fallback inside
    # _spawn_background_resume) — never both for one completion.
    if job is not None and _should_auto_resume(job):
        _spawn_background_resume(mgr, job)
    elif job is not None and _background_wake_enabled():
        _spawn_background_wake(job)


def _surface_resumed_chat_turn(outcome) -> None:
    """Surface a scheduler-fired turn (a ``wait`` resume / scheduled task, ADR 0053)
    that landed in a CHAT session — not the Activity thread — on the event bus so an
    open chat tab shows the resumed turn LIVE (bd-k02). The browser only renders
    turns it streamed, so a server-fired resume is otherwise invisible until the
    next interaction. Mirrors the ADR 0050 background path. Only server-fired
    origins qualify — scheduler resumes and ADR 0070 push-resume briefings; an
    operator/A2A chat turn the browser already streamed does not.

    Carries the turn's terminal ``state`` (+ ``error`` for a non-completed one) so the
    console can render a FAILED resume as a failure. Without it every resume arrived
    looking identical to a good one: a server-fired turn that crashed (a wedged tool, a
    LangGraph ``recursion_limit``) published its partial narration as an ordinary
    assistant message that simply trailed off mid-sentence, while the real reason sat
    unread in the task's terminal ``status.message``. A crash BEFORE any text was worse
    — the old empty-text guard dropped the event entirely, so the turn vanished with no
    trace in the UI at all. That guard now applies only to a COMPLETED turn, where empty
    text genuinely means "nothing to say"; a failure is published on the strength of its
    error alone."""
    if getattr(outcome, "origin", "") not in ("scheduler", "background-resume"):
        return
    text = extract_output(outcome.text) or outcome.text
    state = str(getattr(outcome, "state", "") or "completed")
    error = str(getattr(outcome, "error", "") or "")
    if state == "input_required":
        # A HITL park is not the end of the turn: the console reads any non-completed
        # state as a failure, so publishing the park leg's narration settled the live
        # preview as "Task failed" — and a settled preview is never reattached, which is
        # how the open chat learns of the approval. The answered leg publishes its own.
        return
    if not text.strip() and (state == "completed" or not error.strip()):
        return
    _event_bus.publish(
        "chat.resumed",
        {
            "session_id": str(getattr(outcome, "context_id", "") or ""),
            "text": text,
            "task_id": getattr(outcome, "task_id", "") or "",
            "trigger": getattr(outcome, "trigger", "") or "",
            "state": state,
            "error": error,
            # Trigger origin (#3028) so the console can render this settled turn as a compact
            # result card instead of a full-size operator answer. The console also has a store
            # fallback (the origin captured at turn.started), so this is additive, not required.
            "origin": str(getattr(outcome, "origin", "") or ""),
        },
    )


# Scheduled-result delivery (#2990): a fire's result summary surfaces in the chat that
# CREATED the schedule as a ScheduledReportCard. The full-card summary is truncated to
# this many chars (the whole turn stays readable in Activity via the "View full result"
# link). The stale window skips delivery to a chat that's had no turn in this long — very
# likely closed, so the card would land nowhere useful (the result is still in Activity).
_SCHEDULED_SUMMARY_CAP = 500
_SCHEDULED_STALE_WINDOW_S = 24 * 60 * 60  # 24h

# Quiet-reply sentinel (bd-x66jt): a scheduled run that has nothing new to report ends
# its answer with this line — the run is still recorded (scheduler occurrence, Activity
# entry) but no result card is posted to the origin chat. The schedule_task docstring
# tells the model to end a recurring run's reply with it. create_watch warns the model
# OFF it instead: a watch reaction runs IN its chat (origin ``watch``, context == the
# chat), never reaches this guard, and nothing strips the sentinel from a chat turn.
_NO_UPDATE = "NO_UPDATE"

# Last result card actually DELIVERED per job (bd-x66jt): job id → (generation, digest
# of the normalized final text). Read by the repeat guard in
# ``_scheduled_delivery_payload`` — a completed re-run whose normalized answer matches
# the last delivered card for the same job generation posts no second card. Written
# only after a publish (a stale-session skip records nothing, so the card still posts
# once the chat wakes). One entry per job id; in-memory, so a restart at worst re-posts
# one card.
_SCHEDULED_CARD_HASHES: dict[str, tuple[str, str]] = {}

# Consecutive unchanged runs per job (ADR 0129 S14, #5270): job id -> (generation,
# count). A run is "unchanged" when a COMPLETED fire reports nothing the chat hasn't
# already seen — empty, a NO_UPDATE quiet reply, or a repeat of the last delivered card
# for the same generation (exactly the cases ``_scheduled_delivery_payload`` suppresses).
# Resets the moment a run posts a card, fails or is canceled. Sits beside
# ``_SCHEDULED_CARD_HASHES``; in-memory, so a restart resets this count — but NOT the backoff
# deadline itself, which the scheduler store now persists and reloads (ADR 0131 P1, #5299).
_SCHEDULED_UNCHANGED_RUNS: dict[str, tuple[str, int]] = {}

# A recurring follow-up whose chat is waiting on the operator backs off after this many
# consecutive unchanged runs, to one fire per hour (ADR 0129 S14): a follow-up reported
# the same parked work ~17 times in one afternoon before this.
_FOLLOWUP_BACKOFF_AFTER = 2
_FOLLOWUP_BACKOFF_SECONDS = 3600
_FOLLOWUP_WAITING_SUMMARY = "Still waiting on you. Checking hourly until something changes."

# A recurring job that keeps reporting nothing new while nothing in the app waits on the
# operator (#5859: its work is done, or it waits on GitHub/an outside answer) backs off too,
# silently, after this many consecutive unchanged runs: to hourly, doubling with every further
# quiet run up to once a day. Never stretches a job that already fires this rarely. A run that
# posts a card, an edit or a cancel restores the job's own cadence.
_IDLE_BACKOFF_AFTER = 6
_IDLE_BACKOFF_MAX_SECONDS = 24 * 3600

# Timestamps are volatile run-to-run — an "as of 09:10" line would defeat the repeat
# guard — so they normalize to a placeholder before hashing: ISO dates/datetimes and
# clock times (with optional seconds/offset/meridiem).
_CARD_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?(?:\s?[AaPp][Mm])?\b"
)


def _is_no_update_reply(text: str) -> bool:
    """Whether a completed fire's answer is an explicit quiet reply (bd-x66jt): exactly
    ``NO_UPDATE``, or ending with a ``NO_UPDATE`` line. Only the FINAL line counts —
    an answer that merely mentions the sentinel mid-text still posts."""
    lines = text.strip().splitlines()
    return bool(lines) and lines[-1].strip() == _NO_UPDATE


def _scheduled_card_digest(text: str) -> str:
    """Hash of a result card's final text with whitespace collapsed and timestamps
    normalized, so a re-run differing only in an "as of"-style stamp or formatting
    reads as the same report."""
    normalized = " ".join(_CARD_TIMESTAMP_RE.sub("<ts>", text).split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _job_generation(job) -> str:
    """Key separating a job id's generations: cancel-and-recreate on the same id mints
    a fresh ``created_at``, so the new generation's first fire is never suppressed as
    a repeat of the dead generation's last card."""
    return str(getattr(job, "created_at", "") or "")


def _remember_scheduled_card(fingerprint: dict | None) -> None:
    """Record a just-PUBLISHED card's fingerprint for the repeat guard. ``None``
    (a payload built before the guard existed, or a test's hand-rolled payload)
    records nothing."""
    if fingerprint:
        _SCHEDULED_CARD_HASHES[fingerprint["job_id"]] = (fingerprint["generation"], fingerprint["digest"])
        if fingerprint.get("expiry_notice"):
            marker = getattr(STATE.scheduler, "mark_expiry_notice_sent", None)
            if callable(marker):
                marker(fingerprint["job_id"], fingerprint["generation"])


def _record_run_report(job_id: str, task_id: str, reported: bool) -> None:
    """Stamp a completed scheduled run's history entry with whether it reported
    (#5543): its result card posted (``True``) or it had nothing to report
    (``False``). The scheduler's ``occurrences`` ledger is the one run-history
    source (ADR 0135 D8), so this only hands it the decision made here. Best-effort:
    a backend without the method, or any failure, just leaves the run unknown."""
    recorder = getattr(getattr(STATE, "scheduler", None), "record_run_report", None)
    if not callable(recorder) or not job_id or not task_id:
        return
    try:
        recorder(job_id, task_id, reported)
    except Exception:  # noqa: BLE001 — history bookkeeping never breaks a delivery
        log.exception("[scheduler] could not record whether job %s reported", job_id)


_BLANK_RUN = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)+")


def _delivered_answer(outcome) -> str:
    """The answer a surface WITHOUT tool cards shows for a turn (#5809): the Activity feed,
    a scheduled-report card, and whatever forwards them (a Discord DM). A completed turn
    that called tools shows its closing answer — the text after its last tool call —
    rather than every model call's preamble joined; anything else shows the full text.
    Runs of blank lines (tool-only model calls leave them) collapse to one."""
    text = getattr(outcome, "text", "") or ""
    answer = getattr(outcome, "answer", "") or ""
    if answer and str(getattr(outcome, "state", "") or "completed") == "completed":
        text = answer
    text = extract_output(text) or text
    return _BLANK_RUN.sub("\n\n", text)


def _job_origin_session(job_id: str) -> str:
    """The ``origin_session`` stamped on scheduler job ``job_id``, or ``""``.

    Feed attribution for a job-session turn (ADR 0129): best-effort — a one-shot row
    deleted at settle time, or no scheduler at all, just loses the origin link; the
    turn's execution context still attributes the work."""
    if not (job_id or "").strip():
        return ""
    getter = getattr(getattr(STATE, "scheduler", None), "get_job", None)
    if not callable(getter):
        return ""
    try:
        job = getter(job_id.strip())
    except Exception:  # noqa: BLE001 — attribution is best-effort, never breaks the hook
        return ""
    return (getattr(job, "origin_session", "") or "").strip() if job else ""


def _schedule_expiry_notice(job) -> str:
    """Warn within a day, or on the last run before a longer cron interval crosses TTL."""
    from scheduler.interface import is_cron, job_expires_at, parse_iso_to_utc

    if getattr(job, "expiry_notice_sent", False) or not is_cron(job.schedule):
        return ""
    try:
        expiry = job_expires_at(job)
        now = datetime.now(UTC)
        next_fire = parse_iso_to_utc(job.next_fire) if getattr(job, "next_fire", None) else now
        if expiry and expiry <= max(now + timedelta(days=1), next_fire):
            return f"Schedule {job.id} expires at {expiry.isoformat()}. Renew it to keep this recurring work running."
        limit = getattr(job, "max_fires", None)
        if limit is not None and getattr(job, "fire_count", 0) + 2 >= limit:
            return f"Schedule {job.id} will end after {limit} fires. Renew it to keep this recurring work running."
    except ValueError:
        log.warning("[scheduler] cannot read expiry for job %s", job.id)
    return ""


def _scheduled_home_session() -> str:
    """Home's delivery destination while enabled; unavailable storage keeps Activity."""
    from runtime.flags import flag_enabled
    from runtime.home_session import FLAG_ID, home_session_id

    if not flag_enabled(FLAG_ID):
        return ""
    try:
        return home_session_id()
    except OSError:
        log.warning("[scheduler] Home state unavailable", exc_info=True)
        return ""


def _scheduled_result_session(job) -> str:
    """The session a job's result card targets, or "" when it has none.

    A job whose ``result_destination`` is ``"home"`` targets Home even when a chat
    created it; with Home disabled or unavailable it keeps its origin chat. Any other
    job targets its origin chat, falling back to Home only when it has none. Only the
    card's destination moves — the job still runs on its own ``job:`` session."""
    if job is None:
        return ""
    origin = (getattr(job, "origin_session", "") or "").strip()
    if not origin or getattr(job, "result_destination", "origin") == "home":
        return _scheduled_home_session() or origin
    return origin


def _scheduled_delivery_payload(outcome) -> dict | None:
    """Build the ``scheduler.completed`` event payload for a scheduled fire whose
    result should surface in the chat that created it (#2990), or ``None`` when this
    turn isn't such a fire. Sync so the guards + shaping are unit-testable
    without a task store or event loop.

    Returns ``None`` (no delivery) when: the turn isn't a ``scheduler`` fire; it's a
    ``wait:`` resume (already runs IN its chat — or, for a background wait, on its
    owning job session — surfaced by chat.resumed / the Activity feed); the job has
    no ``origin_session`` and Home is disabled or unavailable; the destination (the
    origin chat, or Home for a job whose ``result_destination`` is ``"home"``)
    is the Activity thread itself or another job's execution session (ADR 0129 — no
    chat reads those; the feed carries the result); or the fire already ran IN
    the origin session (a one-shot resume — chat.resumed covers it, no double-delivery).

    Also ``None`` when a COMPLETED run has nothing new to report (bd-x66jt): an empty
    final answer or an explicit ``NO_UPDATE`` quiet reply, or a normalized answer equal
    to the last card delivered for the same job generation. The run itself is still
    recorded (occurrence, Activity entry) — only the chat card is suppressed, and the
    run's history entry is stamped ``reported: false`` (#5543). Errors and failed turns
    always post."""
    if getattr(outcome, "origin", "") != "scheduler":
        return None
    job_id = (getattr(outcome, "trigger", "") or "").strip()
    if not job_id or job_id.startswith("wait:"):
        return None
    scheduler = getattr(STATE, "scheduler", None)
    getter = getattr(scheduler, "get_job", None)
    job = None
    if callable(getter):
        try:
            job = getter(job_id)
        except Exception:  # noqa: BLE001 — a lookup failure just means no card
            job = None
    origin = _scheduled_result_session(job)
    if not origin or origin == ACTIVITY_CONTEXT or origin.startswith(JOB_CONTEXT_PREFIX):
        return None
    context_id = str(getattr(outcome, "context_id", "") or "")
    if context_id == origin:
        return None
    text = _delivered_answer(outcome)
    summary = text.strip()
    state = str(getattr(outcome, "state", "") or "completed")
    if not summary and state not in ("completed", "canceled"):
        # A fire that failed before it said anything (#5106: one stopped while it waited
        # for its thread) — the card says why, not an empty "failed".
        summary = str(getattr(outcome, "error", "") or "").strip()
    status = state if state in ("completed", "canceled") else "failed"
    # Card fingerprint (bd-x66jt): the job's generation + a hash of the normalized full
    # text, recorded only when the card actually publishes. The repeat guard reads it
    # for COMPLETED runs only; a failed/canceled card still posts AND overwrites the
    # stored hash, so a recovery run repeating the last good answer reads as news again.
    generation = _job_generation(job)
    digest = _scheduled_card_digest(summary)
    notice = _schedule_expiry_notice(job)
    if status == "completed" and notice:
        if not summary or _is_no_update_reply(summary) or _SCHEDULED_CARD_HASHES.get(job_id) == (generation, digest):
            summary = ""
    if status == "completed" and not notice:
        if not summary or _is_no_update_reply(summary):
            # Nothing new to report: no empty card, no NO_UPDATE card. The occurrence
            # and the Activity entry still record the run.
            log.info("[scheduler] job %s reported nothing new — skipping the result card", job_id)
            _record_run_report(job_id, getattr(outcome, "task_id", "") or "", False)
            return None
        if _SCHEDULED_CARD_HASHES.get(job_id) == (generation, digest):
            log.info(
                "[scheduler] job %s repeated its last delivered result — skipping the result card",
                job_id,
            )
            _record_run_report(job_id, getattr(outcome, "task_id", "") or "", False)
            return None
    if len(summary) > _SCHEDULED_SUMMARY_CAP:
        summary = summary[:_SCHEDULED_SUMMARY_CAP].rstrip() + "…"
    if notice:
        summary = f"{summary}\n\n{notice}".strip()
    # Recurring collapse (r4): the first card DELIVERED for this job generation renders
    # full; later ones collapse to a compact chip. Keyed off the repeat guard's
    # delivered-card memory, NOT ``fire_count`` (bd-x66jt): quiet or repeated runs fire
    # without posting, so counting fires would shrink a job's very first visible card
    # to a chip no one had seen in full.
    last_delivered = _SCHEDULED_CARD_HASHES.get(job_id)
    collapse = bool(last_delivered and last_delivered[0] == generation)
    return {
        "job_id": job_id,
        "origin_session": origin,
        "fired_at": datetime.now(UTC).isoformat(),
        "summary": summary,
        "status": status,
        "collapse": collapse,
        "schedule": str(getattr(job, "schedule", "") or ""),
        "activity_context": context_id or ACTIVITY_CONTEXT,
        "task_id": getattr(outcome, "task_id", "") or "",
        # Delivery bookkeeping, not card content — popped before the event publishes,
        # then recorded so the NEXT fire's repeat guard sees this card as delivered.
        "card_fingerprint": {
            "job_id": job_id, "generation": generation, "digest": digest, "expiry_notice": notice,
        },
    }


def _followup_job_info(outcome):
    """``(job, origin, generation)`` for a scheduled fire that is a *backoff candidate* —
    a RECURRING job that delivers a result card to a chat — else ``(None, "", "")``.

    Mirrors the up-front guards of ``_scheduled_delivery_payload`` (origin ``scheduler``,
    a non-``wait:`` job id, an origin chat that isn't Activity / another job session, and
    a fire that didn't run in that chat) and additionally requires a cron schedule, so a
    one-shot or a ``wait:`` resume is never a candidate (ADR 0129 S14). For a candidate,
    ``_scheduled_delivery_payload`` returning ``None`` means exactly "a completed run with
    nothing new" — every other reason it returns ``None`` fails a guard here too."""
    from scheduler.interface import is_cron

    if getattr(outcome, "origin", "") != "scheduler":
        return None, "", ""
    job_id = (getattr(outcome, "trigger", "") or "").strip()
    if not job_id or job_id.startswith("wait:"):
        return None, "", ""
    scheduler = getattr(STATE, "scheduler", None)
    getter = getattr(scheduler, "get_job", None)
    job = None
    if callable(getter):
        try:
            job = getter(job_id)
        except Exception:  # noqa: BLE001 — a lookup failure just means no backoff
            job = None
    if job is None or not is_cron(str(getattr(job, "schedule", "") or "")):
        return None, "", ""
    origin = (getattr(job, "origin_session", "") or "").strip()
    if not origin or origin == ACTIVITY_CONTEXT or origin.startswith(JOB_CONTEXT_PREFIX):
        return None, "", ""
    if str(getattr(outcome, "context_id", "") or "") == origin:
        return None, "", ""
    return job, origin, _job_generation(job)


def _followup_waiting_on_operator(origin_session: str) -> bool:
    """Whether the chat that created a follow-up is waiting on the operator (ADR 0129
    S14): a task in status ``waiting`` for that session, or a pending decision for it.

    Reads the in-process tasks / decision stores synchronously (both are sqlite). Fail
    quiet — ANY read error means "not waiting", so an unreadable store never arms a
    backoff; the delivery itself is unaffected."""
    sid = (origin_session or "").strip()
    if not sid:
        return False
    try:
        store = getattr(STATE, "tasks_store", None)
        if store is not None:
            for task in store.list(session_id=sid):
                if str(task.get("status") or "").strip().lower() == "waiting":
                    return True
    except Exception:  # noqa: BLE001 — a raising tasks store means no backoff
        return False
    try:
        decisions = getattr(STATE, "decision_store", None)
        if decisions is not None and decisions.list(state="pending", session_id=sid):
            return True
    except Exception:  # noqa: BLE001 — a raising decision store means no backoff
        return False
    return False


def register_followup_waiting_check() -> None:
    """Wire the server's waiting re-test into the scheduler's follow-up backoff registry.

    The scheduler owns neither the tasks nor the decision store (import layering), so the
    server — which does — injects ``_followup_waiting_on_operator`` here; the scheduler calls
    it each tick for a backed-off job and clears the backoff the moment the chat stops
    waiting. This runs at boot (``agent_init``) so a backoff reloaded from the store after a
    restart is still cleared early, before any new arm has run to wire the predicate; the
    arm path (``_apply_followup_backoff``) also calls it. Idempotent."""
    from scheduler import followup_backoff

    followup_backoff.set_waiting_check(_followup_waiting_on_operator)


def _bump_unchanged_run(job_id: str, generation: str) -> int:
    """Increment this job generation's consecutive-unchanged count and return it. A
    stored count from an earlier generation (cancel-and-recreate) restarts at 1."""
    prev_gen, prev = _SCHEDULED_UNCHANGED_RUNS.get(job_id, ("", 0))
    count = (prev + 1) if prev_gen == generation else 1
    _SCHEDULED_UNCHANGED_RUNS[job_id] = (generation, count)
    return count


def _reset_followup(job_id: str, generation: str) -> None:
    """Clear a job's unchanged-run count AND its backoff — the follow-up resumed its
    normal cadence (a card posted / failed / canceled, or the chat stopped waiting)."""
    from scheduler import followup_backoff

    _SCHEDULED_UNCHANGED_RUNS.pop(job_id, None)
    followup_backoff.clear(job_id, generation)


def _followup_waiting_card(job, origin: str, generation: str, *, task_id: str) -> dict:
    """The one-time "still waiting on you" card, shaped like a normal scheduled card so
    the console renders it (ADR 0129 S14). No ``card_fingerprint`` — it must not feed the
    content repeat guard, and its own text never needs suppressing."""
    collapse = bool(_SCHEDULED_CARD_HASHES.get(job.id, (None,))[0] == generation)
    return {
        "job_id": job.id,
        "origin_session": origin,
        "fired_at": datetime.now(UTC).isoformat(),
        "summary": _FOLLOWUP_WAITING_SUMMARY,
        "status": "completed",
        "collapse": collapse,
        "schedule": str(getattr(job, "schedule", "") or ""),
        "activity_context": ACTIVITY_CONTEXT,
        "task_id": task_id or "",
    }


def _apply_idle_backoff(job, generation: str, count: int) -> None:
    """Back off a quiet recurring job nothing in the app is waiting on (#5859): from the
    ``_IDLE_BACKOFF_AFTER``-th unchanged run, skip fires for an hour, doubling per further
    quiet run up to a day — unless the job already fires that rarely. No card: there is
    nothing for the operator to do; a run with news restores the cadence."""
    from scheduler import followup_backoff

    if count < _IDLE_BACKOFF_AFTER:
        return
    seconds = min(_FOLLOWUP_BACKOFF_SECONDS * 2 ** (count - _IDLE_BACKOFF_AFTER), _IDLE_BACKOFF_MAX_SECONDS)
    interval = followup_backoff.cron_interval_seconds(str(getattr(job, "schedule", "") or ""))
    if interval is None or interval >= seconds:
        return
    followup_backoff.set_backoff(job.id, generation, (datetime.now(UTC) + timedelta(seconds=seconds)).timestamp(), kind="idle")
    log.info(
        "[scheduler] job %s has reported nothing new %d times in a row — next check in %d min",
        job.id, count, seconds // 60,
    )


def _apply_followup_backoff(outcome, payload):
    """Fold the follow-up backoff into the delivery decision (ADR 0129 S14, #5270).

    Given the normal card ``payload`` (``None`` when there is nothing new to post),
    returns the payload to actually deliver — the original, a substituted one-time
    "still waiting" card, or ``None`` — and updates the per-job unchanged-run count and
    the shared backoff registry as a side effect. A no-op (returns ``payload``) for any
    turn that isn't a recurring scheduled fire delivering to a chat."""
    from scheduler import followup_backoff

    job, origin, generation = _followup_job_info(outcome)
    if job is None:
        return payload
    if payload is not None:
        # The run produced a card — new content, a failure or a cancellation. The chat
        # got news, so the streak and any backoff clear (resume).
        _reset_followup(job.id, generation)
        return payload
    # A candidate with no payload ⟺ a completed run with nothing new (bd-x66jt).
    if followup_backoff.take_streak_restart(job.id, generation):
        # The job was edited, or the wait it backed off for ended: its unchanged-run streak
        # starts over, so the first quiet run after can't arm a long idle backoff. The gate
        # clearing an idle backoff because the chat STARTED waiting isn't one of these — the
        # streak holds, so the waiting card still goes out on the next quiet run.
        _SCHEDULED_UNCHANGED_RUNS.pop(job.id, None)
    count = _bump_unchanged_run(job.id, generation)
    if count < _FOLLOWUP_BACKOFF_AFTER:
        return None
    if not _followup_waiting_on_operator(origin):
        # Quiet, and the chat isn't waiting on the operator. A WAITING backoff from before
        # is stale (the task was answered / the decision settled): drop it AND the streak —
        # runs counted during the wait must not arm an idle backoff the moment it ends.
        if followup_backoff.backoff_kind(job.id, generation) == "waiting":
            _reset_followup(job.id, generation)
            return None
        _apply_idle_backoff(job, generation, count)
        return None
    # Quiet AND waiting past the threshold: back off to hourly. Post the card only on the
    # transition into backoff; a later hourly fire that is still quiet-and-waiting just
    # extends the deadline with no new card. Register the waiting re-check so the scheduler
    # can clear this backoff the moment the chat stops waiting (it owns neither store —
    # import layering — so the server, which does, injects its waiting test here). Idempotent.
    register_followup_waiting_check()
    # An idle backoff (#5859) said nothing to the chat, so the move into waiting still gets its card.
    already = followup_backoff.backoff_until(job.id, generation) if followup_backoff.backoff_kind(job.id, generation) == "waiting" else None
    followup_backoff.set_backoff(
        job.id, generation, (datetime.now(UTC) + timedelta(seconds=_FOLLOWUP_BACKOFF_SECONDS)).timestamp()
    )
    if already is not None:
        return None
    log.info("[scheduler] job %s is quiet and its chat is waiting on you — backing off to hourly", job.id)
    # The waiting test above reads the chat that created the follow-up; the card itself
    # goes wherever the job's results go (Home for ``result_destination`` "home").
    return _followup_waiting_card(
        job, _scheduled_result_session(job) or origin, generation, task_id=getattr(outcome, "task_id", "") or ""
    )


def _is_recent(last_updated, now, window_s: int) -> bool:
    """Whether ``last_updated`` is within ``window_s`` seconds of ``now`` (#2990 r3).
    A ``None`` timestamp counts as recent (can't prove staleness → don't suppress);
    naive datetimes are read as UTC (the task store persists UTC)."""
    if last_updated is None:
        return True
    if getattr(last_updated, "tzinfo", None) is None:
        last_updated = last_updated.replace(tzinfo=UTC)
    return (now - last_updated).total_seconds() <= window_s


def _plugin_form_callback_in(status_json: Any) -> str:
    """The ``plugin_callback_id`` a parked task's status message carries, or "". The store
    keeps the status as proto JSON; the hitl-v1 DataPart's payload sits under ``data``
    (nested once more under a ``DataPart``-shaped encoding), so both spellings are read."""
    if not isinstance(status_json, dict):
        return ""
    message = status_json.get("message")
    parts = message.get("parts") if isinstance(message, dict) else None
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        data = p.get("data")
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            data = data["data"]
        if isinstance(data, dict) and data.get("plugin_callback_id"):
            return str(data["plugin_callback_id"])
    return ""


async def settle_plugin_form_task(session_id: str) -> bool:
    """Complete the task a plugin composer-form parked (#1701 Slice 2, #3470).

    The form rides the same ``input_required`` frame the agent HITL uses so the console
    renders the card, but it is not a graph interrupt: its answers go to
    ``POST /api/chat/commands/submit``, which never touched the A2A task. Left in
    ``input_required`` (a state the TTL sweep deliberately skips) the session's latest task
    read as "waiting on the operator" forever — a fleet roster parked the member on every
    probe. The executor cannot finish it itself (the SDK's consumer treats input_required
    as the stream's final event), so the redeem route calls this once the wizard is done.
    A direct row update, like the store's own reapers: the SDK store scopes ``get``/``save``
    by the request's owner, which the redeem route does not have. The status message (the
    card) stays in the record; only the state and its timestamp move. Best-effort: returns
    whether a parked plugin-form task was completed."""
    engine = getattr(STATE, "a2a_task_engine", None)
    sid = str(session_id or "").strip()
    if engine is None or not sid:
        return False
    try:
        from a2a.server.tasks.database_task_store import TaskModel
        from a2a_impl.stores import task_public_filter
        from sqlalchemy import select, update
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from a2a_impl.stores import task_newest_first

        session_maker = async_sessionmaker(engine, expire_on_commit=False)
        async with session_maker() as session:
            row = (
                await session.execute(
                    select(TaskModel.id, TaskModel.status)
                    .where(TaskModel.context_id == sid).where(await task_public_filter(await session.connection()))
                    # The newest-CREATED turn, like the durable turns reader (#3963).
                    .order_by(*task_newest_first(TaskModel, engine.dialect.name))
                    .limit(1)
                )
            ).first()
            if row is None:
                return False
            task_id, status_json = row
            if not isinstance(status_json, dict) or str(status_json.get("state") or "") != "TASK_STATE_INPUT_REQUIRED":
                return False
            if not _plugin_form_callback_in(status_json):
                return False  # a real HITL pause: the operator's answer resumes it, nothing else may end it
            now = datetime.now(UTC)
            blob = {**status_json, "state": "TASK_STATE_COMPLETED", "timestamp": now.isoformat().replace("+00:00", "Z")}
            result = await session.execute(
                update(TaskModel)
                .where(TaskModel.id == task_id, TaskModel.status["state"].as_string() == "TASK_STATE_INPUT_REQUIRED")
                .values(status=blob, last_updated=now)
            )
            await session.commit()
        if not (result.rowcount or 0):
            return False
        log.info("[a2a] plugin form redeemed — completed its parked task %s in %s", task_id, sid)
        return True
    except Exception:  # noqa: BLE001 — a redeem must never fail on this bookkeeping
        log.exception("[a2a] could not settle the plugin-form task for %s — it stays input_required", sid)
        return False


async def _session_recently_active(session_id: str, *, window_s: int = _SCHEDULED_STALE_WINDOW_S) -> bool:
    """Has ``session_id`` had a turn within ``window_s`` seconds? (#2990 r3)

    Reads the A2A task store — the durable per-session turn log. Best-effort: returns
    True on any uncertainty (no engine / read error / no rows), because the guard exists
    to skip *known-stale* sessions, not to demand a positive liveness proof."""
    engine = getattr(STATE, "a2a_task_engine", None)
    if engine is None:
        return True
    try:
        from a2a.server.tasks.database_task_store import TaskModel
        from a2a_impl.stores import task_public_filter
        from sqlalchemy import func, select

        async with engine.connect() as conn:
            latest = (
                await conn.execute(select(func.max(TaskModel.last_updated)).where(TaskModel.context_id == session_id).where(await task_public_filter(conn)))
            ).scalar()
    except Exception:  # noqa: BLE001 — a read failure must not suppress a delivery
        return True
    return _is_recent(latest, datetime.now(UTC), window_s)


# Importance of a scheduled-result notice (ADR 0135 D11): fixed here by the code path
# that raises it, never chosen by the model or read from the run's answer.
_SCHEDULED_NOTICE_IMPORTANCE = "normal"


def _notify_scheduled_card(payload: dict) -> None:
    """Tell the operator, through the one notice seam (ADR 0135 D8, #5537), that a
    scheduled result card just posted to its owner chat. Called only from
    ``_post_scheduled_card`` — so the card's own guards (empty, ``NO_UPDATE``, repeat,
    stale chat) are the notice's guards, with no second skip logic. Best-effort: a
    notice failure never affects the card that already published. The notice seam also
    calls write_home_entry once, sharing the card's notice id, kind and importance. The
    Home entry also carries the run's ``activity_context`` and ``task_id``, so the console
    can open the run's full answer from the entry (the notice text is the capped summary)."""
    try:
        from graph.decisions import _console_link  # the same chat link a decision notice carries
        from graph.plugins.chat_surface import notify_chat_surfaces

        status = str(payload.get("status") or "completed")
        lead = f"Scheduled run {payload['job_id']} {status}"
        summary = str(payload.get("summary") or "").strip()
        notify_chat_surfaces(
            f"{lead}: {summary}" if summary else f"{lead}.",
            _console_link(payload["origin_session"]),
            kind="review",
            importance=_SCHEDULED_NOTICE_IMPORTANCE,
            notice_id=payload.get("notice_id"),
            source="scheduler",
            home_meta={
                "activity_context": payload.get("activity_context") or None,
                "task_id": payload.get("task_id") or None,
            },
        )
    except Exception:  # noqa: BLE001 — delivery of the card must never fail on the notice
        log.exception("[scheduler] could not queue the result notice for job %s", payload.get("job_id"))


def _post_scheduled_card(payload: dict, fingerprint: dict | None) -> None:
    """The single point where a scheduled result card IS posted: publish the card,
    record its fingerprint for the repeat guard, and send exactly one typed notice."""
    from uuid import uuid4

    payload = {**payload, "notice_id": uuid4().hex}
    _event_bus.publish("scheduler.completed", payload)
    _remember_scheduled_card(fingerprint)
    # Run history (#5543): the run's OWN result card posted. A fingerprint-less
    # payload is the follow-up "still waiting" card — that run itself stayed quiet
    # and was already recorded so. Failed and canceled runs keep ``reported`` unknown.
    if fingerprint and str(payload.get("status") or "") == "completed":
        _record_run_report(str(payload.get("job_id") or ""), str(payload.get("task_id") or ""), True)
    _notify_scheduled_card(payload)


async def _deliver_scheduled(payload: dict) -> bool:
    """Publish a scheduled fire's result card, skipping one-shot jobs whose origin
    session is stale (#2990 r3). Returns whether it published. Best-effort — never raises.
    A published card's fingerprint feeds the repeat guard (bd-x66jt); a skipped one records
    nothing, so the same result still posts once the chat wakes. Recurring results and expiry notices
    reach idle owner chats: standing work must not depend on the operator replying.
    Home receives one-shot results regardless of its last operator turn."""
    from scheduler.interface import is_cron

    origin = payload["origin_session"]
    fingerprint = payload.pop("card_fingerprint", None)
    try:
        if (
            not is_cron(str(payload.get("schedule") or ""))
            and origin != await asyncio.to_thread(_scheduled_home_session)
            and not await _session_recently_active(origin)
            and not (fingerprint and fingerprint.get("expiry_notice"))
        ):
            log.info(
                "[scheduler] session %s idle > 24h — skipping one-shot result card for job %s (result stays in Activity)",
                origin,
                payload["job_id"],
            )
            return False
        # Another queued delivery may have published while this one awaited liveness.
        if fingerprint and fingerprint.get("expiry_notice"):
            getter = getattr(STATE.scheduler, "get_job", None)
            current = getter(payload["job_id"]) if callable(getter) else None
            if current and _job_generation(current) == fingerprint["generation"] and current.expiry_notice_sent:
                return False
        _post_scheduled_card(payload, fingerprint)
        log.info(
            "[scheduler] delivered %s result card for job %s → session %s",
            payload.get("status") or "completed",
            payload["job_id"],
            origin,
        )
        return True
    except Exception:  # noqa: BLE001
        log.exception("[scheduler] scheduled delivery failed for %s", payload["job_id"])
        return False


def _handle_scheduled_delivery(outcome) -> None:
    """Deliver a scheduled fire's result back to the chat that created the schedule
    (#2990). A cron runs in Activity (a `wait`/resume runs back in its chat), but if the
    schedule was created from a chat we stamped it as the job's ``origin_session``; after
    the fired turn completes, push a ``scheduler.completed`` event carrying a result
    summary so the console renders a ScheduledReportCard — a full card on the first fire,
    a compact dismissable chip on recurring re-fires — right where the operator set the
    schedule up, instead of it hiding in Activity.

    The stale-session check reads the async task store, so it runs off this sync hook.
    Best-effort — never raises into the terminal hook. (Since ADR 0129 a cron runs on
    its own isolated ``job:`` session rather than Activity; the origin-chat card below
    is unchanged, and the feed entry comes from the job-provenance append in
    ``_a2a_terminal``.)"""
    payload = _scheduled_delivery_payload(outcome)
    # ADR 0129 S14 (#5270): count unchanged runs and, when a recurring follow-up whose
    # chat is waiting on the operator has gone quiet twice, substitute a single "still
    # waiting" card and arm the hourly backoff the scheduler honors. A no-op for every
    # turn that isn't such a fire — the normal payload passes through untouched.
    payload = _apply_followup_backoff(outcome, payload)
    if payload is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # No running loop (a direct unit-test call) — publish inline; the stale guard
        # is a best-effort refinement layered on top of the always-safe bus publish
        # (an unconsumed event creates no ghost session).
        fingerprint = payload.pop("card_fingerprint", None)
        _post_scheduled_card(payload, fingerprint)
        return
    t = loop.create_task(_deliver_scheduled(payload))
    _BG_WAKE_TASKS.add(t)
    t.add_done_callback(_BG_WAKE_TASKS.discard)


def _a2a_terminal(outcome) -> None:
    """A2A terminal hook (ADR 0003 / 0006). Fired by ``ProtoAgentExecutor`` with
    a ``TurnOutcome`` when a turn reaches a terminal state. Records per-turn
    telemetry and surfaces the Activity thread's answer, an ordinary
    peer-delegation outcome (``origin=a2a``) or an isolated job-session turn
    (ADR 0129 — a ``job:`` execution context) on the Activity feed. Peer and job
    turns keep their real A2A context/task identity; ordinary operator chat still
    returns through its own stream and is never duplicated here. Best-effort —
    never raises."""
    from server.chat import finish_live_server_turn

    # First, so a telemetry failure below can't skip it (#3933); the executor's
    # `turn_ended` progress frame is the backstop for paths that never reach this hook.
    finish_live_server_turn(getattr(outcome, "context_id", "") or "", getattr(outcome, "task_id", "") or "")
    try:
        _inbox_turn_ended(outcome)  # a failed now-item turn gives its item back (#5106)
    except Exception:  # noqa: BLE001 — never into the terminal hook
        log.exception("[inbox] now-item turn settlement failed")
    _record_a2a_telemetry(outcome)
    # Scheduled fires (#2990): deliver the result back to the chat that created the
    # schedule as a ScheduledReportCard, whichever thread the fire actually ran in. A
    # no-op for every non-scheduled turn (guarded inside _scheduled_delivery_payload).
    _handle_scheduled_delivery(outcome)
    # Background subagent turns (ADR 0050) live in a dedicated ``background:<id>``
    # context, not the Activity thread — settle the job + notify the UI here, before
    # the Activity early-return below.
    _ctx = str(getattr(outcome, "context_id", "") or "")
    if getattr(outcome, "origin", "") == "background" or _ctx.startswith("background:"):
        _handle_background_terminal(outcome)
        return
    origin = getattr(outcome, "origin", "") or "operator"
    is_peer_turn = origin == "a2a"
    # Job provenance, not context equality (ADR 0129): an isolated ``job:`` execution
    # session is a background job's own thread — a cron fire, a watch reaction, an
    # inbox now-item, a background wait resume. It is NOT a chat someone resumed, so
    # it must never publish ``chat.resumed`` at a session no tab watches; instead it
    # falls through to the feed append below, attributed with its real execution
    # context, trigger and task so the Activity surface can deep-link the execution.
    is_job_turn = _ctx.startswith(JOB_CONTEXT_PREFIX)
    if outcome.context_id != ACTIVITY_CONTEXT and not is_peer_turn and not is_job_turn:
        _surface_resumed_chat_turn(outcome)
        return
    text = _delivered_answer(outcome)
    state = str(getattr(outcome, "state", "") or "completed")
    error = str(getattr(outcome, "error", "") or "")
    # A peer or job failure must read as failed even when the model emitted partial
    # narration first. ``state``/``error`` travel on the event for machine consumers, but
    # the Activity UI renders the text body; append the terminal cause so an operator
    # never mistakes a trailing partial answer for a successful sister-agent handoff —
    # or a background job that died mid-turn for one that finished (a job turn used to
    # carry its state on chat.resumed; the feed entry is its surface now).
    if (is_peer_turn or is_job_turn) and state != "completed" and error.strip():
        label = "A2A turn failed" if is_peer_turn else "Background job turn failed"
        failure = f"**{label}:** {error}"
        text = f"{text.rstrip()}\n\n{failure}" if text.strip() else failure
    if not text.strip():
        return
    trigger = getattr(outcome, "trigger", "") or ""
    priority = getattr(outcome, "priority", "") or ""
    stimulus = getattr(outcome, "stimulus", "") or ""
    # The inbox item this turn drains (docs/design/feed.md §3) — rides the entry and the
    # live event so the Feed can join a queued item to its result. None when the turn
    # wasn't inbox-fired.
    inbox_id = getattr(outcome, "inbox_id", None)
    # Peer and job turns keep their REAL execution context on the feed entry (ADR 0129:
    # the feed deep-links to the actual execution/result); legacy Activity-thread turns
    # keep ``system:activity``, preserving the existing feed history either way.
    feed_context = _ctx if (is_peer_turn or is_job_turn) else ACTIVITY_CONTEXT
    # Origin attribution (ADR 0129): the chat that created a scheduled job, when one
    # exists — read from the live job row, best-effort (a deleted one-shot just loses
    # the link; the execution context above still attributes the work).
    origin_session = _job_origin_session(trigger) if is_job_turn else ""
    # Provenance feed (ADR 0022): durably log the turn + what triggered it + the stimulus it
    # responds to (#1375), so the feed reads as an explicit reply.
    if STATE.activity_log is not None:
        STATE.activity_log.add(
            context_id=feed_context,
            origin=origin,
            trigger=trigger,
            priority=priority,
            state=state,
            text=text,
            task_id=getattr(outcome, "task_id", "") or "",
            stimulus=stimulus,
            origin_session=origin_session,
            inbox_id=inbox_id,
        )
    _event_bus.publish(
        "activity.message",
        {
            "role": "assistant",
            "text": text,
            "context_id": feed_context,
            "origin": origin,
            "trigger": trigger,
            "priority": priority,
            "stimulus": stimulus,
            "state": state,
            "task_id": getattr(outcome, "task_id", "") or "",
            "error": error,
            "origin_session": origin_session,
            "inbox_id": inbox_id,
        },
    )
