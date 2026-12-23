"""Agent stores: the checkpointer, the per-agent SQLite stores, the inbox now-recovery
worker, the background manager, and the telemetry / metrics / ledger stores.

Extracted from ``server/agent_init.py`` (#3829, epic #3804). These are the builders
``_init_langgraph_agent`` / ``_reload_langgraph_agent`` call to put durable state on
``runtime.state.STATE``:

- ``_build_checkpointer`` (+ ``_resolve_checkpoint_db``) — chat history.
- ``_agent_store_db`` — the per-agent store path (inbox / background / activity), constant
  so a rename can't orphan a store (#2382).
- ``_build_inbox_store`` + ``recover_pending_now_inbox_items`` /
  ``_start_inbox_now_recovery_once`` — the ADR 0003 inbox, its boot recovery, and the
  retry-when-free passes (``retry_pending_now_inbox_items_when_free`` — the periodic
  sweep plus ``kick_inbox_now_retry``, which ``turn_control._turn_ended`` fires when
  the last in-flight turn settles).
- ``_build_background_manager`` (+ ``_on_work_terminal``) — ADR 0050 background jobs.
- ``_build_activity_log`` / ``_build_telemetry_store`` / ``_build_metrics_store`` /
  ``_build_ledger_store``.

``server.agent_init`` (and ``server/__init__``) re-export these names so existing callers
keep resolving; agent_init's boot/reload path calls the builders by bare name, so a patch
on ``agent_init._build_inbox_store`` (etc.) still intercepts those callers.

**Patch collaborators here, not on ``agent_init``.** What these functions call by bare
name — ``_agent_store_db``, ``_resolve_checkpoint_db``, ``recover_pending_now_inbox_items``,
``_on_work_terminal``, ``instance_paths``, ``agent_name`` — resolves in THIS module's
globals. The boot-recovery latch ``_INBOX_NOW_RECOVERY_STARTED`` lives only here (it is
deliberately NOT re-exported: a re-exported bool is a stale copy).
"""

import asyncio
import json
import logging
import os
import re
from pathlib import Path

from inbox.store import RECOVERY_MAX_ATTEMPTS
from infra.paths import instance_paths
from runtime.state import STATE
from server import agent_name

log = logging.getLogger("protoagent.server")

_INBOX_NOW_RECOVERY_STARTED = False
# One redelivery pass of undelivered background outcomes per process (#5053).
_BACKGROUND_REDELIVERY_DONE = False
# How far back a boot looks for an outcome that never reached its session. Older than a
# day, the session that asked has moved on; the job stays readable by id regardless.
_BACKGROUND_REDELIVERY_WINDOW_H = 24
_INBOX_NOW_RECOVERY_BATCH_LIMIT = 8
_INBOX_NOW_RECOVERY_RETRY_AFTER_S = 60 * 60
# Bounded retries for a page that keeps refusing delivery. A COUNT, not a clock:
# recoverability after a crash must not wait on wall-time (a stale claim is released
# at startup), while a genuinely undeliverable page still stops replaying.
# Single-sourced in ``inbox.store`` so /api/inbox's ``retries_exhausted`` decoration
# (operator_api may not import server) agrees with the budget enforced here.
_INBOX_NOW_RECOVERY_MAX_ATTEMPTS = RECOVERY_MAX_ATTEMPTS
# Retry-when-free (a pending now page must not wait for the next restart; a pending next
# item must reach an idle agent, not sit forever): a pending now/next item is delivered
# right after the last in-flight turn settles (the turn_control bracket kicks
# ``kick_inbox_now_retry``) PLUS by a bounded periodic sweep — every minute, only while no
# turn holds the agent, a few items per sweep.
_INBOX_NOW_RETRY_INTERVAL_S = 60
_INBOX_NOW_RETRY_SWEEP_LIMIT = 4
_INBOX_NOW_RETRY_LOOP_STARTED = False
# Keeps the fire-and-forget settle-kick tasks from being GC'd mid-flight; the done
# callback discards each. Tests await these to observe a settle kick land — so the
# NEVER-finishing sweep loop lives in its own slot below, not in this set.
_INBOX_NOW_RETRY_TASKS: set = set()
# The periodic sweep task (one per process). Held so it isn't GC'd; kept out of
# _INBOX_NOW_RETRY_TASKS so draining that set can never await an infinite loop.
_INBOX_NOW_RETRY_LOOP_TASK = None
# Single-flight: one retry pass at a time. Two passes can't claim the same item (the
# claim is atomic), but a second pass racing the first could reclaim an item the first
# just restored — burning attempts on an already-answered failure.
_INBOX_NOW_RETRY_ACTIVE = False


def _resolve_checkpoint_db(configured: str) -> str:
    """The durable checkpoint DB — ``instance_root/checkpoints.db`` (per-instance).

    ``configured`` (``config.checkpoint_db_path``) only gates persistence on/off in
    ``_build_checkpointer``; the path itself is the per-instance store, always
    writable, so there's no /sandbox→~/.protoagent fallback dance any more."""
    path = instance_paths().store("checkpoints.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


def _build_checkpointer(config):
    """Durable SQLite checkpointer when ``checkpoint_db_path`` is set, else an
    in-memory saver (history cleared on restart). Falls back to in-memory if the
    SQLite saver can't be built so a bad path never blocks boot."""
    if not getattr(config, "checkpoint_db_path", ""):
        from langgraph.checkpoint.memory import MemorySaver

        return MemorySaver()
    try:
        from graph.checkpointer import build_sqlite_checkpointer, configure_saver

        path = _resolve_checkpoint_db(config.checkpoint_db_path)
        if getattr(config, "checkpoint_vacuum_legacy_on_start", True):
            # BEFORE the saver (or anything else in this process) opens the DB, on the
            # synchronous boot path, so no writer of ours is live. Another process holding
            # the file makes it skip. Best-effort: it never raises.
            from graph.checkpoint_migrate import migrate_legacy_auto_vacuum

            migrate_legacy_auto_vacuum(path)
        saver = build_sqlite_checkpointer(path)
        configure_saver(saver, config)
        STATE.checkpoint_path = path
        log.info("[checkpointer] persistent chat history at %s", path)
        return saver
    except Exception:
        log.exception("[checkpointer] SQLite init failed; using in-memory (history won't persist)")
        from langgraph.checkpoint.memory import MemorySaver

        return MemorySaver()


#: Filename for a per-agent store in its OWN instance-private store dir. A constant, because
#: the dir is already the scope (``instance_root/<store>/``) — see ``_agent_store_db``.
_AGENT_DB = "agent.db"


def _agent_store_db(store: str, *, shared_dir: Path | None = None) -> Path:
    """Path for one of this agent's per-agent SQLite stores (inbox / background / activity).

    These were keyed by ``agent_name()`` — the **editable display name** — so renaming an
    agent silently pointed it at a brand-new empty database: the inbox, the background-results
    history and the activity feed all appeared to vanish. Nothing was deleted (both files sit
    side by side on disk, e.g. ``inbox/traderAgent.db`` next to ``inbox/merchantBot.db``); the
    agent just stopped looking at the old one. The name was never the scope in the first place
    — ``instance_paths().store(...)`` is already private to this instance (a fleet member's is
    inside its own workspace dir) — so the filename is now a constant and a rename can't move
    it.

    ``shared_dir`` (only the inbox's configured ``inbox_db_path``) keeps the name-keyed
    filename: there the namespace is load-bearing, because several agents may be pointed at
    one directory on purpose.

    One-time adoption for existing installs: if the constant path doesn't exist yet but the
    private dir holds exactly one ``*.db``, that file IS this agent's store under its old
    name, so it's used as-is — no move, no copy, nothing to interrupt. Two or more (a
    workspace that survived a rename before this fix) is genuinely ambiguous, so it logs both
    and starts clean at the constant path rather than guessing.
    """
    if shared_dir is not None:
        name = re.sub(r"[^a-zA-Z0-9._-]", "_", agent_name()) or "agent"
        shared_dir.mkdir(parents=True, exist_ok=True)
        return shared_dir / f"{name}.db"

    base = instance_paths().store(store)
    base.mkdir(parents=True, exist_ok=True)
    target = base / _AGENT_DB
    if target.exists():
        return target
    legacy = sorted(p for p in base.glob("*.db") if p.name != _AGENT_DB)
    if len(legacy) == 1:
        log.info("[%s] using this agent's existing store %s (name-keyed, pre-#2382)", store, legacy[0].name)
        return legacy[0]
    if legacy:
        log.warning(
            "[%s] %d name-keyed stores in %s (%s) — an earlier rename left more than one and "
            "nothing on disk says which is current, so starting fresh at %s rather than "
            "guessing. To keep one of them, rename it to %s (or move the others aside) while "
            "the agent is stopped.",
            store,
            len(legacy),
            base,
            ", ".join(p.name for p in legacy),
            _AGENT_DB,
            _AGENT_DB,
        )
    return target


def _build_inbox_store(config):
    """Durable inbound inbox (ADR 0003). ``inbox_db_path`` config (a dir) is used verbatim
    and stays namespaced by agent name; else the per-instance ``instance_root/inbox`` store,
    where the dir is already the scope (see ``_agent_store_db``)."""
    from inbox import InboxStore

    configured = getattr(config, "inbox_db_path", "") or ""
    db = _agent_store_db("inbox", shared_dir=Path(configured).expanduser() if configured else None)
    path = str(db)
    try:
        return InboxStore(path)
    except Exception:
        log.exception("[inbox] failed to build store at %s; inbox disabled", path)
        return None


def _inbox_group_key(item: dict) -> tuple:
    """The batch grouping key (ADR 0129 amendment): exact ``source`` and ``priority`` (so
    ``now`` and ``next`` never mix), plus ``origin_session`` (null and empty both mean
    no origin) and requester provenance, so one turn never lets a member inherit
    another member's chat or requester."""
    from inbox.store import origin_meta_fields

    meta = origin_meta_fields(item.get("origin_meta"))
    return (
        str(item.get("source") or ""),
        str(item.get("priority") or ""),
        str(item.get("origin_session") or ""),
        json.dumps(meta, sort_keys=True, separators=(",", ":")),
    )


async def _plan_inbox_units(store, items: list[dict], *, batch_capable: bool) -> list[dict]:
    """Partition one pass's claimed ``items`` into delivery units, in first-member claim
    order. ``{"item": row}`` is a single (today's per-item path); ``{"members": [...],
    "binding": record|None}`` is a batched turn — ``binding`` set when the members are
    already bound to a live frozen batch (reconcile it: completion-only or a same-identity
    re-send), ``None`` for a new group of two or more unbound items. Without a
    batch-capable hook, or when the binding lookup fails, every item stays a single."""
    # Even ONE claimed item may be a member of a frozen batch: it must reconcile against
    # that batch (never be re-sent alone under the batch identity), so look bindings up
    # whenever the hook can batch.
    if not batch_capable or not items:
        return [{"item": it} for it in items]
    ids = [int(it["id"]) for it in items]
    try:
        batches = await asyncio.to_thread(store.batch_bindings, ids)
        bound = await asyncio.to_thread(store.bound_item_ids, ids)
    except Exception:  # noqa: BLE001 — unknown bindings: never invent a batch
        log.exception("[inbox] now-recovery could not read execution bindings; delivering per item")
        return [{"item": it} for it in items]
    units: list[dict] = []
    by_batch: dict[str, dict] = {}
    groups: dict[tuple, dict] = {}
    for it in items:
        item_id = int(it["id"])
        record = batches.get(item_id)
        if record is not None:
            unit = by_batch.get(record["context_id"])
            if unit is None:
                unit = by_batch[record["context_id"]] = {"members": [], "binding": record}
                units.append(unit)
            unit["members"].append(it)
            continue
        if item_id in bound or it.get("recovery_accepted_at"):
            # An existing singleton binding stays a singleton delivery; an accepted-but-
            # unmarked row completes on its own, as before.
            units.append({"item": it})
            continue
        key = _inbox_group_key(it)
        unit = groups.get(key)
        if unit is None:
            unit = groups[key] = {"members": [], "binding": None}
            units.append(unit)
        unit["members"].append(it)
    # A new group of one keeps today's per-item identity and wire shape.
    return [
        {"item": u["members"][0]} if "members" in u and u["binding"] is None and len(u["members"]) == 1 else u
        for u in units
    ]


async def recover_pending_now_inbox_items(
    *,
    limit: int = _INBOX_NOW_RECOVERY_BATCH_LIMIT,
    retry_after_s: int = _INBOX_NOW_RECOVERY_RETRY_AFTER_S,
    max_attempts: int = _INBOX_NOW_RECOVERY_MAX_ATTEMPTS,
    priorities: tuple[str, ...] = ("now",),
    is_busy=None,
    reconcile: bool = True,
    now=None,
) -> dict[str, int]:
    """One bounded recovery pass for pending inbox items — the boot backlog drain AND the
    body of every retry-when-free pass (settle kick / 60s sweep).

    ``priorities`` selects the tiers to deliver: ``("now",)`` for boot recovery and the
    now-page backstop; the idle retry-when-free sweep passes ``("now", "next")`` so an idle
    agent also runs a queued next item, in priority-then-age order. Claimed next items fire
    a turn the same way now pages do (via ``STATE.inbox_now_delivery``); the ``is_busy``
    gate keeps a next item from running during a turn (``next`` means after the current
    work, not never).

    The inbox store owns the bounded claim/dedup policy: ``claim_now_recovery_batch``
    atomically claims the batch so a concurrent consumer can't double-deliver a
    still-pending page while we await its turn. Delivery flows through
    ``STATE.inbox_now_delivery``, the accepted self-A2A hook registered by ``server.a2a``
    and used by newly posted ``now`` pages. An accepted item is then marked delivered;
    an unfired item is restored to pending with actionable failure evidence so pull
    fallback still works.

    ``is_busy`` (the retry-when-free passes) is consulted before each fire: a turn that
    took the agent mid-pass hands the rest of the batch back WITH its attempts refunded —
    waiting out a busy stretch never spends the bounded retry budget, only a genuine
    (non-busy) failure does. Once such a failure spends the last attempt, the item's
    exhaustion is recorded as a visible ``failed`` row on the Activity feed (with the
    reason) — never as an operator page.

    A claimed item that already carries a durable ``recovery_accepted_at`` (delivery was
    accepted on a prior pass but its ``mark_delivered`` write failed) is COMPLETED here —
    marked delivered without re-firing — so a restart cannot turn a recorded mark-failure
    into a duplicate Activity turn.
    """
    import asyncio

    store = STATE.inbox_store
    if store is None:
        return {"claimed": 0, "accepted": 0, "failed": 0}

    # BOOT-ONLY reconciliation (``reconcile``): both releases below undo leases that are
    # only ever stale when the process that took them is GONE. A retry-when-free pass runs
    # in a live process (``reconcile=False``), where another pass's claim may be awaiting
    # its fire — releasing it would hand the same page to two owners.
    if reconcile:
        # Direct messages (thread delivery): a claim nobody acked belongs to a process that
        # died between claiming it and getting the note into chat state. Hand those out
        # again. This runs HERE, once at startup, and not in the store's constructor: the
        # store is rebuilt on a settings reload and by the MCP sidecar, and releasing there
        # would undo a claim whose model call is still running.
        try:
            orphaned = await asyncio.to_thread(store.release_orphaned_thread_claims)
            if orphaned:
                log.warning(
                    "[inbox] re-offering %d direct message(s) claimed but never shown before the last exit",
                    orphaned,
                )
        except Exception:  # noqa: BLE001 — recovery is best-effort; the messages stay claimed
            log.exception("[inbox] could not release orphaned direct-message claims")

        # Any recovery claim still set at startup was taken by a process that is gone: the
        # claim is an in-process lease. Left in place it hides the page from recovery AND
        # from the pull fallback until the lease ages out, so a crash between claim and
        # deliver used to cost an operator alert a full retry window — and a replacement
        # process booting inside that window could not reclaim it at all.
        try:
            stale = await asyncio.to_thread(
                store.reset_stale_recovery_claims,
                retry_after_s=retry_after_s,
                now=now,
            )
            if stale:
                log.info("[inbox] now-recovery released %d stale claim(s) from a prior process", stale)
        except Exception:  # noqa: BLE001 — reconciliation must not break boot
            log.exception("[inbox] now-recovery could not release stale claims")

    try:
        items = await asyncio.to_thread(
            store.claim_now_recovery_batch,
            limit=limit,
            retry_after_s=retry_after_s,
            max_attempts=max_attempts,
            priorities=priorities,
            now=now,
        )
    except Exception:  # noqa: BLE001 — recovery must not break boot
        log.exception("[inbox] now-recovery claim failed")
        return {"claimed": 0, "accepted": 0, "failed": 0}

    # Pages older than RECOVERY_MAX_AGE (24h) are left pending for the check_inbox pull
    # (one call, no waking turn each) rather than claimed and fired one self-A2A turn
    # apiece (#5256). Surface how many were left so the backlog is visible once per pass.
    # Best-effort: a failure here is logged and never breaks the pass.
    try:
        stale_left = await asyncio.to_thread(
            store.count_stale_recovery_items,
            priorities=priorities,
            now=now,
        )
        if stale_left > 0:
            log.info("[inbox] now-recovery left %d item(s) older than 24h for check_inbox", stale_left)
    except Exception:  # noqa: BLE001 — the stale count is diagnostic; never break the pass
        log.exception("[inbox] now-recovery could not count stale items")

    accepted = 0
    failed = 0
    if not items:
        return {"claimed": 0, "accepted": 0, "failed": 0}

    async def _deliver(item: dict) -> bool:
        import time

        guard = getattr(STATE, "storm_guard", None)
        if guard is not None and not guard.allow(time.monotonic()):
            log.warning("[inbox] storm guard suppressed now-recovery for item %s", item.get("id"))
            return False
        delivery = getattr(STATE, "inbox_now_delivery", None)
        if not callable(delivery):
            log.warning(
                "[inbox] now-recovery unavailable for item %s: delivery hook is not registered",
                item.get("id"),
            )
            return False
        return bool(await delivery(item))

    async def _restore(item_id: int, reason: str, claimed_at: str | None, *, refund_attempt: bool = False) -> None:
        """Best-effort: hand a claimed-but-unfired item back to pending with evidence.

        ``claimed_at`` scopes the restore to THIS recovery's claim. If a concurrent
        owner already delivered the page, the restore is a no-op: a late failure never
        un-delivers a delivered item. ``refund_attempt`` hands back the attempt the
        claim charged, for a skip where nothing was actually tried (the busy bail)."""
        try:
            await asyncio.to_thread(
                store.restore_recovery_failure,
                item_id,
                reason,
                claimed_at=claimed_at,
                refund_attempt=refund_attempt,
            )
        except Exception:  # noqa: BLE001 — restore is best-effort; never break the batch
            log.warning("[inbox] now-recovery could not restore item %s to pending (%s)", item_id, reason)

    async def _record_accepted_mark_failure(item_id: int, reason: str, claimed_at: str | None) -> None:
        """Best-effort: record accepted delivery whose delivered mark failed.

        This persists a durable ``recovery_accepted_at`` marker (see
        ``record_recovery_mark_delivered_failure``): the page stays undelivered but hidden
        from the pull fallback, and the next recovery pass COMPLETES it (marks delivered)
        without re-firing — so a restart can't turn this recorded mark-failure into a
        duplicate Activity turn. The recovery claim is left in place too, hiding the page
        within the current process before any restart.
        """
        try:
            await asyncio.to_thread(
                store.record_recovery_mark_delivered_failure,
                item_id,
                reason,
                claimed_at=claimed_at,
            )
        except Exception:  # noqa: BLE001 — evidence is best-effort; never break the batch
            log.warning(
                "[inbox] now-recovery could not record mark-delivered failure for item %s",
                item_id,
            )

    async def _restore_remaining(remaining: list[dict], reason: str, *, refund_attempt: bool = False) -> None:
        """Restore EVERY still-claimed item in ``remaining`` back to pending.

        ``claim_now_recovery_batch`` claimed the whole batch up front, so on
        cancellation the current item AND all later, not-yet-processed items still
        bear this recovery's claim. Restoring only the current one would leave the
        rest hidden from pull fallback until the recovery lease expires. Each restore
        is scoped to its own ``claimed_at``, so an item another owner has since
        delivered is left untouched. ``refund_attempt`` (the busy skip) hands each
        item's charged attempt back: nothing was actually tried."""
        for it in remaining:
            await _restore(int(it["id"]), reason, it.get("recovery_claimed_at"), refund_attempt=refund_attempt)

    def _record_exhausted(item: dict, reason: str) -> None:
        """The attempt budget is spent on genuine (non-busy) failures: leave durable,
        operator-VISIBLE evidence as a failed row on the item's Activity feed — with the
        reason — and stop there. Never a page: the item stays a queued inbox row that
        ``check_inbox`` / an explicit deliver can still pick up. Best-effort."""
        attempts = int(item.get("recovery_attempts") or 0)
        if attempts < max_attempts:
            return
        item_id = item.get("id")
        priority = str(item.get("priority") or "now")
        text = (
            f"Priority-{priority} inbox item {item_id} could not be delivered after "
            f"{attempts} attempt(s): {reason}. It stays queued in the inbox "
            "(check_inbox or an explicit deliver still picks it up)."
        )
        context_id = ""
        try:
            context_id = str(store.execution_identity(int(item_id))["context_id"])
        except Exception:  # noqa: BLE001 — the notice matters more than its deep link
            log.debug("[inbox] no execution identity for exhausted item %s", item_id, exc_info=True)
        feed = getattr(STATE, "activity_log", None)
        if feed is not None:
            try:
                feed.add(
                    context_id=context_id,
                    origin="inbox",
                    trigger=str(item.get("source") or ""),
                    priority=str(item.get("priority") or "now"),
                    state="failed",
                    text=text,
                    stimulus=str(item.get("text") or ""),
                )
            except Exception:  # noqa: BLE001 — evidence is best-effort; never break the batch
                log.exception("[inbox] could not record exhausted delivery for item %s", item_id)
        try:
            from server import _event_bus

            _event_bus.publish(
                "activity.message",
                {
                    "role": "assistant",
                    "text": text,
                    "context_id": context_id,
                    "origin": "inbox",
                    "trigger": str(item.get("source") or ""),
                    "priority": str(item.get("priority") or "now"),
                    "stimulus": str(item.get("text") or ""),
                    "state": "failed",
                    "task_id": "",
                    "error": reason,
                },
            )
        except Exception:  # noqa: BLE001
            log.debug("[inbox] exhausted-delivery publish failed", exc_info=True)
        log.warning("[inbox] %s", text)

    async def _complete(item_id: int, claimed_at: str | None) -> bool:
        """Mark one accepted item delivered, then settle any restore its turn already owed
        (#5106). A failed mark leaves the durable ``recovery_accepted_at`` completion
        marker instead. Returns whether the delivered mark landed."""
        try:
            await asyncio.to_thread(store.mark_delivered, [item_id])
        except Exception as exc:  # noqa: BLE001 — keep processing the rest of the bounded batch
            log.exception("[inbox] now-recovery accepted item %s but could not mark delivered", item_id)
            await _record_accepted_mark_failure(
                item_id,
                f"accepted delivery could not be marked delivered: {exc}",
                claimed_at,
            )
            return False
        # The fired turn may already have failed, before this mark landed (#5106): its
        # restore was owed to this write — settle it now, after it, so the failure wins.
        try:
            from server.a2a import settle_owed_inbox_restore

            await asyncio.to_thread(settle_owed_inbox_restore, item_id)
        except Exception:  # noqa: BLE001 — best-effort; never break the batch
            log.exception("[inbox] now-recovery could not settle item %s's failed turn", item_id)
        return True

    # Batched turns (ADR 0129 amendment, #5519): when the delivery hook advertises batch
    # support, the claimed items are partitioned into work units in first-member claim
    # order — members of an already-bound batch reconcile against that frozen batch,
    # unbound items group by exact source/priority/origin, and everything else (an
    # existing singleton binding, an accepted-but-unmarked completion, a group of one)
    # stays a single unit delivered exactly as before.
    hook = getattr(STATE, "inbox_now_delivery", None)
    batch_fire = getattr(hook, "deliver_batch", None)
    units = await _plan_inbox_units(store, items, batch_capable=callable(batch_fire))

    async def _deliver_batch(members: list[dict], binding: dict | None) -> bool:
        import time

        guard = getattr(STATE, "storm_guard", None)
        if guard is not None and not guard.allow(time.monotonic()):
            # One batched fire counts as ONE fire; a denial restores every member.
            log.warning(
                "[inbox] storm guard suppressed now-recovery for batch %s",
                sorted(int(m["id"]) for m in members),
            )
            return False
        return bool(await batch_fire(members, binding))

    def _unit_items(us: list[dict]) -> list[dict]:
        return [it for u in us for it in (u.get("members") or [u["item"]])]

    # Every item in ``items`` was claimed by the atomic claim above, so no concurrent
    # consumer can double-deliver it while we await its fire. Mark accepted delivery
    # explicitly; restore the claim to pending (with evidence) otherwise.
    for idx, unit in enumerate(units):
        if unit.get("members"):
            members = unit["members"]
            binding = unit.get("binding")
            # Completion-only: the frozen batch is already accepted, or every claimed
            # member carries a durable accepted marker — mark
            # them delivered without a fire, even while busy, and consume no storm budget.
            completion_only = bool(binding and binding.get("task_id")) or all(
                m.get("recovery_accepted_at") for m in members
            )
            if not completion_only and binding and binding.get("delivered_ids"):
                # A pull consumer can deliver one member without accepting the batch.
                # Keep the frozen identity and defer with evidence, without replaying
                # delivered payload or silently completing the remaining members.
                reason = "batch acceptance is unknown after a member was delivered; awaiting reconciliation"
                for m in members:
                    failed += 1
                    await _restore(int(m["id"]), reason, m.get("recovery_claimed_at"), refund_attempt=True)
                continue
            if not completion_only and is_busy is not None and is_busy():
                await _restore_remaining(
                    _unit_items(units[idx:]), "the agent is busy — retrying when it is free", refund_attempt=True
                )
                break
            if not completion_only:
                try:
                    delivered = await _deliver_batch(members, binding)
                except asyncio.CancelledError:
                    await _restore_remaining(_unit_items(units[idx:]), "delivery was cancelled")
                    raise
                except Exception as exc:  # noqa: BLE001 — keep processing the rest of the bounded batch
                    log.exception("[inbox] now-recovery batch delivery raised for items %s", [m["id"] for m in members])
                    for m in members:
                        failed += 1
                        await _restore(int(m["id"]), f"delivery raised: {exc}", m.get("recovery_claimed_at"))
                        _record_exhausted(m, f"delivery raised: {exc}")
                    continue
                if not delivered:
                    log.warning(
                        "[inbox] now-recovery batch not accepted for items %s; restoring pending fallback",
                        [m["id"] for m in members],
                    )
                    for m in members:
                        failed += 1
                        await _restore(int(m["id"]), "delivery was not accepted", m.get("recovery_claimed_at"))
                        _record_exhausted(m, "delivery was not accepted")
                    continue
            # Accepted (or completion-only): the whole message carried every member, so
            # mark every claimed member delivered under its own claim...
            for m in members:
                if await _complete(int(m["id"]), m.get("recovery_claimed_at")):
                    accepted += 1
                else:
                    failed += 1
            # ...and finish any frozen member this pass did not claim (it rode the same
            # accepted turn). Best-effort: a later pass completes it from the batch record.
            if binding is None:
                try:
                    bound = await asyncio.to_thread(store.batch_bindings, [int(members[0]["id"])])
                    binding = bound.get(int(members[0]["id"]))
                except Exception:  # noqa: BLE001 — the claimed members are already settled
                    binding = None
            claimed_ids = {int(m["id"]) for m in members}
            for other in (binding or {}).get("member_ids") or []:
                if int(other) not in claimed_ids:
                    await _complete(int(other), None)
            continue

        item = unit["item"]
        item_id = int(item["id"])
        claimed_at = item.get("recovery_claimed_at")
        # A page carrying a durable recovery_accepted_at was already accepted-delivered on a
        # prior pass whose mark_delivered write failed (#3351 review). Re-firing it would
        # double-deliver, so COMPLETE it — mark delivered only, never fire again — then fall
        # through to the shared mark path below.
        already_accepted = bool(item.get("recovery_accepted_at"))
        if not already_accepted and is_busy is not None and is_busy():
            # A turn took the agent between the idle gate and this fire. Hand the whole
            # remaining batch back untouched (attempts refunded — nothing was tried); the
            # next settle kick or sweep retries it. Completions above are exempt: they
            # fire nothing, so they can always proceed.
            await _restore_remaining(
                _unit_items(units[idx:]), "the agent is busy — retrying when it is free", refund_attempt=True
            )
            break
        try:
            delivered = True if already_accepted else await _deliver(item)
        except asyncio.CancelledError:
            # Restore the current item and every later item the batch already claimed,
            # otherwise the un-processed tail stays reserved until the recovery lease expires.
            await _restore_remaining(_unit_items(units[idx:]), "delivery was cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 — keep processing the rest of the bounded batch
            failed += 1
            log.exception("[inbox] now-recovery delivery raised for item %s", item_id)
            await _restore(item_id, f"delivery raised: {exc}", claimed_at)
            _record_exhausted(item, f"delivery raised: {exc}")
            continue

        if delivered:
            if await _complete(item_id, claimed_at):
                accepted += 1
            else:
                failed += 1
            continue

        failed += 1
        log.warning("[inbox] now-recovery not accepted for item %s; restoring pending fallback", item_id)
        await _restore(item_id, "delivery was not accepted", claimed_at)
        _record_exhausted(item, "delivery was not accepted")

    log.info(
        "[inbox] now-recovery claimed=%d accepted=%d failed=%d",
        len(items),
        accepted,
        failed,
    )
    return {"claimed": len(items), "accepted": accepted, "failed": failed}


def _start_inbox_now_recovery_once() -> None:
    """Start the boot recovery worker from the FastAPI startup lifecycle, plus the
    retry-when-free sweep loop (the boot pass drains the pre-existing backlog once;
    the sweep — with the turn-settle kick in ``turn_control._turn_ended`` — keeps a
    page whose live delivery failed from waiting for the next restart).

    The accepted delivery path is self-A2A through the mounted FastAPI app, so this
    must run after startup has established the app, graph, surfaces, and delivery
    hook.
    """
    global _INBOX_NOW_RECOVERY_STARTED
    if _INBOX_NOW_RECOVERY_STARTED:
        return
    if STATE.inbox_store is None:
        return
    if not callable(getattr(STATE, "inbox_now_delivery", None)):
        log.warning("[inbox] now-recovery skipped: delivery hook is not registered")
        return

    async def _run() -> None:
        try:
            await recover_pending_now_inbox_items()
        except Exception:  # noqa: BLE001 — boot worker must never crash the process
            log.exception("[inbox] now-recovery worker failed")

    loop = getattr(STATE, "main_loop", None)
    if loop is not None and loop.is_running():
        _INBOX_NOW_RECOVERY_STARTED = True
        loop.create_task(_run())
        _start_inbox_now_retry_loop(loop)
        return

    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        log.warning("[inbox] now-recovery skipped: no running startup event loop")
        return
    _INBOX_NOW_RECOVERY_STARTED = True
    running_loop.create_task(_run())
    _start_inbox_now_retry_loop(running_loop)


def _agent_is_busy() -> bool:
    """Whether a turn holds the delivery target right now. Every now page fires a turn
    on this process, so the target is the agent itself: the process-wide turn bracket
    (``turn_control._ACTIVE_TURNS``, fed by every driver — A2A/console stream, /api/chat,
    /v1). Unreadable ⇒ not busy: the retry is bounded and claim-safe either way."""
    try:
        from server import turn_control

        return turn_control.active_turns() > 0
    except Exception:  # noqa: BLE001 — never let the gate itself strand a page
        return False


async def retry_pending_now_inbox_items_when_free(
    *,
    limit: int = _INBOX_NOW_RETRY_SWEEP_LIMIT,
    max_attempts: int = _INBOX_NOW_RECOVERY_MAX_ATTEMPTS,
) -> dict[str, int]:
    """One bounded retry pass for pending priority-``now`` AND priority-``next`` items,
    only when the agent is free — the body of both the turn-settle kick and the periodic
    sweep. Items are delivered in priority-then-age order (now before next, oldest first).

    A busy agent makes this a no-op that spends nothing (no claim, no attempt): the item
    stays a queued inbox row — never an operator alert — until a pass finds the agent
    free and ``recover_pending_now_inbox_items`` delivers it under the existing
    claim/accept safety (no double delivery; retries join the item's accepted turn via
    its durable execution identity). A next item therefore runs AFTER the current work,
    never interrupting it."""
    global _INBOX_NOW_RETRY_ACTIVE
    none = {"claimed": 0, "accepted": 0, "failed": 0}
    store = STATE.inbox_store
    if store is None or not callable(getattr(STATE, "inbox_now_delivery", None)):
        return none
    if _INBOX_NOW_RETRY_ACTIVE or _agent_is_busy():
        return none
    # Claim the single-flight latch BEFORE the first await: the check above and this set
    # are only atomic while no await separates them (one event-loop thread). Setting it
    # after the pending lookup let a settle kick and a sweep tick both pass the check
    # during that await and run two passes at once.
    _INBOX_NOW_RETRY_ACTIVE = True
    try:
        try:
            # Cheap in-memory hint first (the common sweep tick costs nothing); the table
            # check both confirms it and clears a stale hint.
            if not store.maybe_pending_fireable() or not await asyncio.to_thread(store.has_pending_fireable):
                return none
        except Exception:  # noqa: BLE001 — a hint failure must not kill the sweep
            log.exception("[inbox] pending-fireable check failed")
            return none
        # reconcile=False: the boot-only lease releases would undo a claim a concurrent
        # in-process owner (the boot pass, a live POST's fire) still legitimately holds.
        return await recover_pending_now_inbox_items(
            limit=limit,
            max_attempts=max_attempts,
            priorities=("now", "next"),
            is_busy=_agent_is_busy,
            reconcile=False,
        )
    finally:
        _INBOX_NOW_RETRY_ACTIVE = False


def kick_inbox_now_retry() -> None:
    """Schedule one retry-when-free pass, now. Called by ``turn_control._turn_ended``
    when the last in-flight turn settles — the moment a queued now page OR next item can
    run — so an undelivered page no longer waits for a restart (or even the next sweep
    tick), and a next item queued during the turn runs right after it ends.
    Cheap no-op unless a pending now/next item may exist; never raises."""
    store = STATE.inbox_store
    if store is None or not callable(getattr(STATE, "inbox_now_delivery", None)):
        return
    if _INBOX_NOW_RETRY_ACTIVE or _agent_is_busy():
        return
    try:
        if not store.maybe_pending_fireable():
            return
    except Exception:  # noqa: BLE001
        return

    async def _run() -> None:
        try:
            await retry_pending_now_inbox_items_when_free()
        except Exception:  # noqa: BLE001 — the kick is best-effort; the sweep still runs
            log.exception("[inbox] now-retry after turn settle failed")

    def _track(task) -> None:
        _INBOX_NOW_RETRY_TASKS.add(task)
        task.add_done_callback(_INBOX_NOW_RETRY_TASKS.discard)

    try:
        _track(asyncio.get_running_loop().create_task(_run()))
        return
    except RuntimeError:
        pass
    loop = getattr(STATE, "main_loop", None)
    if loop is not None and loop.is_running():
        loop.call_soon_threadsafe(lambda: _track(loop.create_task(_run())))


async def _inbox_now_retry_loop() -> None:
    """The bounded periodic sweep: every ``_INBOX_NOW_RETRY_INTERVAL_S``, retry pending
    now items when the agent is free. The backstop for a settle kick that was lost (a
    crash mid-pass, a delivery hook that failed transiently) — without it, a page whose
    live delivery failed while the agent was busy waited for the next restart."""
    while True:
        await asyncio.sleep(_INBOX_NOW_RETRY_INTERVAL_S)
        try:
            await retry_pending_now_inbox_items_when_free()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — the sweep must outlive any single failure
            log.exception("[inbox] periodic now-retry sweep failed")


def _start_inbox_now_retry_loop(loop) -> None:
    """Start the periodic sweep once per process, on the startup loop (same seam as the
    boot recovery pass: the delivery hook and self-A2A route exist by then)."""
    global _INBOX_NOW_RETRY_LOOP_STARTED, _INBOX_NOW_RETRY_LOOP_TASK
    if _INBOX_NOW_RETRY_LOOP_STARTED:
        return
    _INBOX_NOW_RETRY_LOOP_STARTED = True
    _INBOX_NOW_RETRY_LOOP_TASK = loop.create_task(_inbox_now_retry_loop())


def _on_work_terminal(job) -> None:
    """Deliver a deterministic ``spawn_work`` job's completion (``knowledge_ingest``,
    ``delegate_to``) the SAME way the A2A terminal hook delivers a subagent-turn job
    (``server.a2a._handle_background_terminal``, ADR 0050 Phase 2 / ADR 0070 D1):
    push-resume the job's ORIGIN session when the D1 guards allow it (not disabled,
    not canceled, has a real chat origin, not incognito), so the origin agent runs a
    turn there and briefs the operator; fall back to the Activity-thread idle-wake
    otherwise. Module-level (not a nested closure) so it's independently testable.

    Before this, a ``spawn_work`` job only ever fired the Activity-thread wake — never
    a turn in the chat session that actually requested it — so a promise like
    ``knowledge_ingest``'s "I'll report back when it's ready" never fired (#1840).
    Lazy import keeps the manager off ``server`` and avoids a server.a2a ↔ agent_init
    import cycle. Best-effort — never raises into the manager's terminal callback."""
    try:
        from server.a2a import (
            _background_wake_enabled,
            _should_auto_resume,
            _spawn_background_resume,
            _spawn_background_wake,
        )

        mgr = getattr(STATE, "background_mgr", None)
        if mgr is not None and _should_auto_resume(job):
            _spawn_background_resume(mgr, job)
        elif _background_wake_enabled():
            _spawn_background_wake(job)
    except Exception:  # noqa: BLE001 — the wake/resume is best-effort
        log.exception("[background] work-job terminal hook failed for %s", getattr(job, "id", "?"))


async def redeliver_undelivered_background() -> int:
    """Push background outcomes that settled but never reached their origin session
    (#5053), once per process: ONE push-resume turn per session, whose drain hands every
    pending outcome of that session over. Returns the number of sessions pushed.

    A restart used to strand them: a job interrupted by the restart is reconciled to
    ``failed`` at boot, and one that settled just before it lost its in-memory push-resume
    with the process — either way the outcome waited, possibly forever, for someone to
    type into that session, and an autonomous sender read the silence as a lost message.

    Only outcomes a push-resume can actually DRAIN are pushed (``_should_auto_resume``: a
    real chat origin, not incognito, not ``background:``, auto-resume on). The rest — no
    origin session, or auto-resume off — got their Activity wake when they settled, and a
    wake never flips ``notified``, so replaying it here would brief the same outcome again
    on every restart. For the same reason there is no wake fallback when the push fails:
    the outcomes stay pending and drain on the session's next turn, and a later boot tries
    again. Exactly-once holds because the drain is the only hand-over, and a drained job
    is no longer ``undelivered``."""
    global _BACKGROUND_REDELIVERY_DONE
    if _BACKGROUND_REDELIVERY_DONE:
        return 0
    _BACKGROUND_REDELIVERY_DONE = True
    mgr = getattr(STATE, "background_mgr", None)
    if mgr is None:
        return 0
    from datetime import UTC, datetime, timedelta

    from server.a2a import _should_auto_resume

    since = datetime.now(UTC) - timedelta(hours=_BACKGROUND_REDELIVERY_WINDOW_H)
    try:
        jobs = mgr.store.undelivered_terminal(since=since)
    except Exception:  # noqa: BLE001 — boot work must never break the process
        log.exception("[background] undelivered-outcome scan failed")
        return 0
    by_session: dict[str, list] = {}
    for job in jobs:
        if _should_auto_resume(job):
            by_session.setdefault(job.origin_session, []).append(job)
    if not by_session:
        return 0
    results = await asyncio.gather(
        *(mgr.resume_origin_session(session, group) for session, group in by_session.items()),
        return_exceptions=True,
    )
    log.info(
        "[background] re-pushed %d undelivered outcome(s) into %d session(s) after restart (%d accepted)",
        sum(len(g) for g in by_session.values()),
        len(by_session),
        sum(1 for r in results if r is True),
    )
    return len(by_session)


def _start_background_redelivery_once() -> None:
    """Schedule ``redeliver_undelivered_background`` on the startup loop. Called from the
    FastAPI startup lifecycle after the self-A2A route is mounted, like the inbox recovery."""
    if _BACKGROUND_REDELIVERY_DONE:
        return

    async def _run() -> None:
        try:
            await redeliver_undelivered_background()
        except Exception:  # noqa: BLE001
            log.exception("[background] undelivered-outcome redelivery failed")

    try:
        asyncio.get_running_loop().create_task(_run())
    except RuntimeError:
        log.warning("[background] redelivery skipped: no running startup event loop")


def _build_background_manager(config):
    """Background subagent manager (ADR 0050). Fires detached jobs as self-POSTed A2A
    turns, so it derives the invoke URL + auth exactly like ``_build_scheduler`` (so a
    wizard rename can't break self-invocation). The store is the per-instance
    ``instance_root/background`` store (see ``_agent_store_db``). Reconciles any
    job left ``running`` by a prior crash on startup. Returns ``None`` when disabled or
    the store can't be built (the ``task`` tool then falls back to synchronous execution)."""
    if os.environ.get("BACKGROUND_DISABLED", "").lower() in ("1", "true", "yes"):
        log.info("[background] disabled via BACKGROUND_DISABLED env")
        return None
    from background import BackgroundManager, BackgroundStore

    path = str(_agent_store_db("background"))
    try:
        store = BackgroundStore(path)
    except Exception:
        log.exception("[background] failed to build store at %s; background disabled", path)
        return None
    try:
        reconciled = store.reconcile_interrupted(defer_recovery=True)
        if reconciled:
            log.info("[background] reconciled %d interrupted job(s) on startup", reconciled)
    except Exception:
        log.exception("[background] startup reconcile failed")

    invoke_url = os.environ.get(
        "SCHEDULER_INVOKE_URL",
        f"http://127.0.0.1:{STATE.active_port}",
    )
    # One source for "what does this agent require inbound" — the guard that enforces it.
    # Re-deriving it per call site (this was config-or-env; the console used env-or-config)
    # is what let the card drift from enforcement (#2620).
    from a2a_impl.auth import inbound_credentials

    bearer, api_key = inbound_credentials()
    # The event bus → a still-open spawning chat gets a live ``background.started``
    # push (completion is published by the terminal hook). Imported lazily to keep
    # this builder import-cheap; tolerate its absence.
    try:
        from server import _event_bus

        publish = _event_bus.publish
    except Exception:  # noqa: BLE001
        publish = None

    try:
        return BackgroundManager(
            # Recorded on each job row as descriptive metadata — never used to scope a query
            # (unlike the scheduler's), so the live display name is the right value here.
            agent_name=agent_name(),
            invoke_url=invoke_url,
            store=store,
            api_key=api_key,
            bearer_token=bearer,
            event_publish=publish,
            on_terminal=_on_work_terminal,
        )
    except Exception:
        log.exception("[background] manager init failed; background disabled")
        return None


def _build_activity_log(config):
    """Provenance feed store (ADR 0022) — the per-instance ``instance_root/activity``
    store (see ``_agent_store_db``)."""
    from activity import ActivityLog

    path = str(_agent_store_db("activity"))
    try:
        return ActivityLog(path)
    except Exception:
        log.exception("[activity] failed to build log at %s; feed disabled", path)
        return None


def _build_telemetry_store(config):
    """Local per-turn telemetry store (ADR 0006 Slice 2). ``telemetry.db_path`` config
    is used verbatim when an operator overrides it; the legacy ``/sandbox`` default maps
    to the per-instance ``instance_root/telemetry.db`` store. Off when ``telemetry.enabled``
    is false; best-effort otherwise."""
    if not getattr(config, "telemetry_enabled", True):
        return None
    from observability.telemetry_store import TelemetryStore

    configured = getattr(config, "telemetry_db_path", "") or ""
    if configured and not str(configured).startswith("/sandbox"):
        db = Path(configured).expanduser()
    else:
        db = instance_paths().store("telemetry.db")
    db.parent.mkdir(parents=True, exist_ok=True)
    path = str(db)
    try:
        store = TelemetryStore(path)
        log.info("[telemetry] store ready at %s", path)
        return store
    except Exception:
        log.exception("[telemetry] failed to build store at %s; telemetry disabled", path)
        return None


def _build_metrics_store():
    """Plugin metric timeseries store (#1632) — behind ``sdk.record_metric`` /
    ``metric_history`` / ``metric_last``. Always on, no config gate: unlike the turn
    telemetry store (an observability preference), metric series are *functional*
    plugin state — history-dependent watch verifiers go blind without them — so they
    get their own per-instance ``metrics.db`` (retention is capped per series inside
    the store). Best-effort: a build failure degrades the SDK calls to no-ops."""
    from observability.metrics_store import MetricsStore

    db = instance_paths().store("metrics.db")
    try:
        store = MetricsStore(str(db))
        log.info("[metrics] plugin metric store ready at %s", db)
        return store
    except Exception:
        log.exception("[metrics] failed to build plugin metric store at %s; sdk metrics disabled", db)
        return None


def _build_ledger_store():
    """Per-instance delegation ledger (``ledger.db``).

    Always on, no config gate. It records the EDGE — which agent handed work to which
    delegate, and how that turned out — which nothing else stores: turn telemetry has no
    actor column, the in-flight delegation registry is an in-memory dict, and orgChart's
    topology is a live crawl that persists nothing. Without it "what did this fleet
    actually do" has no answer at all, so it is not something to make optional.
    """
    from observability.ledger_store import LedgerStore

    db = instance_paths().store("ledger.db")
    try:
        db.parent.mkdir(parents=True, exist_ok=True)
        store = LedgerStore(str(db))
        log.info("[ledger] store ready at %s", db)
        return store
    except Exception:
        # Best-effort, exactly like the writer: a fleet that cannot record its delegations
        # must still be able to make them.
        log.exception("[ledger] failed to build store at %s; delegation ledger disabled", db)
        return None
