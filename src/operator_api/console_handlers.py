"""Operator-console request handlers (the bodies behind `register_operator_routes`).

ADR 0023 phase 3 finishes the half-done `operator_api/` extraction: the React
console's runtime-status / subagent / scheduler / goal / workflow / activity /
inbox / chat-command handlers used to be inline closures in ``server._main`` that
closed over the (then-ambient) globals. Now that runtime state lives in
``runtime.state.STATE``, they're plain module-level functions here; ``_main``
imports this module and passes the functions to ``register_operator_routes``
instead of defining 21 closures.

Bodies are unchanged from their former in-``_main`` form — dependencies are
imported under the same alias names the bodies use, and the one captured local
(the operator project root) is resolved live via
``server._resolve_operator_project_root()``.
"""

from __future__ import annotations

import hmac
import logging
import os

from events import ACTIVITY_CONTEXT
from graph.config import model_is_configured as _operator_model_is_configured
from graph.config_io import is_setup_complete as _operator_setup_complete
from graph.goals.types import GoalState
from graph.output_format import extract_output
from graph.watches.types import Watch
from inbox.store import RECOVERY_MAX_ATTEMPTS, needs_operator_attention, origin_meta_fields
from operator_api.runtime import build_runtime_status as _build_operator_status
from operator_api.subagents import (
    list_subagents as _operator_list_subagents,
    run_manual_subagent as _operator_run_manual_subagent,
    run_manual_subagent_batch as _operator_run_manual_subagent_batch,
)
from runtime.state import STATE
from server import _event_bus, _resolve_operator_project_root

log = logging.getLogger("protoagent.server")


def _operator_allowed_dirs() -> list[str]:
    # The repo root is always operable (it's the default project);
    # config adds any extra project roots. Read live so a settings
    # reload takes effect without restarting the server.
    roots = [_resolve_operator_project_root()]
    if STATE.graph_config is not None:
        roots.extend(getattr(STATE.graph_config, "operator_allowed_dirs", []) or [])
    # Dedup (first-seen wins) — the project root is now commonly folded
    # into operator_allowed_dirs by the setup wizard, so duplicates are
    # frequent (bd-a7f).
    return list(dict.fromkeys(roots))


async def _operator_runtime_status():
    import asyncio

    # Live co-location check (#706) — re-evaluated per poll so the shell banner
    # appears/clears as siblings come and go. Quiet (empty `.instances/`) costs one
    # is_dir(); the `ps` guard only runs when sibling heartbeats actually exist.
    # The probe shells out to `ps` per sibling, so it's offloaded off the event
    # loop (#875) — matching the startup-path co-location check in server._main.
    from infra.paths import colocation_warning, instance_uid, package_version

    try:
        warn = await asyncio.to_thread(colocation_warning)
        warnings = [warn] if warn else []
    except Exception:  # noqa: BLE001 — status must never raise
        warnings = []
    config = STATE.graph_config
    if config is not None and bool(getattr(config, "self_improvement_enabled", False)) and STATE.scheduler is None:
        warnings.append(
            "Self-improvement reviews are enabled but the scheduler is unavailable; "
            "post-goal and post-task reviews will not run until middleware.scheduler is enabled."
        )
    # Fleet version skew (version-coherence P2) — also live + self-clearing: a
    # member that survived an app update keeps running the OLD binary until
    # restarted; banner it the same way as a co-located sibling. Inside a member
    # the scoped fleet.json is empty, so this no-ops. It probes sibling liveness
    # (a `ps` shell-out under the hood), so it's offloaded off the loop too (#875).
    try:
        from graph.fleet import supervisor as _sup

        skew = await asyncio.to_thread(_sup.version_skew_warning)
        if skew:
            warnings.append(skew)
    except Exception:  # noqa: BLE001 — status must never raise
        pass
    # Bind posture (#2147) — a single-IP bind excluded loopback before #4336 S4; now the
    # server also listens on 127.0.0.1 beside a picked IP, so only warn when that extra
    # loopback listener didn't come up (mirrors the boot-time check). Pure state, no probe.
    try:
        from a2a_impl.auth import evaluate_bind_reachability
        from operator_api.pairing_routes import _loopback_served, bind_host

        posture = None if _loopback_served() else evaluate_bind_reachability(bind_host())
        if posture:
            warnings.append(posture)
    except Exception:  # noqa: BLE001 — status must never raise
        pass
    # Archetype capability contract (#2277) — does this agent's persona commit to actions
    # it has no tool for? Checked against `bound_tools` (what the model can really call),
    # not the manifest, because the gap is usually a config flag suppressing a
    # registration. No-op unless this instance is a workspace member with a contract.
    try:
        from graph.workspaces import manager as _ws

        # Subagent-only tools (ADR 0117) back an action too: the lead delegates it.
        bound = [
            getattr(t, "name", "")
            for t in [
                *(getattr(STATE.graph, "bound_tools", None) or []),
                *(getattr(STATE.graph, "subagent_only_tools", None) or []),
            ]
        ]
        contract = await asyncio.to_thread(_ws.capability_contract_warning, bound)
        if contract:
            warnings.append(contract)
    except Exception:  # noqa: BLE001 — status must never raise
        pass
    # Live-checkout plugin drift (#2298) — a plugin symlinked to a working checkout
    # serves a MIX of two versions after a branch switch, and nothing else notices.
    # Same live/self-clearing shape; stats only symlinked plugins, so the usual
    # (copied-install) case costs nothing. Off the loop — it stats files.
    try:
        from graph.plugins.loader import code_drift_warning

        drift = await asyncio.to_thread(code_drift_warning)
        if drift:
            warnings.append(drift)
    except Exception:  # noqa: BLE001 — status must never raise
        pass
    # A registered work folder that's gone (#3643) — its fs tools answer "folder is
    # missing" and the other projects keep working, but the operator should see it
    # without asking the agent. Live + self-clearing: stats each configured root per
    # poll, so it's off the loop, and it clears once the folder is back.
    missing_folder_entries: list[dict] = []
    missing_folders = None
    try:
        from tools.fs_tools import missing_projects, missing_projects_warning

        missing_folder_entries = await asyncio.to_thread(missing_projects, config)
        missing_folders = await asyncio.to_thread(missing_projects_warning, config)
        if missing_folders:
            warnings.append(missing_folders)
    except Exception:  # noqa: BLE001 — status must never raise
        pass
    # Checkpoint DB growth (ADR 0120) — this instance's history DB (file, or one thread)
    # over the History alert thresholds, and, on a hub, local fleet members' DB files.
    # Live + self-clearing: it clears once a prune/compact brings the size back under.
    # Off the loop: a length() aggregate (cached a minute) plus a stat per member.
    try:
        from graph.checkpoint_health import db_size_warning, fleet_size_warning

        for ck_warn in (
            await asyncio.to_thread(db_size_warning, STATE.checkpoint_path, config),
            await asyncio.to_thread(fleet_size_warning, config),
        ):
            if ck_warn:
                warnings.append(ck_warn)
    except Exception:  # noqa: BLE001 — status must never raise
        pass
    # Plugin-reported setup gaps (setup_gaps seam): a plugin that is installed and
    # enabled but can't do its job — no `br` binary, no coder delegate, gh not
    # authenticated — says so HERE, where the operator looks, instead of only in
    # agent.log. Live + self-clearing: the plugin clears its gap when it recovers.
    structured_gaps: list[dict] = []
    try:
        from graph.plugins import setup_gaps as _setup_gaps

        # bd-ai7x: publish the active gaps as a typed list BESIDE the legacy string
        # `warnings[]` — each record carries the plugin id, gap key, display label,
        # operator-facing message, and the already-validated declarative actions, in the
        # store's stable (plugin, key) order. `warnings[]` stays the legacy projection
        # indefinitely; this field is purely additive. `active()` already returns a
        # defensive copy, so it's safe to embed as-is, and it's `[]` (never absent) when
        # there are no gaps or the seam is missing.
        #
        # ONE read feeds both lists. The console drops a gap's `warnings[]` line only when
        # its record is in the same payload; two separately locked reads could straddle a
        # plugin re-reporting/clearing on another thread and publish a line with no record —
        # a plain alert the operator can neither act on nor dismiss.
        structured_gaps = _setup_gaps.active()
        warnings.extend(_setup_gaps.warnings(structured_gaps))
    except Exception:  # noqa: BLE001 — status must never raise
        pass
    status = _build_operator_status(
        config=STATE.graph_config,
        setup_complete=_operator_setup_complete(),
        # Explore mode (#4566): read live from the loaded config each poll, so saving a
        # model in Settings flips this to true on the next poll without a restart.
        model_configured=_operator_model_is_configured(STATE.graph_config),
        graph_loaded=STATE.graph is not None,
        project_path=_resolve_operator_project_root(),
        allowed_dirs=_operator_allowed_dirs(),
        knowledge_store=STATE.knowledge_store,
        scheduler=STATE.scheduler,
        cache_warmer=STATE.cache_warmer,
        skills_index=STATE.skills_index,
        mcp={
            "enabled": bool(getattr(STATE.graph_config, "mcp_enabled", False)) if STATE.graph_config else False,
            "servers": STATE.mcp_meta,
            "tool_count": len(STATE.mcp_tools),
        },
        plugins=STATE.plugin_meta,
        telemetry_store=STATE.telemetry_store,
        checkpoint_path=STATE.checkpoint_path,
        warnings=warnings,
        instance_uid=instance_uid(),
        # App version (pyproject [project].version) — the hub↔remote version
        # handshake (ADR 0042 §I) needs skew between consoles + agents visible.
        version=package_version(),
        # Signed-out native OAuth provider (#2458): why graph_loaded can be false
        # with setup complete — the console offers reconnect instead of an error.
        graph_auth_error=getattr(STATE, "graph_auth_error", None),
    )
    # Structured setup-gap projection (bd-ai7x) — additive; `warnings[]` above is
    # untouched. Present in both the pre-setup (config is None) and full status shapes.
    status["missing_folders"] = missing_folder_entries
    status["missing_folders_warning"] = missing_folders
    status["setup_gaps"] = structured_gaps
    return status


def _operator_subagent_list():
    return _operator_list_subagents(STATE.graph_config)


# Group the CORE tool inventory by subsystem so the console sections the list instead
# of a wall of 30 (the old single "General" bucket held filesystem + skills + the long
# tail). Name → subsystem. Plugin tools group by their OWNING PLUGIN (not a flat
# "Plugin"); MCP tools by "MCP". Unmapped core names fall back to "General".
_TOOL_CATEGORY = {
    # Filesystem / operator workspace
    "list_dir": "Filesystem",
    "read_file": "Filesystem",
    "view_image": "Filesystem",
    "find_files": "Filesystem",
    "search_files": "Filesystem",
    "write_file": "Filesystem",
    "edit_file": "Filesystem",
    "delete_file": "Filesystem",
    "run_command": "Filesystem",
    "open_in_editor": "Filesystem",
    "show_code": "Filesystem",
    "list_projects": "Filesystem",
    # Skills
    "load_skill": "Skills",
    "list_skills": "Skills",
    "save_skill": "Skills",
    # Web & research
    "web_search": "Web & research",
    "fetch_url": "Web & research",
    # Memory
    "memory_save": "Memory",
    "memory_search": "Memory",
    "memory_list": "Memory",
    "memory_forget": "Memory",
    "knowledge_ingest": "Memory",
    "knowledge_search": "Memory",
    "recall_session": "Memory",
    # Scheduler
    "schedule_task": "Scheduler",
    "list_schedules": "Scheduler",
    "cancel_schedule": "Scheduler",
    # Inbox
    "check_inbox": "Inbox",
    # Tasks
    "task_create": "Tasks",
    "task_list": "Tasks",
    "task_update": "Tasks",
    "task_close": "Tasks",
    # Directives (ADR 0127 D6)
    "record_directive": "Directives",
    "list_directives": "Directives",
    "fulfil_directive": "Directives",
    "revoke_directive": "Directives",
    # Goals
    "set_goal": "Goals",
    # Delegation (subagents)
    "task": "Delegation",
    "task_batch": "Delegation",
    "stop_task": "Delegation",
    # Workflows
    "run_workflow": "Workflows",
    "save_workflow": "Workflows",
    # Discovery
    "search_tools": "Discovery",
}


def _tool_category(
    name: str, source: str, plugin_owner: str | None = None, mcp_servers: list[str] | None = None
) -> str:
    # Plugin tools group by the plugin that contributed them (its display name), so the
    # console organizes by plugin instead of one flat "Plugin" dump.
    if source == "plugin":
        return plugin_owner or "Plugin"
    if source == "mcp":
        # MCP tools are namespaced "<server>__<tool>" (tool_name_prefix=True), so group by
        # the originating server — match the known server names first (handles a name that
        # itself contains "__"), else fall back to the prefix before the first "__".
        for s in mcp_servers or []:
            if name.startswith(f"{s}__"):
                return s
        return name.split("__", 1)[0] if "__" in name else "MCP"
    # Core tools group by subsystem; the long tail falls back to "General".
    return _TOOL_CATEGORY.get(name, "General")


def _operator_tools_list():
    """Live tool inventory for the Tools tab — name, one-line description, source
    (core/plugin/mcp), a subsystem category for grouping, and ``enabled`` (whether
    the tool is bound vs dropped by the ``tools.disabled`` denylist).

    Reads the tools ACTUALLY BOUND to the compiled graph (``graph.bound_tools``,
    stamped by ``create_agent_graph``) so the Tools tab can't drift from what the
    model can really call — it covers task/task_batch, filesystem, execute_code,
    and the deferred search tool, not just the shared ``get_all_tools`` base
    (bd-2aa / bd-67j). Denylisted tools (``graph.disabled_tools``) are listed too,
    ``enabled: false`` — a toggled-off tool must stay visible or the console could
    never toggle it back on. ``disabled`` echoes the RAW config denylist (it may
    hold names with no live tool, e.g. from an uninstalled plugin) so the console
    can add/remove one name without clobbering the rest. Falls back to re-deriving
    the base pre-setup, before the graph exists."""
    out: list[dict] = []
    seen: set[str] = set()
    # The raw denylist, verbatim from config — NOT recomputed from the catalog.
    cfg = STATE.graph_config
    # Hidden tools (#2172): dropped from the inventory ENTIRELY — not a disabled row, not
    # in the denylist echo. They're denied at the graph too (agent_init), so this is only
    # the presentation half: the console never shows a hidden tool, so it can't be toggled
    # back on. `disabled` stays "off but visible"; `hidden` stays "gone".
    hidden = {str(n) for n in (getattr(cfg, "tools_hidden", None) or [])}
    denylist = [str(n) for n in (getattr(cfg, "tools_disabled", None) or []) if n not in hidden]
    # Source is derived by cross-referencing the plugin/mcp tool name sets;
    # everything else bound to the graph is core.
    plugin_names = {getattr(t, "name", None) for t in (getattr(STATE, "plugin_tools", None) or [])}
    mcp_names = {getattr(t, "name", None) for t in (getattr(STATE, "mcp_tools", None) or [])}
    # tool name -> owning plugin display name (Tools tab grouping), stamped by the loader.
    plugin_owner = getattr(STATE, "plugin_tool_owner", None) or {}
    # Configured MCP server names (mcp_meta = [{name, transport, tool_count}]) → group MCP
    # tools by the server that serves them, mirroring the plugin grouping.
    mcp_servers = [m.get("name") for m in (getattr(STATE, "mcp_meta", None) or []) if m.get("name")]

    def add(tool, source=None, enabled=True, subagent_only=False):
        name = getattr(tool, "name", None)
        if not name or name in seen or name in hidden:  # hidden → never surfaced (#2172)
            return
        seen.add(name)
        src = source or ("plugin" if name in plugin_names else "mcp" if name in mcp_names else "core")
        desc = (getattr(tool, "description", "") or "").strip().split("\n")[0]
        out.append(
            {
                "name": name,
                "description": desc,
                "source": src,
                "category": _tool_category(name, src, plugin_owner.get(name), mcp_servers),
                "enabled": enabled,
                **({"subagent_only": True} if subagent_only else {}),
            }
        )

    def result():
        # ``count`` stays the WIRED count (what the model can call) — the kicker's
        # "N wired tools" contract predates the disabled rows.
        return {
            "tools": out,
            "count": sum(1 for t in out if t["enabled"] and not t.get("subagent_only")),
            "disabled": denylist,
        }

    bound = getattr(STATE.graph, "bound_tools", None)
    if bound is not None:
        for t in bound:
            add(t)
        for t in getattr(STATE.graph, "disabled_tools", None) or []:
            add(t, enabled=False)
        # Held for subagents (ADR 0117): live, but not the lead's — flagged, and outside
        # `count`, which stays what the lead model can call.
        for t in getattr(STATE.graph, "subagent_only_tools", None) or []:
            add(t, subagent_only=True)
        return result()

    # Pre-setup fallback (no compiled graph yet): re-derive the shared base.
    denied = set(denylist)
    try:
        from graph.self_improvement import lead_skill_edit_allowed
        from tools.lg_tools import get_all_tools

        dropped: list = []
        core = get_all_tools(
            STATE.knowledge_store,
            scheduler=STATE.scheduler,
            inbox_store=STATE.inbox_store,
            tasks_store=STATE.tasks_store,
            goal_enabled=bool(getattr(cfg, "goal_enabled", False)) if cfg else False,
            soul_edit_enabled=bool(getattr(cfg, "soul_self_edit_enabled", False)) if cfg else False,
            skill_edit_enabled=lead_skill_edit_allowed(cfg) if cfg else False,
            dropped=dropped,
        )
        for t in core:
            add(t, "core")
        for t in dropped:
            add(t, "core", enabled=False)
    except Exception:  # noqa: BLE001
        log.exception("[tools] core enumeration failed")
    for t in getattr(STATE, "plugin_tools", None) or []:
        add(t, "plugin", enabled=getattr(t, "name", None) not in denied)
    for t in getattr(STATE, "mcp_tools", None) or []:
        add(t, "mcp", enabled=getattr(t, "name", None) not in denied)
    return result()


async def _operator_subagent_run(req: dict):
    if STATE.graph is None:
        raise RuntimeError("agent graph is not loaded; finish setup first")
    return await _operator_run_manual_subagent(
        config=STATE.graph_config,
        knowledge_store=STATE.knowledge_store,
        scheduler=STATE.scheduler,
        description=req.get("description", ""),
        prompt=req.get("prompt", ""),
        subagent_type=req.get("type") or req.get("subagent_type", "researcher"),
        extra_tools=STATE.plugin_tools + STATE.mcp_tools,
        session_id=req.get("session_id", ""),
    )


async def _operator_subagent_batch(req: dict):
    if STATE.graph is None:
        raise RuntimeError("agent graph is not loaded; finish setup first")
    return await _operator_run_manual_subagent_batch(
        config=STATE.graph_config,
        knowledge_store=STATE.knowledge_store,
        scheduler=STATE.scheduler,
        tasks=req.get("tasks", []),
        extra_tools=STATE.plugin_tools + STATE.mcp_tools,
    )


def _publish_scheduler_changed(job_id: str, action: str) -> None:
    """Best-effort ``scheduler.changed`` so the Work view's Schedules section refreshes live
    on a console-driven add / edit / cancel / pause / resume / undo-restore instead of
    polling (#4955 §4.3, §5.4). The scheduler itself only publishes ``scheduler.fired`` (ADR
    0051); these mutations don't go through its poll loop, so they announce themselves here on
    the same bus (``_event_bus`` — what the scheduler gets as ``event_publish``). ``action`` is
    one of "added", "updated", "canceled", "enabled", "disabled" or "restored". A bus hiccup is
    logged and never fails the request that already succeeded."""
    try:
        _event_bus.publish("scheduler.changed", {"job_id": job_id, "action": action})
    except Exception:  # noqa: BLE001 — the event is best-effort
        log.exception("[scheduler] changed-event publish failed for %s (%s)", job_id, action)


async def _operator_scheduler_list() -> dict:
    import asyncio

    if STATE.scheduler is None:
        return {"jobs": [], "backend": "disabled"}
    jobs = await asyncio.to_thread(STATE.scheduler.list_jobs)
    return {
        "jobs": [j.as_dict() for j in jobs],
        "backend": getattr(STATE.scheduler, "name", "local"),
    }


async def _operator_scheduler_add(req: dict) -> dict:
    import asyncio

    if STATE.scheduler is None:
        raise RuntimeError("scheduler is not loaded (disabled or setup incomplete)")
    prompt = (req.get("prompt") or "").strip()
    schedule = (req.get("schedule") or "").strip()
    if not prompt:
        raise ValueError("prompt is required")
    if not schedule:
        raise ValueError("schedule is required")
    job = await asyncio.to_thread(
        STATE.scheduler.add_job,
        prompt,
        schedule,
        job_id=req.get("job_id") or None,
        timezone=req.get("timezone") or None,
        # Chat ownership for a console-created job (work-consolidation §10.3): the same
        # fields the agent's `schedule_task` stamps — optional, so older callers are
        # unchanged. The route model already type-checked both as str | None.
        context_id=req.get("context_id") or None,
        origin_session=req.get("origin_session") or None,
    )
    _publish_scheduler_changed(job.id, "added")
    return job.as_dict()


async def _operator_scheduler_cancel(job_id: str) -> dict:
    import asyncio

    if STATE.scheduler is None:
        raise RuntimeError("scheduler is not loaded (disabled or setup incomplete)")
    # Snapshot the job BEFORE cancelling so the cancel can be undone (#4955 Q10). A job that
    # isn't there reads None — then there's nothing to stash, and the not-found path below
    # answers the unchanged 404.
    job = await asyncio.to_thread(_scheduler_job, STATE.scheduler, job_id)
    canceled = await asyncio.to_thread(STATE.scheduler.cancel_job, job_id)
    if not canceled:
        # `cancel_job` answers False both for "no such job" and for a store error it
        # swallowed; only the first is a 404 (#3973). A job that is still there was NOT
        # canceled, and saying "not found" about it would be a lie.
        from operator_api.routes import NotFoundError

        if await asyncio.to_thread(_scheduler_job, STATE.scheduler, job_id) is None:
            raise NotFoundError(f"No scheduled job {job_id!r}.")
        raise RuntimeError(f"scheduler could not cancel job {job_id!r}")
    _publish_scheduler_changed(job_id, "canceled")
    out = {"canceled": True}
    if job is not None:
        out["undo_token"] = _stash_schedule_undo(job.as_dict(), STATE.scheduler)
    return out


def _stash_schedule_undo(job: dict, scheduler) -> str:
    """Stash a just-cancelled scheduled job and return its undo token (#4955 Q10).

    The restore re-adds the job through ``scheduler.add_job`` with its ORIGINAL id, prompt,
    schedule and timezone (plus its context/origin/ttl/max_fires so the restored job behaves
    exactly as it did). The snapshot also preserves its fence, paused state, timestamps
    and run history atomically. A ONE-SHOT WHOSE TIME HAS ALREADY PASSED is restored as-is —
    its past fire time is kept, so the scheduler fires it on its next tick rather than
    dropping it.

    ``scheduler`` is captured here (not re-read from ``STATE`` at redeem time) so the undo
    targets the same backend the cancelled job lived on. ``add_job`` raises ``ValueError``
    if a job already exists under that id (one was recreated between the cancel and the undo)
    — a 400 at the route, so the stale restore doesn't clobber the live job.
    """
    from operator_api.undo import LEDGER

    def _restore(data: dict, _sched=scheduler) -> None:
        from scheduler.interface import Job

        _sched.add_job(
            data["prompt"],
            data["schedule"],
            job_id=data.get("id"),
            timezone=data.get("timezone"),
            context_id=data.get("context_id"),
            origin_session=data.get("origin_session"),
            ttl=data.get("ttl"),
            max_fires=data.get("max_fires"),
            restore_state=Job(**data),
        )
        _publish_scheduler_changed(data.get("id"), "restored")

    return LEDGER.stash("schedule", job, _restore)


async def _operator_scheduler_update(job_id: str, req: dict) -> dict:
    """Edit a job in place — a PARTIAL update (#3957).

    ``req`` carries only the fields the caller sent: an omitted ``prompt`` /
    ``schedule`` / ``timezone`` keeps the job's current value, so rescheduling no
    longer means restating the prompt (that 422'd). A field that IS sent is still
    validated — an empty prompt or schedule is refused, and the merged schedule /
    timezone go through the backend's own validation (ValueError → 400). An explicit
    ``timezone: null`` clears the timezone back to UTC."""
    import asyncio

    if STATE.scheduler is None:
        raise RuntimeError("scheduler is not loaded (disabled or setup incomplete)")
    fields = {k: req[k] for k in ("prompt", "schedule", "timezone") if k in req}
    if not fields:
        raise ValueError("nothing to update: send at least one of prompt, schedule, timezone")
    for key in ("prompt", "schedule"):
        if key in fields and not (fields[key] or "").strip():
            raise ValueError(f"{key} cannot be empty")
    current = await asyncio.to_thread(_scheduler_job, STATE.scheduler, job_id)
    if current is None:
        from operator_api.routes import NotFoundError

        raise NotFoundError(f"No scheduled job {job_id!r}.")  # a 404, not a 400 (#3973)
    prompt = fields["prompt"].strip() if "prompt" in fields else current.prompt
    schedule = fields["schedule"].strip() if "schedule" in fields else current.schedule
    timezone = (fields["timezone"] or None) if "timezone" in fields else getattr(current, "timezone", None)
    job = await asyncio.to_thread(
        STATE.scheduler.update_job,
        job_id,
        prompt,
        schedule,
        timezone=timezone,
    )
    _publish_scheduler_changed(job_id, "updated")
    return job.as_dict()


async def _operator_scheduler_set_enabled(job_id: str, enabled: bool) -> dict:
    """Pause (``enabled=False``) or resume (``enabled=True``) a job in place — the Work view's
    Schedules toggle (#4955 §4.3).

    Calls the backend's OPTIONAL ``set_enabled`` (bd-0ia51.6) through ``getattr``; a backend
    that doesn't implement it raises ``NotImplementedError`` (a 501 at the route). An unknown
    id is a 404 (``NotFoundError``) — checked before the call so the ``ValueError`` the backend
    raises for a missing id doesn't come back as a 400, while a genuine bad-schedule
    ``ValueError`` on resume still does. Publishes ``scheduler.changed`` ("enabled" on resume,
    "disabled" on pause) and returns ``{"job": job.as_dict()}``."""
    import asyncio

    if STATE.scheduler is None:
        raise RuntimeError("scheduler is not loaded (disabled or setup incomplete)")
    set_enabled = getattr(STATE.scheduler, "set_enabled", None)
    if not callable(set_enabled):
        raise NotImplementedError("This scheduler backend does not support pause/resume.")
    # Mirror update's 404-before-mutate: an unknown id is a 404, not the ValueError
    # set_enabled raises for it (which _http_error would answer 400).
    if await asyncio.to_thread(_scheduler_job, STATE.scheduler, job_id) is None:
        from operator_api.routes import NotFoundError

        raise NotFoundError(f"No scheduled job {job_id!r}.")
    job = await asyncio.to_thread(set_enabled, job_id, enabled)
    _publish_scheduler_changed(job_id, "enabled" if enabled else "disabled")
    return {"job": job.as_dict()}


async def _operator_scheduler_runs(job_id: str, limit: int, before: str | None = None) -> dict:
    """A job's run history, newest first — read from the scheduler's own ledger through
    the backend's OPTIONAL ``list_runs`` (ADR 0135 D8; no second history store).

    ``before`` is the ``next_cursor`` of an earlier page: only runs older than it are
    returned. ``next_cursor`` is the cursor for the next older page when this one came
    back full, else ``None``. A cursor the backend cannot read is a ``ValueError`` (a 400),
    as is any cursor sent to a backend that has ``list_runs`` but no ``list_runs_page``.

    A backend without ``list_runs`` raises ``NotImplementedError`` (a 501 at the route).
    The ledger outlives its job (a finished one-shot is deleted, its runs are not), so an
    id is unknown — ``NotFoundError``, a 404 — only when it has neither a job nor a run.
    Read-only: publishes nothing."""
    import asyncio

    if STATE.scheduler is None:
        raise RuntimeError("scheduler is not loaded (disabled or setup incomplete)")
    list_runs = getattr(STATE.scheduler, "list_runs", None)
    if not callable(list_runs):
        raise NotImplementedError("This scheduler backend does not keep run history.")
    list_runs_page = getattr(STATE.scheduler, "list_runs_page", None)
    if callable(list_runs_page):
        page = await asyncio.to_thread(list_runs_page, job_id, limit, before)
        runs, next_cursor = page["runs"], page["next_cursor"]
    elif before is not None:
        raise ValueError("This scheduler backend does not page run history.")
    else:
        runs, next_cursor = await asyncio.to_thread(list_runs, job_id, limit), None
    if not runs and await asyncio.to_thread(_scheduler_job, STATE.scheduler, job_id) is None:
        # A page past the oldest run is empty for a job that is gone but has history:
        # the id is unknown only when it has no run at all.
        if before is None or not await asyncio.to_thread(list_runs, job_id, 1):
            from operator_api.routes import NotFoundError

            raise NotFoundError(f"No scheduled job {job_id!r}.")
    return {"job_id": job_id, "runs": runs, "next_cursor": next_cursor}


def _scheduler_job(scheduler, job_id: str):
    """One job by id — ``get_job`` where the backend has it, else a ``list_jobs`` scan
    (``get_job`` isn't part of the minimal ``SchedulerBackend`` protocol)."""
    getter = getattr(scheduler, "get_job", None)
    if callable(getter):
        return getter(job_id)
    return next((j for j in scheduler.list_jobs() if j.id == job_id), None)


async def _operator_goals_list() -> dict:
    import asyncio

    if STATE.goal_controller is None:
        return {"goals": [], "enabled": False}
    states = await asyncio.to_thread(STATE.goal_controller.store.all)
    return {"goals": [s.to_dict() for s in states], "enabled": True}


async def _operator_goals_clear(session_id: str, close_tasks: bool = False) -> dict:
    import asyncio

    if STATE.goal_controller is None:
        return {"cleared": False, "enabled": False, "tasks_closed": 0}
    store = STATE.goal_controller.store
    # Snapshot the goal BEFORE clearing so the delete can be undone (#4955 Q10). A session
    # with no goal reads None — then there's nothing to clear or stash, and the response is
    # the unchanged `{cleared: False}` not-found shape.
    state = await asyncio.to_thread(store.get, session_id)
    cleared = await asyncio.to_thread(store.clear, session_id)
    # Stopping a goal can also close the tasks it filed — they're the goal's backlog,
    # session-scoped (ADR 0079), so a stopped goal needn't leave orphaned open tasks behind.
    tasks_closed = 0
    if close_tasks and session_id and STATE.tasks_store is not None:
        tasks_closed = await asyncio.to_thread(_close_session_tasks, session_id)
    out = {"cleared": bool(cleared), "tasks_closed": tasks_closed}
    if cleared and state is not None:
        out["undo_token"] = _stash_undo("goal", session_id, state, store, GoalState.from_dict)
    return out


def _stash_undo(kind: str, key: str, record, store, rebuild) -> str:
    """Stash an undo for a just-cleared goal/watch and return its token (#4955 Q10).

    The restore writes the snapshot back through the store's own ``set`` (rebuilt with
    ``rebuild`` = ``GoalState.from_dict`` / ``Watch.from_dict``), which re-fires the store's
    ``goal.changed`` / ``watch.changed`` event so every open console refreshes. A restored
    watch keeps its id, settings, and status.

    REFUSES to clobber: ``key`` is the store key the delete used (goal ``session_id`` / watch
    ``id``). If a NEW record was created under that key between the delete and the undo, the
    restore raises ``ConflictError`` (a 409) rather than overwriting the newer live record and
    its progress with the stashed snapshot. An occupied key means "put it back" no longer
    applies — the slot the deleted record held is taken.

    LIMIT: a goal cleared with ``close_tasks=true`` restores ONLY the goal — the tasks its
    backlog closed stay closed. Undo brings the goal back; reopening its tasks is a separate
    operator action.
    """
    from operator_api.undo import LEDGER

    snapshot = record.to_dict()

    def _restore(data: dict, _store=store, _rebuild=rebuild, _key=key, _kind=kind) -> None:
        if _store.get(_key) is not None:
            # Imported lazily (like the NotFoundError raises above) to avoid a routes ↔
            # console_handlers import cycle; the restore runs at redeem time, off the loop.
            from operator_api.routes import ConflictError

            raise ConflictError(
                f"Cannot undo: a {_kind} already exists under this id — it was recreated "
                f"after the delete, so restoring would overwrite it."
            )
        _store.set(_rebuild(data))

    return LEDGER.stash(kind, snapshot, _restore)


def _close_session_tasks(session_id: str) -> int:
    """Close every OPEN task a goal filed (its session-scoped backlog, ADR 0079). Best-effort
    per task; returns the count closed. Runs off the event loop (``to_thread``)."""
    store = STATE.tasks_store
    closed = 0
    for issue in store.list(include_closed=False, session_id=session_id):
        try:
            store.close(issue["id"], reason="goal stopped")
            closed += 1
        except Exception:  # noqa: BLE001 — one bad task must not abort the sweep
            log.warning("[goals] failed to close task %s on goal stop", issue.get("id"), exc_info=True)
    return closed


async def _operator_goals_set(body: dict) -> dict:
    """Operator goal-set (ADR 0066) — the trusted operator channel. This route lives on the
    ``/api`` operator surface, which the auth path ceiling restricts to the operator
    credential, so it accepts ANY verifier type (command/test/ci/data included) — unlike the
    plugin-only programmatic ``set_goal_safe``. The route maps ok=False to 400."""
    if STATE.goal_controller is None:
        return {"ok": False, "error": "goal mode is not enabled"}
    body = body or {}
    sid = str(body.get("session_id") or "").strip()
    if not sid:
        return {"ok": False, "error": "session_id is required"}
    from runtime.session_ids import session_id_problem

    problem = session_id_problem(sid)
    if problem is not None:
        return {"ok": False, "error": problem}
    # Optional completion-contract fields (ADR 0073). Backward-compatible: a body
    # with only {session_id, condition, verifier} still works. A string sent where
    # a list is expected is coerced to a 1-element list; anything else is ignored
    # (the controller re-coerces defensively too).
    ok, msg = STATE.goal_controller.set_goal_operator(
        sid,
        body.get("condition"),
        body.get("verifier") or {},
        max_iterations=body.get("max_iterations"),
        no_progress_limit=body.get("no_progress_limit"),
        outcome=str(body.get("outcome") or ""),
        constraints=_as_str_list(body.get("constraints")),
        boundaries=_as_str_list(body.get("boundaries")),
        stop_when=str(body.get("stop_when") or ""),
    )
    if not ok:
        return {"ok": False, "error": msg}
    # Parity with the chat `/goal` SET (#1910): by default, kick an initial drive turn so a
    # goal set programmatically starts working immediately instead of sitting idle until the
    # next turn in this session (the chat kickoff injection at iteration 0 re-states the goal).
    # The console PANEL passes `kick: false` — it drives the goal from a dedicated chat tab so
    # the loop STREAMS LIVE into it, rather than running as a headless background turn.
    kicked = _safe_kick(sid, "Begin working toward your active goal now.") if body.get("kick", True) else False
    return {"ok": True, "message": msg, "kicked": kicked}


# The only keys a ``PATCH /api/goals/{sid}`` body may carry (#4955 Q9) — the completion
# contract (ADR 0073) plus the two per-goal budgets. The condition, verifier, status and
# per-iteration history are deliberately absent: they're set once (condition/verifier) or
# owned by the drive loop (status/history), so a body naming any other key is a 400.
_GOAL_EDITABLE_FIELDS = ("outcome", "constraints", "boundaries", "stop_when", "max_iterations", "no_progress_limit")


async def _operator_goals_update(session_id: str, body: dict) -> dict:
    """Edit a goal in place (#4955 Q9). Loads the goal, applies
    ONLY the editable fields the body names, and writes it back through ``store.set`` (which
    re-fires ``goal.changed`` so every open console refreshes). Returns the updated goal.

    The condition, verifier, status and history never change here — a body naming any of them
    (or any other non-editable key) is a ``ValueError`` → 400, and nothing is written. An
    unknown session is a ``NotFoundError`` → 404; goal mode switched off is a
    ``GoalsDisabledError`` → 503. A ``max_iterations`` below the goal's current ``iteration``
    would strand the drive loop (``iteration >= max_iterations`` is already true), so it's a
    400 too. ``max_iterations``/``no_progress_limit`` reuse the goal-set bounds (a whole
    number in ``1..MAX``)."""
    import asyncio

    from graph.goals.types import goal_budget_problem
    from operator_api.routes import GoalsDisabledError, NotFoundError

    if STATE.goal_controller is None:
        raise GoalsDisabledError("goal mode is not enabled")
    body = body or {}
    rejected = sorted(k for k in body if k not in _GOAL_EDITABLE_FIELDS)
    if rejected:
        raise ValueError(
            "these goal fields cannot be edited in place: "
            + ", ".join(rejected)
            + " (editable: "
            + ", ".join(_GOAL_EDITABLE_FIELDS)
            + ")"
        )
    # Same bounds as the goal-set request model (1..MAX, a whole number, never a bool).
    # ``goal_budget_problem`` skips an absent/``None`` value, so only a key the body actually
    # sent is checked.
    problem = goal_budget_problem(body.get("max_iterations"), body.get("no_progress_limit"))
    if problem is not None:
        raise ValueError(problem)

    store = STATE.goal_controller.store

    def update():
        with store.transaction():
            state = store.get(session_id)
            if state is None:
                raise NotFoundError(f"no goal for session {session_id!r}")

            max_iterations = body.get("max_iterations")
            if max_iterations is not None and max_iterations < state.iteration:
                raise ValueError(
                    f"max_iterations ({max_iterations}) is below the goal's current iteration "
                    f"({state.iteration}); it would exhaust the goal immediately."
                )

            # Apply only the keys present. A string is coerced like the set handler does; a budget
            # sent as an explicit ``null`` is a no-op (the field stays at its current value).
            if "outcome" in body:
                state.outcome = str(body["outcome"] or "")
            if "constraints" in body:
                state.constraints = _as_str_list(body["constraints"])
            if "boundaries" in body:
                state.boundaries = _as_str_list(body["boundaries"])
            if "stop_when" in body:
                state.stop_when = str(body["stop_when"] or "")
            if max_iterations is not None:
                state.max_iterations = max_iterations
            no_progress_limit = body.get("no_progress_limit")
            if no_progress_limit is not None:
                state.no_progress_limit = no_progress_limit

            store.set(state)
            return {"goal": state.to_dict()}

    return await asyncio.to_thread(update)


def _safe_kick(session_id: str, prompt: str) -> bool:
    """Best-effort: enqueue a drive turn via ``run_in_session`` without ever crashing the
    caller — the goal is already persisted, so a scheduler hiccup (or a non-dict return) must
    NOT 500 the request (QA #2091). Returns True only when the turn was actually enqueued."""
    try:
        from graph.goals.types import goal_run_job_id
        from graph.sdk import run_in_session

        # The goal-run job id lets the console stream this as a goal run (not a collapsed
        # "Scheduled task" card) and makes a repeated kick replace the pending one.
        res = run_in_session(session_id, prompt, job_id=goal_run_job_id(session_id))
        return bool(isinstance(res, dict) and res.get("ok"))
    except Exception:  # noqa: BLE001 — a kickoff failure must not fail the goal op
        log.warning("[goals] run_in_session kick failed for %s", session_id, exc_info=True)
        return False


async def _operator_goals_resume(session_id: str) -> dict:
    """Kick a headless continuation turn for an ACTIVE goal (ADR 0079). Used when a chat tab
    that was driving a goal is closed: the goal keeps running in the background instead of
    being stranded (the inline drive loop dies with the tab's stream). 400 (no-op) when the
    session has no active goal — a terminal goal uses ``/rearm`` instead."""
    import asyncio

    if STATE.goal_controller is None:
        return {"ok": False, "error": "goal mode is not enabled"}
    state = await asyncio.to_thread(STATE.goal_controller.active_goal, session_id)
    if state is None:
        return {"ok": False, "error": "no active goal for this session"}
    return {"ok": True, "kicked": _safe_kick(session_id, "Resume working toward your active goal now.")}


def _as_str_list(value) -> list[str]:
    """Coerce a JSON-body contract list field to ``list[str]``: a bare string → a
    1-element list, a list → stringified element-wise (blank entries dropped),
    anything else (dict/number/None) → ``[]`` (ADR 0073)."""
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if str(v).strip()]
    return []


async def _operator_goals_rearm(session_id: str, body: dict) -> dict:
    """Re-arm a goal (ADR 0079 lifecycle) — extend an active goal's iteration budget, or
    reactivate a TERMINAL one and kick a fresh drive turn so the loop resumes. Operator
    surface only (the ADR 0066 ``/api`` path ceiling). Maps ok=False → 400 at the route."""
    import asyncio

    if STATE.goal_controller is None:
        return {"ok": False, "error": "goal mode is not enabled"}
    try:
        add = int((body or {}).get("add_iterations") or 0)
    except (TypeError, ValueError):
        add = 0
    ok, msg, resumed, _state = await asyncio.to_thread(STATE.goal_controller.rearm, session_id, add_iterations=add)
    if not ok:
        return {"ok": False, "error": msg}
    # A reactivated (terminal → active) goal needs a turn to resume driving — enqueue a
    # one-shot turn; the chat kickoff injection (iteration 0) states the goal. Extending a
    # still-active goal needs no kick (its loop is live and picks up the higher cap).
    kicked = _safe_kick(session_id, "Resume working toward your active goal now.") if resumed else False
    return {"ok": True, "message": msg, "resumed": resumed, "kicked": kicked}


async def _operator_watches_list() -> dict:
    import asyncio

    if STATE.watch_controller is None:
        return {"watches": [], "enabled": False}
    watches = await asyncio.to_thread(STATE.watch_controller.list_watches)
    return {"watches": [w.to_dict() for w in watches], "enabled": True}


async def _operator_watches_clear(watch_id: str) -> dict:
    import asyncio

    if STATE.watch_controller is None:
        return {"cleared": False, "enabled": False}
    store = STATE.watch_controller.store
    # Snapshot the watch BEFORE clearing so the delete can be undone (#4955 Q10). An unknown
    # id reads None — nothing to clear or stash, and the response stays `{cleared: False}`.
    watch = await asyncio.to_thread(store.get, watch_id)
    cleared = await asyncio.to_thread(STATE.watch_controller.clear, watch_id)
    out = {"cleared": bool(cleared)}
    if cleared and watch is not None:
        out["undo_token"] = _stash_undo("watch", watch_id, watch, store, Watch.from_dict)
    return out


async def _operator_watches_set(body: dict) -> dict:
    """Operator watch-create (ADR 0067) — the trusted operator channel on the ``/api`` surface
    (operator-tier by the ADR 0066 ceiling), so it accepts ANY verifier type (command/test/ci/
    data), unlike the plugin-only agent/SDK path. Maps ok=False → 400."""
    if STATE.watch_controller is None:
        return {"ok": False, "error": "watch mode is not available"}
    body = body or {}
    from graph.watches.controller import WatchController

    ok, msg, _w = STATE.watch_controller.create(
        condition=body.get("condition"),
        verifier=body.get("verifier") or {},
        watch_id=body.get("watch_id"),
        interval_s=body.get("interval_s"),
        deadline=WatchController._parse_deadline(body.get("deadline")),
        stall_after=WatchController._parse_stall_after(body.get("stall_after")),
        run_prompt=body.get("run_prompt") or "",
        run_session=body.get("run_session") or "",
        trigger=body.get("trigger") or "met",
        repeat=bool(body.get("repeat")),
        trusted=True,
    )
    return {"ok": ok, "message": msg} if ok else {"ok": False, "error": msg}


async def _operator_verifier_catalog() -> dict:
    """Every verifier an operator can choose, from every source (ADR 0028/0067).

    The console's goal + watch creators used to hardcode the core types in TypeScript, which
    both drifted from the server registry (`plugin` was missing) and made every
    plugin-contributed check unreachable from the console — even though the operator API has
    always accepted them. This is the one place that enumerates them, built live."""
    from graph.goals.verifiers import verifier_catalog

    return verifier_catalog()


async def _operator_watches_update(watch_id: str, body: dict) -> dict:
    """Operator watch-edit (ADR 0067) — the trusted channel, so it may change ANY field
    including the verifier. Only keys PRESENT in the body are touched: an absent key means
    "leave it", while an explicit ``null`` means "clear it" (drop the deadline, stop
    stall-detecting). Maps ok=False → 400."""
    from graph.watches.controller import WatchController

    if STATE.watch_controller is None:
        return {"ok": False, "error": "watch mode is not available"}
    body = body or {}
    picks: dict = {}
    if "condition" in body:
        picks["condition"] = body["condition"]
    if "verifier" in body:
        # No "clear the verifier": a watch without one can never evaluate, so an empty
        # verifier is a malformed edit, not a way to disarm. Clear the watch instead.
        if not body["verifier"]:
            return {"ok": False, "error": "verifier cannot be empty — clear the watch instead of disarming it"}
        picks["verifier"] = body["verifier"]
    if "interval_s" in body:
        picks["interval_s"] = body["interval_s"]
    if "deadline" in body:
        # Same parse as create: epoch seconds or ISO-8601. An explicit null clears it, and
        # `_parse_deadline(None)` is also None, so both spellings land on "no deadline".
        picks["deadline"] = WatchController._parse_deadline(body["deadline"])
    if "stall_after" in body:
        picks["stall_after"] = WatchController._parse_stall_after(body["stall_after"])
    if "run_prompt" in body:
        picks["run_prompt"] = body["run_prompt"] or ""
    if "run_session" in body:
        picks["run_session"] = body["run_session"] or ""
    if "trigger" in body:
        picks["trigger"] = body["trigger"] or "met"
    if "repeat" in body:
        picks["repeat"] = bool(body["repeat"])
    if not picks:
        return {"ok": False, "error": "nothing to update — send at least one editable field"}
    ok, msg, watch = await STATE.watch_controller.update(watch_id, trusted=True, **picks)
    if not ok:
        return {"ok": False, "error": msg}
    return {"ok": True, "message": msg, "watch": watch.to_dict() if watch else None}


async def _operator_activity_list() -> dict:
    """Return the Activity provenance feed (ADR 0022) — newest-first entries
    with origin/trigger/priority — plus the thread's message history from the
    checkpointer (for the continue view). The console renders the feed and
    opens the thread on demand."""
    import asyncio

    # recent() is sync sqlite — offload it off the loop (#875), mirroring the
    # scheduler/goals handlers above.
    entries = await asyncio.to_thread(STATE.activity_log.recent, 100) if STATE.activity_log is not None else []
    messages: list[dict] = []
    if STATE.checkpointer is not None:
        thread_id = f"a2a:{ACTIVITY_CONTEXT}"
        try:
            tup = await STATE.checkpointer.aget_tuple({"configurable": {"thread_id": thread_id}})
            raw = (tup.checkpoint or {}).get("channel_values", {}).get("messages", []) if tup else []
        except Exception:
            log.exception("[activity] failed to read thread %s", thread_id)
            raw = []
        for m in raw:
            role = getattr(m, "type", "")
            content = getattr(m, "content", "")
            if not isinstance(content, str):
                content = str(content)
            if role == "human":
                messages.append({"role": "user", "content": content})
            elif role == "ai":
                visible = extract_output(content) or content
                if visible.strip():
                    messages.append({"role": "assistant", "content": visible})
            # tool/system messages are omitted from the surface view
    return {"context_id": ACTIVITY_CONTEXT, "entries": entries, "messages": messages}


def _inbox_authorized(token: str | None) -> bool:
    """Validate the inbound bearer token (ADR 0003). Mirrors the A2A posture:
    when no token is configured the endpoint is open (dev), else it must match."""
    active = (
        (STATE.graph_config.auth_token if STATE.graph_config else "") or os.environ.get("A2A_AUTH_TOKEN", "") or ""
    ).strip()
    if not active:
        return True
    if hmac.compare_digest(token or "", active):
        return True
    # A fleet member sits behind its hub (ADR 0089): a caller the hub already authenticated
    # arrives carrying the fleet service token, not this member's own bearer. Comparing only
    # against the member's token turned every proxied `protoagent dm` into a 401 on a
    # member that has one. Accept what the auth middleware itself rates operator at full
    # scope; `credential_tier` has no open-mode shortcut, so an unknown string stays refused.
    try:
        from a2a_impl.auth import SCOPE_FULL, bearer_scope, credential_tier

        return bool(token) and credential_tier(token) == "operator" and bearer_scope(token) == SCOPE_FULL
    except Exception:  # noqa: BLE001 — an auth lookup that fails must refuse, never admit
        log.exception("[inbox] could not classify the presented bearer")
        return False


async def _fire_activity_from_inbox(item: dict) -> bool:
    """Fire a now-priority inbox item as a turn into the Activity thread.
    The concrete A2A sender is registered by ``server.a2a`` so this module does
    not import across the operator_api → server boundary."""
    import time

    if STATE.storm_guard is not None and not STATE.storm_guard.allow(time.monotonic()):
        log.warning("[inbox] storm guard suppressed now-fire for item %s", item.get("id"))
        return False
    delivery = getattr(STATE, "inbox_now_delivery", None)
    if not callable(delivery):
        log.warning(
            "[inbox] now-fire unavailable for item %s: A2A delivery hook is not registered",
            item.get("id"),
        )
        return False
    try:
        return bool(await delivery(item))
    except Exception:
        log.exception("[inbox] now-fire failed for item %s", item.get("id"))
        return False


async def _operator_inbox_add(payload: dict) -> dict:
    """Ingest an inbound item (ADR 0003). now-priority fires an Activity turn;
    others queue for check_inbox. Dedup is handled by the store."""
    import asyncio

    if STATE.inbox_store is None:
        raise RuntimeError("inbox not loaded; finish setup first")
    # add() is sync sqlite — offload it off the loop (#875).
    # ``deliver: "thread"`` — an outside message for the operator's live chat. It never
    # fires a turn of its own (so the priority tier is moot: stored as ``next``); the chat
    # folds it in at its next model call (graph/middleware/outside_messages.py).
    delivery = (payload.get("deliver", "") or "").strip()
    to_thread = delivery == "thread"
    # `session` addresses the message to ONE chat thread (two tabs, two senders). Only an
    # operator chat can be named: that is the only kind of session that reads these.
    target = (payload.get("session", "") or "").strip()
    if target and not target.startswith("chat-"):
        raise ValueError(f"{target!r} is not a chat thread id (they start with 'chat-')")
    # Display-only provenance (ADR 0131 D2): the chat that caused the item and a small origin
    # dict. The store filters `origin` to caller/caller_kind/on_behalf_of; neither field routes
    # or authorizes delivery, so they are passed straight through alongside the tier fields.
    origin = payload.get("origin")
    item = await asyncio.to_thread(
        STATE.inbox_store.add,
        payload.get("text", ""),
        priority="next" if to_thread else (payload.get("priority", "next") or "next"),
        source=payload.get("source", "") or "",
        dedup_key=payload.get("dedup_key", "") or "",
        delivery=delivery,
        target_session=target,
        needs_human=bool(payload.get("needs_human")),
        origin_session=(payload.get("origin_session", "") or "").strip(),
        origin=origin if isinstance(origin, dict) else None,
    )
    if item is None:
        return {"ok": True, "deduped": True}
    if to_thread:
        log.info("[inbox] outside message %s queued for the live chat (from %s)", item["id"], item.get("source") or "?")

    fired = False
    if item["priority"] == "now":
        # Deliver-BEFORE-fire (#1375): mark the now-item delivered before its Activity turn
        # runs, so the fired turn can't re-read its own trigger via check_inbox (double
        # processing). If the fire never happens (storm-blocked / failed), restore it to
        # pending so it isn't lost — check_inbox stays the fallback delivery path.
        premarked = False
        try:
            premarked = (await asyncio.to_thread(STATE.inbox_store.mark_delivered, [item["id"]])) == 1
        except Exception:  # noqa: BLE001 — delivery reservation failures fall back to pull
            log.warning("[inbox] could not pre-mark now-item %s delivered", item.get("id"))
        if premarked:
            fired = await _fire_activity_from_inbox(item)
        else:
            log.warning("[inbox] now-fire skipped for item %s: could not reserve delivery", item.get("id"))
        if premarked and not fired:
            log.warning("[inbox] now-fire not accepted for item %s; restoring pending fallback", item.get("id"))
            try:
                await asyncio.to_thread(STATE.inbox_store.mark_pending, [item["id"]])
            except Exception:  # noqa: BLE001 — restore is best-effort
                log.warning("[inbox] could not restore unfired now-item %s to pending", item.get("id"))

    # Badge dedup (#1375): publish `inbox.item` ONLY for items that actually LAND in the queue
    # — next/later items, or a now-item whose fire failed (now pending again). A fired now-item
    # is an Activity event (the `activity.message` push covers it), not an inbox arrival, so it
    # no longer double-bumps both the Inbox and Activity widget badges.
    if not fired:
        _event_bus.publish(
            "inbox.item",
            {
                "id": item["id"],
                "priority": item["priority"],
                "source": item.get("source") or "",
                "text": item["text"],
                "delivery": item.get("delivery") or "",
                "session": item.get("target_session") or "",
                # Only an operator-class page may raise the console's Needs-you alert;
                # an undelivered page that is merely waiting its retry stays "queued".
                "needs_human": needs_operator_attention(item),
            },
        )
    return {"ok": True, "item": _inbox_row(item), "fired": fired}


def _inbox_row(item: dict) -> dict:
    """Decorate a raw store row for the /api/inbox surfaces: ``queued_since`` +
    ``attempts`` let the feed say "Queued — runs when <agent> is free · n retries"
    for an undelivered page awaiting its retry, and ``needs_human`` (a clean bool,
    derived — a declared flag OR a known operator-class source such as a projectBoard
    block page) is the ONLY thing allowed to raise a Needs-you alert for it.
    ``retries_exhausted`` marks a pending now page whose automatic retry budget is
    spent (and that no completion pass will pick up), so the feed stops promising
    "runs when the agent is free" for it."""
    row = dict(item)
    row["queued_since"] = None if item.get("delivered_at") else item.get("created_at")
    row["attempts"] = int(item.get("recovery_attempts") or 0)
    row["needs_human"] = needs_operator_attention(item)
    # Display-only provenance (ADR 0131 D2): surface the originating chat and the parsed
    # origin dict (never the raw origin_meta JSON blob). Both default empty.
    row["origin_session"] = item.get("origin_session") or ""
    row["origin"] = origin_meta_fields(item.get("origin_meta"))
    row["retries_exhausted"] = bool(
        not item.get("delivered_at")
        and item.get("priority") == "now"
        and not item.get("recovery_accepted_at")  # accepted pages are completed regardless
        and row["attempts"] >= RECOVERY_MAX_ATTEMPTS
    )
    return row


async def _operator_inbox_list(floor: str, include_delivered: bool) -> dict:
    import asyncio

    if STATE.inbox_store is None:
        return {"items": []}
    # list() is sync sqlite — offload it off the loop (#875).
    items = await asyncio.to_thread(
        STATE.inbox_store.list,
        priority_floor=floor or "later",
        include_delivered=include_delivered,
        include_recovery_claimed=True,
        include_thread=True,  # the operator's view shows outside messages too
        limit=200,
    )
    return {"items": [_inbox_row(i) for i in items]}


#: Longest a single `GET /api/inbox/{id}?wait=` holds the connection. Kept under the fleet
#: proxy / CLI read timeouts; a sender that wants to wait longer just asks again.
_INBOX_WAIT_CAP_S = 25.0


async def _operator_inbox_get(item_id: int, wait: float = 0.0) -> dict:
    """One inbox item, with its delivery state and the agent's reply if there is one.

    ``wait`` long-polls for a reply: the call returns as soon as the agent answers
    (``reply_to_dm``), or after ``wait`` seconds (capped) with the item as it stands.
    This is what ``protoagent dm --wait`` sits on.
    """
    import asyncio
    import time

    from operator_api.routes import NotFoundError

    if STATE.inbox_store is None:
        raise RuntimeError("inbox not loaded; finish setup first")
    deadline = time.monotonic() + max(0.0, min(float(wait or 0.0), _INBOX_WAIT_CAP_S))
    while True:
        item = await asyncio.to_thread(STATE.inbox_store.get, item_id)
        if item is None:
            raise NotFoundError(f"No inbox item {item_id}.")
        if item.get("reply_text") or time.monotonic() >= deadline:
            return {"item": _inbox_row(item)}
        await asyncio.sleep(0.5)


async def _operator_inbox_deliver(item_id: int) -> dict:
    """Mark an inbox item handled — it does NOT start a turn or run the item.

    Despite the ``deliver`` name this only sets ``delivered_at`` (``mark_delivered``), which
    takes the item out of the pending queue so ``check_inbox`` and the idle retry-when-free
    path skip it. The Work view's Dismiss calls this to clear a page without acting on it.
    """
    import asyncio

    if STATE.inbox_store is None:
        raise RuntimeError("inbox not loaded; finish setup first")
    # mark_delivered() is sync sqlite — offload it off the loop (#875).
    delivered = await asyncio.to_thread(STATE.inbox_store.mark_delivered, [item_id])
    return {"ok": True, "delivered": delivered}


def _operator_chat_commands() -> dict:
    """Slash commands the chat understands — drives the composer autocomplete.

    The workflow/subagent/skill/plugin-command inventory + precedence comes from
    the SAME resolver the chat dispatcher uses (``server.chat.resolve_slash_commands``),
    so the palette can't drift from what actually runs. ``/goal`` (a core
    server-handled control command) is surfaced here; ``/issue`` is now owned by the
    github plugin and arrives via the resolver as a ``plugin_command``."""
    from graph.slash_commands import resolve_slash_commands

    commands = []
    if STATE.goal_controller is not None:
        commands.append(
            {
                "name": "goal",
                "kind": "control",
                "description": "Set, check, or clear a self-driving goal for this chat session.",
                "usage": "/goal <condition>   ·   /goal  (status)   ·   /goal clear",
            }
        )
    # /lifecycle (ADR 0074) — read-only listing of the system lifecycle events + their
    # configured reactions and registered plugin hooks (a core control command, like /goal).
    commands.append(
        {
            "name": "lifecycle",
            "kind": "control",
            "description": "List the system lifecycle events and their configured reactions + plugin hooks.",
            "usage": "/lifecycle",
        }
    )
    # /directives (ADR 0127 D6) — this chat's ledger of operator directives and approvals;
    # `/directives revoke <id>` withdraws one as the operator. Reserved like /goal.
    commands.append(
        {
            "name": "directives",
            "kind": "control",
            "description": "List the standing directives and approvals the agent recorded in this chat.",
            "usage": "/directives   ·   /directives revoke <id> [reason]",
        }
    )
    commands.extend(resolve_slash_commands())
    return {"commands": commands}


async def _operator_missing_folder_action(body: dict):
    """Repair one work-folder entry through the host's serialized config writer."""
    import asyncio
    from pathlib import Path

    from fastapi import HTTPException

    from graph.plugins.host import HOST

    name, raw_path = body.get("name"), body.get("path")
    action = body.get("action")
    if not isinstance(name, str) or not isinstance(raw_path, str) or not raw_path.strip():
        raise HTTPException(400, "name and path are required")
    if action not in ("remove", "relocate"):
        raise HTTPException(400, "action must be remove or relocate")

    def path_key(raw):
        return os.path.normcase(str(Path(str(raw)).expanduser().resolve()))

    old_path = path_key(raw_path)
    new_path = None
    if action == "relocate":
        raw_new = body.get("new_path")
        if not isinstance(raw_new, str) or not raw_new.strip():
            raise HTTPException(400, "new_path is required")
        candidate = Path(raw_new.strip()).expanduser()
        if not candidate.is_absolute() or not candidate.is_dir():
            raise HTTPException(400, "new path must be an absolute, existing folder")
        new_path = str(candidate.resolve())

    result = {"ok": True, "board_projects": []}

    def updates(current):
        explicit = list(getattr(current, "filesystem_projects", []) or [])
        registry = list(getattr(current, "projects", []) or [])

        def same_path(entry):
            return isinstance(entry, dict) and entry.get("path") and path_key(entry["path"]) == old_path

        def matches(entry):
            return same_path(entry) and str(entry.get("name") or "").strip() == name

        source = explicit or registry
        if not any(matches(entry) for entry in source):
            raise HTTPException(409, "Work folder changed or was removed; refresh and try again")
        if new_path is not None and not Path(new_path).is_dir():
            raise HTTPException(400, "new path no longer exists")
        result["board_projects"] = [str(e.get("name") or "") for e in registry if same_path(e)]
        if action == "remove":
            remaining = [e for e in explicit if not matches(e)]
            # Keep board identity/path, but opt it out of the filesystem projection.
            # Empty explicit roots fall back to the registry. When removing the last
            # one, suppress ALL previously shadowed grants so removal cannot widen
            # the fence to unrelated board projects.
            clear_projection = bool(explicit) and not remaining
            changed_registry = [
                {**e, "fs": False} if clear_projection or same_path(e) else e for e in registry
            ]
            patch = {"filesystem": {"projects": remaining}}
            if changed_registry != registry:
                patch["projects"] = changed_registry
            return patch
        if explicit:
            return {"filesystem": {"projects": [
                {**e, "path": new_path} if matches(e) else e for e in explicit
            ]}}
        result["board_projects"] = [str(e.get("name") or "") for e in registry if same_path(e) and not matches(e)]
        return {"projects": [{**e, "path": new_path} if matches(e) else e for e in registry]}

    if HOST.apply_settings is None:
        raise HTTPException(503, "Config writer is unavailable")
    # The host converts callback exceptions to its (ok, messages) contract.
    # Retain validation status codes even when a conflict is found under the lock.
    validation_errors: list[HTTPException] = []

    def under_lock(current):
        try:
            return updates(current)
        except HTTPException as exc:
            validation_errors.append(exc)
            raise

    ok, messages = await asyncio.to_thread(HOST.apply_settings, under_lock)
    if validation_errors:
        raise validation_errors[0]
    if not ok:
        raise HTTPException(500, "; ".join(messages) or "Config reload failed")
    return result
