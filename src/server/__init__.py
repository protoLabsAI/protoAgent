"""protoAgent — FastAPI server wrapping a LangGraph agent with A2A.

This is the main entry point. It:

1. Initializes LangGraph (``graph/agent.py``) + the LiteLLM gateway
   connection via ``graph/llm.py``.
2. Mounts the full A2A 1.0 surface (``a2a-sdk`` ``DefaultRequestHandler`` +
   ``executor.ProtoAgentExecutor``, conventions via ``protolabs_a2a``)
   — JSON-RPC on ``POST /a2a``, SSE streaming, push notifications,
   ``tasks/*`` CRUD, agent card at ``/.well-known/agent-card.json``.
3. Mounts an OpenAI-compatible chat-completions endpoint so the agent
   can be registered as a model in the LiteLLM gateway / OpenWebUI.
4. Mounts the React operator console (the ``/app`` SPA + its ``/_ds`` kit).
5. Exposes a Prometheus ``/metrics`` endpoint when the ``metrics``
   module is active.

### Forking checklist

- Change the agent identity in ``_build_agent_card_proto`` /
  ``protolabs_a2a.build_agent_card`` (name, description, skills, extensions).
- Drop ``SOUL.md`` in the workspace to override the default agent prompt.
- Add your real tools to ``tools/lg_tools.py`` and wire them into
  ``graph/subagents/config.py`` if you want specialized delegation.
- Set the ``<AGENT>_API_KEY`` env var name below to match your agent's
  auth naming convention.
"""

# Both CLI entrypoints (including the frozen sidecar) load this package first.
# Snapshot the running build before runtime imports or any tool requests.
from infra import build_info as _build_info  # noqa: F401

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import threading
import time

import httpx
from pathlib import Path
from typing import TYPE_CHECKING, Any

from events import ACTIVITY_CONTEXT, EventBus
from runtime.state import STATE, get_state
from graph.output_format import extract_output

if TYPE_CHECKING:
    import uvicorn

    from scheduler.interface import SchedulerBackend

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
# Root-level log config. Python's default is WARNING, which silently filters
# every `logger.info(...)` call — including "webhook delivered" lines from
# the A2A push sender, making the A2A/webhook path invisible in docker logs.
# LOG_LEVEL tunes verbosity; LOG_FORMAT=json swaps the human format for JSON
# lines an aggregator can parse without a grok pattern (both keep the historic
# stderr stream). See observability/logging_config.py.
from observability.logging_config import configure_logging

configure_logging()
log = logging.getLogger("protoagent.server")


# ---------------------------------------------------------------------------
# Agent setup
# ---------------------------------------------------------------------------

_event_bus = EventBus(ring=512)  # Server→client SSE push channel (ADR 0003). Process-
# lifetime singleton; producers publish, /api/events streams to connected consoles.
# ring=512 (was the 128 default, #2692): one shared replay ring across every retained
# topic on the instance — turn.usage, background.*, activity.*, goal.*, etc. — so a busy
# instance running several sessions concurrently can evict a background.completed a
# reconnecting client still needs before it gets replayed. A larger ring buys more
# headroom without touching the ring's shape; retain=False on the chattiest live-only
# topics (chat.progress, background.progress) is the other half of that fix.


def _bundle_root() -> Path:
    """Shared read-only asset root for source, wheel and frozen installs."""
    from infra.paths import app_root

    return app_root()


def _ensure_ca_bundle_env() -> None:
    """Point native TLS clients at the bundled CA certificates when frozen.

    In a PyInstaller onefile build (the desktop sidecar) the OS trust-store
    discovery a native TLS client relies on doesn't resolve — so ``ddgs`` (the
    ``web_search`` backend, which verifies over OpenSSL via ``primp``) fails with
    ``CERTIFICATE_VERIFY_FAILED``, even though ``httpx`` calls work (httpx loads
    ``certifi.where()`` directly). Export ``SSL_CERT_FILE`` / ``REQUESTS_CA_BUNDLE`` /
    ``CURL_CA_BUNDLE`` to the bundled ``certifi`` bundle so OpenSSL-backed clients
    verify against it.

    Frozen-only, ``setdefault`` so an operator's explicit override always wins, and a
    no-op in a source checkout (system discovery already works there). Must run before
    the first outbound TLS request."""
    if not getattr(sys, "frozen", False):
        return
    try:
        import certifi

        ca = certifi.where()
    except Exception:  # noqa: BLE001 — a missing/broken certifi must never block boot
        return
    if not ca or not os.path.exists(ca):
        return
    for var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        os.environ.setdefault(var, ca)


def _ensure_os_trust_store() -> None:
    """Let httpx (and urllib3/requests, if either is in play) trust what the OS
    trusts, not just the bundled ``certifi`` root list.

    httpx's default verification never discovers the OS trust store: it checks
    ``SSL_CERT_FILE``, then falls back to
    ``ssl.create_default_context(cafile=certifi.where())`` — either way, a
    private/enterprise CA an operator installed in the OS trust store (Windows
    cert store, macOS Keychain, a Linux distro bundle) is invisible to it even
    though the OS's own HTTP clients (Chrome, PowerShell) trust it fine. That broke
    A2A delegate calls to a peer behind an internal CA or TLS-terminating proxy
    (#2643) — hit hardest on the packaged Windows desktop, since Windows has no
    OpenSSL-readable system bundle for Python to fall back on.

    ``truststore.inject_into_ssl()`` replaces ``ssl.SSLContext`` process-wide with
    one that verifies through the native OS trust APIs (SChannel / Security.framework
    / OpenSSL's default paths) instead of whatever ``cafile`` was passed in — so
    every existing httpx client (delegate probe, delegate dispatch, the fleet proxy,
    push-notification delivery) picks this up identically with no per-call-site
    change, and a chain the OS itself doesn't trust still fails closed. Not
    frozen-gated: the certifi-only gap is in httpx itself, present in a source
    checkout too. Must run before the first outbound TLS request.

    Side effect worth knowing: on Windows/macOS this also supersedes
    ``_ensure_ca_bundle_env()``'s ``SSL_CERT_FILE`` for httpx/ssl clients
    specifically — SChannel/Security.framework verify through the OS store
    regardless of what ``cafile`` was loaded, so an operator's env-var CA override
    stops influencing them there (install the CA in the OS store instead — see
    ``docs/guides/delegates.md``). It keeps working on Linux, where truststore's
    own backend reads that same variable. ``ddgs``/``primp`` (a native, non-``ssl``-
    module client) is unaffected either way — it never goes through this patch."""
    try:
        import truststore

        truststore.inject_into_ssl()
    except Exception:  # noqa: BLE001 — a missing/broken truststore must never block boot
        log.warning("could not enable OS trust-store TLS verification", exc_info=True)


def _resolve_operator_project_root() -> str:
    """The operator console's default project root (+ its always-allowed dir).

    In a source checkout this is the repo root (``__file__``'s dir). But in a
    PyInstaller-frozen sidecar (the desktop app) ``__file__`` lives inside the
    ephemeral ``_MEIxxxx`` onefile extraction dir — which doesn't persist and
    isn't a real workspace, so the console's project-scoped APIs (notes/tasks)
    fail with "project_path does not exist". Resolve a stable, writable dir
    instead: an explicit ``PROTOAGENT_PROJECT_DIR`` wins; else (when frozen) the
    per-user app dir the desktop already provides via ``PROTOAGENT_HOME``,
    else the home dir."""
    env = os.environ.get("PROTOAGENT_PROJECT_DIR")
    if env:
        return str(Path(env).expanduser().resolve())
    # Operator-chosen project dir from config (setup wizard / Settings). Only
    # honored when it actually exists — a configured-but-missing path would break
    # every tasks/notes call, so fall through to the safe default instead.
    cfg_obj = getattr(STATE, "graph_config", None)
    configured = str(getattr(cfg_obj, "operator_project_dir", "") or "").strip() if cfg_obj else ""
    if configured:
        chosen = Path(configured).expanduser()
        if chosen.is_dir():
            return str(chosen.resolve())
    if getattr(sys, "frozen", False):
        cfg = os.environ.get("PROTOAGENT_HOME")
        base = Path(cfg) if cfg else Path.home()
        return str(base.expanduser().resolve())
    return str(_bundle_root())


def _install_parent_death_watchdog() -> None:
    """Exit if the launcher process (``PROTOAGENT_PARENT_PID``) goes away.

    Set by the desktop's Tauri shell (apps/desktop/src-tauri/src/sidecar.rs) when it
    spawns this server as a sidecar. A PyInstaller onefile runs as a bootloader
    + re-exec'd child, so the shell killing the tracked bootloader on exit can
    leave this process orphaned and holding its port. Polling the launcher PID
    and exiting when it dies reaps the whole tree regardless of how the shell
    went away (clean quit, crash, or SIGKILL). No-op when the env isn't set
    (normal standalone / container runs)."""
    ppid_s = os.environ.get("PROTOAGENT_PARENT_PID")
    if not ppid_s:
        return
    try:
        ppid = int(ppid_s)
    except ValueError:
        return

    import threading

    from infra.paths import pid_alive

    def _watch() -> None:
        # pid_alive, NOT os.kill(ppid, 0): on Windows signal 0 is CTRL_C_EVENT, which
        # fails with OSError against a GUI launcher — the old probe read the healthy
        # desktop shell as "gone" and self-killed the sidecar ~2s after every Windows
        # boot (#1678). (It also misread POSIX PermissionError — exists — as dead.)
        while True:
            time.sleep(2)
            try:
                if not pid_alive(ppid):
                    log.info("[watchdog] launcher pid %d gone — exiting sidecar", ppid)
                    # os._exit skips the lifespan teardown AND atexit, so this is the
                    # only chance to take down the trees this process owns (#3428).
                    # Fleet members inherit PROTOAGENT_PARENT_PID, so on a desktop
                    # quit every member exits down this same path.
                    from infra.proc import reap_tracked_trees

                    reap_tracked_trees()
                    os._exit(0)
            except Exception:  # noqa: BLE001 — never let the watchdog crash the server
                return

    threading.Thread(target=_watch, daemon=True, name="parent-death-watchdog").start()


#: How often a running process re-sweeps for trees left by a dead owner (#3463).
ORPHAN_SWEEP_INTERVAL_S = 600.0
_ORPHAN_SWEEP_TASK: "asyncio.Task | None" = None
# Fleet boot (reconcile + autostart + app.loaded) runs beside the server rather than in
# front of it; shutdown sets the event so a half-done roster launches nothing more.
_FLEET_BOOT_TASK: "asyncio.Task | None" = None
_FLEET_BOOT_STOP = threading.Event()


async def _sweep_orphaned_trees_once() -> int:
    """One orphaned-tree sweep (#3463), off the loop — it shells out to `ps` and waits a
    grace before SIGKILL. Logs what it reaped; never raises. Returns the count."""
    try:
        from infra.proc import sweep_orphaned_trees

        reaped = await asyncio.to_thread(sweep_orphaned_trees)
    except Exception:  # noqa: BLE001 — housekeeping must never take a caller down
        log.exception("[lifecycle] orphaned-tree sweep failed")
        return 0
    if reaped:
        log.warning("[lifecycle] reaped %d orphaned process tree(s) a dead owner left running", reaped)
    return reaped


async def _sweep_orphaned_trees_forever(interval: float = ORPHAN_SWEEP_INTERVAL_S) -> None:
    """Re-run the orphaned-tree sweep every ``interval`` seconds for the life of the
    process (#3463): the boot sweep only reaches owners that died before this process
    started. A failing tick is logged and the next one still runs."""
    while True:
        await asyncio.sleep(interval)
        await _sweep_orphaned_trees_once()


def _trusted_proxies(graph_config: Any) -> list[str]:
    """``network.trusted_proxies`` plus loopback, recorded for the claim throttle and returned
    for uvicorn's ``forwarded_allow_ips`` (ADR 0121 D3). Loopback stays trusted because it was
    uvicorn's default, and a same-machine proxy (tailscale serve, cloudflared) relies on it."""
    from security import claim_throttle

    configured = getattr(graph_config, "network_trusted_proxies", None) or []
    claim_throttle.set_trusted_proxies(configured)
    return claim_throttle.trusted_proxies()


def _public_console_gate(graph_config: Any) -> None:
    """Refuse to start with ``network.public_console_url`` set on an OPEN instance (no bearer,
    no X-API-Key), else record the origin (ADR 0121 D2). Deliberately blind to
    ``PROTOAGENT_ALLOW_OPEN``: that opt-in means "a network boundary fences this port", and a
    public URL is the opposite. Runs after ``auth.install`` so ``open_mode`` is the guard's own
    answer."""
    from a2a_impl import auth as _auth
    from security import public_console

    url = str(getattr(graph_config, "public_console_url", "") or "") if graph_config is not None else ""
    refusal = public_console.open_mode_refusal(url, open_mode=_auth.open_mode())
    if refusal:
        log.error("%s", refusal)
        raise SystemExit(2)
    public_console.set_public_console_url(url)
    if public_console.public_origin():
        log.warning(
            "[security] the console is declared public at %s (network.public_console_url): anyone "
            "who can reach that hostname reaches the sign-in. Put Cloudflare Access (or another "
            "identity-aware proxy) in front of it.",
            public_console.public_origin(),
        )


def _ready_line(host: str | None, port: int, ui: str) -> str:
    """The one prominent stdout line printed once the server is listening (#4567):
    the URL a new user should open. ``0.0.0.0``/``::`` (and an unset host) are
    bind-only wildcards nothing can browse to — show loopback instead. The console
    tier adds the ``/app`` console path; ``--ui none`` has no web console, so point
    at the API root."""
    display = host or ""
    if display in ("0.0.0.0", "::", ""):
        display = "127.0.0.1"
    base = f"http://{display}:{port}"
    if ui == "none":
        return f"API ready → {base}"
    return f"Console ready → {base}/app"


def build_uvicorn_server(config: "uvicorn.Config", ready_line: str | None = None) -> "uvicorn.Server":
    """The ``uvicorn.Server`` this process runs, with two changes: an exit signal
    starts tearing down the process trees this process owns (#3428) BEFORE the
    graceful drain, instead of leaving them to the lifespan teardown; and once
    startup completes (the server is actually listening) it prints ``ready_line``
    once per boot (#4567) so a new user sees which URL to open.

    The teardown ordering is the #3428 fix. The hub SIGKILLs a member 3s after
    SIGTERM, and the drain alone can take ``timeout_graceful_shutdown`` (5s), so
    the member's lifespan teardown — the only thing that closed its
    shell/ACP/execute_code trees — was pre-empted, and those trees survived at
    ppid=1. Tearing down at receipt makes them independent of the drain: SIGTERM
    now, SIGKILL after ``infra.proc.TEARDOWN_GRACE`` (inside the hub's 3s),
    whatever the drain does.
    """
    import uvicorn

    from infra.proc import begin_tree_teardown

    class _TreeReapingServer(uvicorn.Server):
        _printed_ready = False

        def handle_exit(self, sig: int, frame: Any) -> None:
            # Before super(): the state change it makes is what starts the drain.
            # begin_tree_teardown never raises and never blocks.
            begin_tree_teardown()
            super().handle_exit(sig, frame)

        async def startup(self, sockets: Any = None) -> None:
            await super().startup(sockets=sockets)
            # `started` is only set once uvicorn has the socket(s); a bind failure
            # returns here without it. Guard `_printed_ready` so a re-entrant
            # startup (not config reload — that never re-runs this) prints once.
            if ready_line and self.started and not self._printed_ready:
                self._printed_ready = True
                print(ready_line, flush=True)

    return _TreeReapingServer(config)


_PRESENCE_ID_MAX = 200


def _parse_presence_report(body: Any) -> tuple[str, str, bool, float] | None:
    """Validate a ``POST /api/chat/presence`` body; None when it is malformed."""
    import math

    if not isinstance(body, dict):
        return None
    console_id, session = body.get("console_id"), body.get("session")
    for value in (console_id, session):
        if not isinstance(value, str) or not value or len(value) > _PRESENCE_ID_MAX:
            return None
    present, age = body.get("present"), body.get("input_age_s")
    if not isinstance(present, bool):
        return None
    if isinstance(age, bool) or not isinstance(age, (int, float)):
        return None
    try:
        age = float(age)
    except OverflowError:
        return None
    if not math.isfinite(age) or age < 0:
        return None
    return console_id, session, present, age


def _register_chat_presence_route(fastapi_app: Any) -> None:
    """Mount ``POST /api/chat/presence`` (#5669): a console reports whether the operator is
    actively at a chat. Under ``/api/`` so the bearer middleware gates it like every
    operator route. 400 on a malformed body, 204 once stored."""
    from fastapi import Request
    from fastapi.responses import JSONResponse, Response

    from graph import operator_presence

    @fastapi_app.post("/api/chat/presence", include_in_schema=False)
    async def _chat_presence(request: Request):
        try:
            body = await request.json()
        except Exception:
            body = None
        report = _parse_presence_report(body)
        if report is None:
            return JSONResponse({"error": "invalid presence report"}, status_code=400)
        operator_presence.record(*report)
        return Response(status_code=204)


# Chat backend (ADR 0023 phase 2) — the turn loop, tool/interrupt shaping, and
# slash-command parsing/execution live in server/chat.py. Re-exported here so
# server.<symbol> keeps resolving for the OpenAI-compat + A2A wiring in _main and
# for the test suite. chat.py imports nothing from this module, so no cycle.
from server.chat import (  # noqa: E402,F401 — re-export of the extracted chat backend
    _TOOL_PREVIEW_CHARS,
    _chat_langgraph,
    _chat_langgraph_stream,
    _coerce_tool_output,
    _coerce_tool_value,
    _interrupt_payload,
    _parse_skill_command,
    _parse_slash_command,
    _parse_subagent_command,
    _parse_workflow_command,
    _parse_workflow_inputs,
    _run_parsed_subagent,
    _run_parsed_workflow,
    _run_turn_stream,
    _setup_required_message,
    _skill_directive,
    acp_sessions_snapshot,
    attendance_stream,
    chat,
    finish_live_server_turn,
    is_autonomous_origin,
    is_session_attended,
    live_server_turn_control,
    mark_session_attended,
    release_session_attended,
    register_live_server_turn,
    submit_server_turn_interjection,
)


# ---------------------------------------------------------------------------
# Agent card — EDIT THIS when forking
# ---------------------------------------------------------------------------

AGENT_NAME_ENV = os.environ.get("AGENT_NAME", "protoagent")


def agent_name() -> str:
    """Resolve the active agent name.

    Preference order: wizard-set ``identity.name`` in YAML (when loaded
    and non-placeholder) → ``AGENT_NAME`` env var → ``"protoagent"``.
    The agent card, OpenAI-compat model id, and chat header all call
    this so a wizard rename propagates without a restart. The
    Prometheus metric prefix and ``<AGENT>_API_KEY`` env name are
    set at boot and still require a restart (see docs).
    """
    if STATE.graph_config and STATE.graph_config.identity_name and STATE.graph_config.identity_name != "protoagent":
        return STATE.graph_config.identity_name
    return AGENT_NAME_ENV


# A2A surface (ADR 0023 phase 2) — card building, skill declarations, per-turn
# telemetry, and the executor terminal hook live in ``server/a2a.py``. They're
# re-exported here so ``server.<symbol>`` keeps resolving for ``_main``'s a2a-sdk
# wiring below and for the test suite. ``a2a.py`` imports ``agent_name`` /
# ``_event_bus`` / ``_bundle_root`` from this module — all defined above, so this
# import is not a cycle.
from server.a2a import (  # noqa: E402,F401 — re-export of the extracted A2A surface
    settle_plugin_form_task,
    _SKILL_SPECS,
    _a2a_card_url,
    _a2a_progress,
    _a2a_terminal,
    _agent_skills,
    _bearer_configured,
    _build_agent_card_proto,
    agent_card_routes,
    assert_routable_card_url,
    register_card_consumer,
    _package_version,
    _record_a2a_telemetry,
    structured_skill_schema,
)

# Agent init / builders / reload / settings (ADR 0023 phase 2) live in
# server/agent_init.py. Re-exported here so server.<symbol> keeps resolving for
# _main's wiring below and the test suite. agent_init.py imports agent_name /
# AGENT_NAME_ENV / _event_bus / _bundle_root from this module — all defined above
# this line — so the import is not a cycle.
from server.agent_init import (  # noqa: E402,F401 — re-export of the extracted agent-init backend
    _apply_settings_changes,
    _build_activity_log,
    _build_checkpointer,
    _build_inbox_store,
    _build_knowledge_store,
    _build_mcp,
    _build_plugins,
    _build_scheduler,
    _build_skills_index,
    _build_telemetry_store,
    _init_langgraph_agent,
    _register_plugin_subagents,
    _reload_langgraph_agent,
    _resolve_checkpoint_db,
    _resolve_skills_db,
    _run_on_server_loop,
    _start_inbox_now_recovery_once,
    _start_scheduler_async,
    _stop_scheduler_async,
    _sync_autostart_with_config,
)

# The background maintenance loops + _retire_thread live in server/maintenance_loops.py
# (#3807); imported from their home for the lifespan's create_task wiring below.
from server.maintenance_loops import (  # noqa: E402,F401 — re-export of the extracted maintenance loops
    _a2a_reaper_loop,
    _checkpoint_prune_loop,
    _directive_link_sweep_loop,
    _fleet_health_loop,
    _start_forget_sweep_once,
    _memory_guard_loop,
    _plugin_autoupdate_loop,
    _retire_thread,
    _secrets_refresh_loop,
    _start_push_delivery,
    _stop_push_delivery,
    _task_link_sweep_loop,
    _task_stall_loop,
    _watch_loop,
)

# Plugin router mounting, the plugin host and surface reconcile live in
# server/plugin_wiring.py (#3821); imported from their home for _main's wiring below.
from server.plugin_wiring import (  # noqa: E402,F401 — re-export of the extracted plugin wiring
    _mount_plugin_routers,
    _plugin_agent_invoke,
    _populate_plugin_host,
    _reload_plugin_surfaces,
)


def _a2a_executor(**providers):
    """The A2A executor as ``_main`` mounts it — the ONE place its wiring lives, so a test
    can hold it to the contract. Besides the providers ``_main`` supplies, it always gets
    ``server_fired_origin``: without it a scheduler/watch/background-resume turn's machine
    prompt is stored in the durable transcript as though the operator had typed it
    (ADR 0104)."""
    from a2a_impl.executor import ProtoAgentExecutor

    return ProtoAgentExecutor(_chat_langgraph_stream, server_fired_origin=is_autonomous_origin, **providers)


# ---------------------------------------------------------------------------
# Main — FastAPI + React console + A2A + OpenAI-compat + Prometheus
# ---------------------------------------------------------------------------


def build_serve_parser() -> argparse.ArgumentParser:
    """The ``protoagent serve`` argument parser (also used by the bare server
    boot). Help is written for someone running protoAgent for the first time, not
    for maintainers — no issue numbers, ADR references, or the legacy launch form.

    ``--config`` and ``--headless`` are hidden (``SUPPRESS``) but kept with their
    exact behaviour and error messages: ``--config`` still fails loudly (it never
    loaded the given file) and ``--headless``/``--ui full`` still resolve to the
    console tier downstream."""
    parser = argparse.ArgumentParser(
        prog="protoagent serve",
        description="Run protoAgent in the foreground and serve the console.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=7870,
        help="Port to listen on (default 7870). Pick another if 7870 is already in use, e.g. by another protoAgent.",
    )
    # Bind host. Defaults to loopback so a local/desktop run is NOT exposed on
    # all interfaces (prod-readiness: the console + operator API are otherwise
    # reachable by anything that can reach the port). Containers set
    # PROTOAGENT_HOST=0.0.0.0 (entrypoint / deploy manifests) because their
    # boundary is the network policy + published port, not the in-container bind.
    # Default None ⇒ resolve from the Host-layer cascade after config load (ADR 0047
    # D8 network.bind, which folds in the PROTOAGENT_HOST env fallback); an explicit
    # --host always wins.
    parser.add_argument(
        "--host",
        type=str,
        default=None,
        help="Address to bind (default: this machine only).",
    )
    # Hidden: --config never actually loaded the given file (it silently used the
    # default instance's config), so it stays only to fail loudly below instead of
    # argparse's generic "unrecognized arguments". Use PROTOAGENT_HOME / an isolated
    # instance for a real alternate config.
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--ui",
        choices=["console", "none", "full"],
        default=os.environ.get("PROTOAGENT_UI", "").lower() or None,
        help="console (default) or none (API only, no web console).",
    )
    # Hidden: deprecated alias for --ui console (NOT --ui none, despite the name —
    # it predates the tiers and meant "no Gradio, keep the React console"). Kept as
    # a back-compatible alias; it resolves to the console tier downstream.
    parser.add_argument(
        "--headless",
        action="store_true",
        default=os.environ.get("PROTOAGENT_HEADLESS", "").lower() in ("1", "true", "yes"),
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Validate the saved config and mark setup complete, then exit.",
    )
    return parser


def _main():
    # Frozen sidecar TLS: point native clients (primp → ddgs → web_search) at the
    # bundled certifi CA bundle before any outbound request, else DuckDuckGo search
    # fails CERTIFICATE_VERIFY_FAILED in the desktop app. No-op in a source checkout.
    _ensure_ca_bundle_env()
    # httpx TLS: verify through the OS trust store too, not just certifi — else an
    # operator-trusted private CA (A2A delegate behind an internal PKI, #2643) fails
    # closed even though the OS's own clients trust it.
    _ensure_os_trust_store()

    # Management + lifecycle subcommands (ADR 0075 D1) — `plugin` / `workspace` /
    # `skills` / `fleet` / `config` (act on disk/DBs and exit) plus `up`/`down`/
    # `status`. Routed through the SINGLE shared dispatcher so `python -m server
    # <sub>` and the `protoagent` command can never drift; `dispatch` returns an exit
    # code when it handled the args, or None to fall through to the server boot below
    # (a bare invocation / server flags). The `protoagent` front door adds `--help`
    # discoverability, `serve`, and `setup` on top of this same dispatcher.
    from server.cli import dispatch, ensure_console_encoding

    ensure_console_encoding()  # a cp1252 Windows console must not crash a CLI print
    _sub_code = dispatch(sys.argv[1:])
    if _sub_code is not None:
        raise SystemExit(_sub_code)

    # Frozen-binary entrypoint for a plugin's managed MCP server (ADR 0019): the
    # bundled desktop app has no `python` on PATH, so a plugin's managed-server
    # factory re-invokes this binary with `--mcp-plugin <id>` instead of `-m
    # <module>`. We import that plugin's module and call its `mcp_main()`. Handle
    # it before argparse/server startup. (The Google plugin is the first user.)
    if "--mcp-plugin" in sys.argv:
        i = sys.argv.index("--mcp-plugin")
        plugin_id = sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
        from graph.plugins.loader import run_plugin_mcp_main

        run_plugin_mcp_main(plugin_id)
        return

    parser = build_serve_parser()
    args = parser.parse_args()
    if args.config is not None:
        # #2647: fail loudly instead of silently ignoring it — see the --config
        # help text above and ADR 0065 for why this isn't implemented instead.
        parser.error(
            "--config was removed: it never actually loaded the given file — every "
            "startup silently used the default instance's config regardless. Use "
            "PROTOAGENT_HOME=<dir> python -m server ... to run against an isolated "
            "instance's config, secrets, and data stores instead."
        )
    STATE.active_port = args.port
    # Tell the members this hub spawns where it is (#5614): they inherit the environment,
    # and hand their notices to the hub that owns the operator's devices. A member leaves
    # the value its own hub gave it alone.
    from graph.fleet import notice_relay
    from graph.workspaces import manager as _workspaces

    if not _workspaces.is_workspace_member():
        os.environ[notice_relay.HUB_URL_ENV] = notice_relay.loopback_hub_url(args.port)

    # Resolve the UI tier: explicit --ui/PROTOAGENT_UI wins; else the deprecated
    # --headless/PROTOAGENT_HEADLESS maps to 'console'; else default 'console' (the
    # React console — the old 'full' Gradio default was removed).
    # 'console', not 'none', is deliberate (#3973): before ADR 0010 `--headless` meant
    # "skip Gradio, still serve the React console" (it was the desktop sidecar's flag),
    # and the ADR kept it as a back-compatible alias for exactly that. Remapping it to
    # 'none' would silently drop the console for any old launcher/script still passing
    # it. Callers wanting no UI use --ui none / PROTOAGENT_UI=none.
    if args.ui:
        ui = args.ui
    elif args.headless:
        ui = "console"
        log.warning("--headless / PROTOAGENT_HEADLESS is deprecated — use --ui console.")
    else:
        ui = "console"
    if ui == "full":  # the Gradio tier was removed; 'full' is now an alias for console.
        log.warning("--ui full / PROTOAGENT_UI=full is deprecated (the Gradio UI was removed) — using console.")
        ui = "console"
    # Mirror the FINAL resolved tier into the env: graph/config_load.py's tier-aware
    # defaults (e.g. filesystem.allow_run, #1849) read PROTOAGENT_UI directly, and
    # need this value whether it came from --ui, PROTOAGENT_UI, or --headless.
    os.environ["PROTOAGENT_UI"] = ui

    # `--setup` one-shot: complete setup headlessly and exit.
    if args.setup:
        from graph.config import LangGraphConfig
        from graph.config_io import (
            apply_seed_merge,
            config_yaml_path,
            ensure_live_config,
            ensure_live_soul,
            mark_setup_complete,
            validate_for_headless,
        )

        ensure_live_config()
        apply_seed_merge()  # #2071 — opt-in, no-op without PROTOAGENT_SEED_MERGE
        ensure_live_soul()
        cfg = LangGraphConfig.from_yaml(config_yaml_path())
        ok, reason = validate_for_headless(cfg)
        if not ok:
            print(f"setup: config invalid — {reason}", file=sys.stderr)
            raise SystemExit(2)
        mark_setup_complete()
        print("setup: complete — .setup-complete written; the graph will compile on next start.")
        raise SystemExit(0)

    # Headless setup applies when there is no wizard to finish it: the 'none'
    # tier, or an explicit opt-in env (ADR 0010).
    headless_setup = ui == "none" or os.environ.get("PROTOAGENT_HEADLESS_SETUP", "").lower() in ("1", "true", "yes")

    # Initialize observability
    from observability import metrics

    metrics.init()
    # tracing.init() and trace_export.init() both run later (after config loads) so
    # they can honor their config toggles — tracing.{enabled,host,public_key,secret_key}
    # and telemetry.fleet_trace_export — not just their env vars.

    _init_langgraph_agent(headless_setup=headless_setup)

    import uvicorn
    from fastapi import FastAPI, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.middleware.gzip import GZipMiddleware
    from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
    from fastapi.staticfiles import StaticFiles
    from pydantic import BaseModel as PydanticBaseModel

    from a2a_impl.hosts import CONSOLE_ORIGIN_REGEX

    fastapi_app = FastAPI(title=f"{agent_name()} — protoAgent")
    STATE.fastapi_app = fastapi_app  # reload hot-mounts newly-enabled plugin routes onto it
    fastapi_app.add_middleware(
        CORSMiddleware,
        # One definition, shared with the open-mode cross-site gate (a2a_impl.hosts, #3668).
        allow_origin_regex=CONSOLE_ORIGIN_REGEX,
        allow_methods=["*"],
        allow_headers=["*"],
        # The desktop webview is cross-origin. Without explicit exposure, fetch() can see
        # neither the reviewed digest nor the server-selected attachment name.
        expose_headers=["Content-Disposition", "X-Snapshot-Definition-SHA256", "X-Snapshot-Review"],
        allow_credentials=True,
    )
    # gzip every text/JSON response — the console's own JS bundle is ~1 MB and was
    # shipping uncompressed (gzips ~79%); assets are cached immutable but STILL
    # recompressed per request, so keep compresslevel at the web-standard 6 (level 9
    # buys ~1% for materially more CPU). SSE is the one thing that must NOT be buffered:
    # Starlette's GZipMiddleware excludes `text/event-stream` by default
    # (DEFAULT_EXCLUDED_CONTENT_TYPES) and skips already-`content-encoding`'d bodies, so
    # the chat stream, the event bus, A2A message/stream (sse-starlette), and the fleet
    # proxy's forwarded SSE all pass through untouched. minimum_size skips tiny JSON
    # where gzip framing would cost more than it saves. See issue #2005.
    fastapi_app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

    # --- React operator-console API ----------------------------------------
    # Console handler bodies live in operator_api/console_handlers.py (ADR 0023
    # phase 3); imported here as `_console` and wired into register_operator_routes
    # below. The register_*_routes registrars mount the rest of the console API.
    from operator_api import console_handlers as _console
    from operator_api.chat_routes import register_chat_routes
    from operator_api.config_routes import register_config_routes
    from operator_api.provider_routes import register_provider_routes
    from operator_api.knowledge_routes import register_knowledge_routes
    from operator_api.plugin_routes import register_plugin_routes
    from operator_api.mcp_routes import register_mcp_routes
    from operator_api.routes import register_operator_routes
    from operator_api.feedback_routes import register_feedback_routes
    from operator_api.eval_case_routes import register_eval_case_routes
    from operator_api.telemetry_routes import register_telemetry_routes
    from operator_api.trajectory_routes import register_trajectory_routes
    from operator_api.usage_routes import register_usage_routes

    # The in-process tasks store is agent-global + graph-independent, but it's
    # otherwise created in _init_langgraph_agent (which only runs once setup is
    # complete). For a fresh, unconfigured agent (first launch, before the wizard)
    # ensure it exists now — otherwise the tasks routes bind the CLI fallback
    # service that raises "project_path is required" (the agent-global adapter
    # ignores project_path). Reused by _init_langgraph_agent later.
    if STATE.tasks_store is None:
        from tasks import TaskStore

        STATE.tasks_store = TaskStore()

    # Durable change feed (ADR 0130 S1): every retained bus publish also lands in a
    # per-instance append-only log, so a client's Last-Event-ID resume survives both
    # ring eviction and a server restart, and a cursor older than retention (7d/100k)
    # gets `resync_required` instead of a silent gap. Attached before the routes and
    # producers wire up, so the first publish is already durable; the sweep at boot
    # ages out a quiet instance's backlog. A broken DB must never block boot — the
    # bus then falls back to today's ring-only live behavior.
    try:
        from events import ChangeLog
        from infra.paths import instance_paths

        _change_log = ChangeLog(instance_paths().store("events") / "change-log.db")
        _change_log.sweep()
        _event_bus.attach_change_log(_change_log)
    except Exception:  # noqa: BLE001 — live-only SSE still works without durability
        log.exception("[events] change log unavailable; SSE resume falls back to the ring")

    # Linked tasks close themselves when the linked work finishes (ADR 0129 Q1): the
    # handlers watch directive closes, scheduler settlement and the generic
    # ``task.link.closed`` contract on the bus. They read ``STATE.tasks_store`` at
    # event time, so the agent-init path that may rebuild the store stays covered.
    from tasks.autoclose import wire_task_autoclose

    wire_task_autoclose(_event_bus.subscribe_handler, lambda: STATE.tasks_store)
    # Linked directives fulfil themselves when the linked work finishes (ADR 0129
    # D4/Q2): the handlers watch task closes, scheduler settlement and the generic
    # ``task.link.closed`` contract on the bus. The ledger is resolved at event time
    # (``directive_store()``), so a graph reload that rebinds it stays covered.
    from graph.directive_autofulfil import wire_directive_autofulfil

    wire_directive_autofulfil(_event_bus.subscribe_handler)

    # Console handler bodies live in operator_api/console_handlers.py (ADR 0023
    # phase 3); _main just wires them to their routes.
    register_operator_routes(
        fastapi_app,
        runtime_status=_console._operator_runtime_status,
        subagent_list=_console._operator_subagent_list,
        tools_list=_console._operator_tools_list,
        subagent_run=_console._operator_subagent_run,
        subagent_batch=_console._operator_subagent_batch,
        tasks_store=STATE.tasks_store,
        allowed_dirs=_console._operator_allowed_dirs,
        scheduler_list=_console._operator_scheduler_list,
        scheduler_add=_console._operator_scheduler_add,
        scheduler_cancel=_console._operator_scheduler_cancel,
        scheduler_update=_console._operator_scheduler_update,
        scheduler_set_enabled=_console._operator_scheduler_set_enabled,
        scheduler_runs=_console._operator_scheduler_runs,
        goal_list=_console._operator_goals_list,
        goal_clear=_console._operator_goals_clear,
        goal_set=_console._operator_goals_set,
        goal_rearm=_console._operator_goals_rearm,
        goal_resume=_console._operator_goals_resume,
        watch_list=_console._operator_watches_list,
        watch_clear=_console._operator_watches_clear,
        watch_set=_console._operator_watches_set,
        watch_update=_console._operator_watches_update,
        verifier_catalog=_console._operator_verifier_catalog,
        chat_commands=_console._operator_chat_commands,
        form_task_settle=settle_plugin_form_task,
        events_subscribe=_event_bus.subscribe,
        events_publish=_event_bus.publish,
        activity_list=_console._operator_activity_list,
        inbox_add=_console._operator_inbox_add,
        inbox_authorized=_console._inbox_authorized,
        inbox_list=_console._operator_inbox_list,
        inbox_deliver=_console._operator_inbox_deliver,
        inbox_get=_console._operator_inbox_get,
    )

    # Wire the plugin host (agent invoke + event bus) before any surface starts.
    _populate_plugin_host()

    # Plugin-contributed routes (ADR 0018) — mounted after the core routes,
    # under each plugin's namespaced prefix (default /plugins/<id>). The same
    # helper runs on every config reload, so enabling a route-bearing plugin
    # (e.g. delegates) takes effect WITHOUT a restart (#797 fleet blocker).
    _mount_plugin_routers(STATE.plugin_routers)

    # --- Scheduler lifecycle ------------------------------------------------
    # The local scheduler needs an asyncio polling task. on_event is preferred
    # over a lifespan context manager here — the rest of the boot is sync
    # (the uvicorn serve call is the only blocking one) and FastAPI fires
    # startup/shutdown around it.
    @fastapi_app.on_event("startup")
    async def _scheduler_startup() -> None:
        # Capture the server's event loop so an offloaded reload (#497) can
        # schedule the scheduler/Discord restart back onto it from a worker
        # thread (see _run_on_server_loop).
        import asyncio

        STATE.main_loop = asyncio.get_running_loop()
        if STATE.graph_config is not None and STATE.graph_config.stay_awake:
            try:
                from infra import keep_awake

                held = keep_awake.start_serving_hold()
                log.info("[keep-awake] serving hold: %s", "held" if held else "not held")
            except Exception:
                log.exception("[keep-awake] serving hold startup failed")
        # Private pending turns a restart left behind (ADR 0131 P1h.4): reloaded BEFORE the
        # scheduler below (or any steer restart) can claim a runner. Does nothing at all
        # unless ``private_steering.enabled`` is on.
        try:
            from server.chat import recover_private_pending_turns

            await recover_private_pending_turns()
        except Exception:  # noqa: BLE001 — recovery must never block startup
            log.exception("[steer] private pending-turn recovery failed at startup")
        if STATE.scheduler is not None:
            try:
                await STATE.scheduler.start()
            except Exception:
                log.exception("[scheduler] startup failed")
        if STATE.cache_warmer is not None:
            try:
                await STATE.cache_warmer.start()
            except Exception:
                log.exception("[cache-warmer] startup failed")
        # Periodic maintenance — checkpoint pruning and/or telemetry retention.
        # Starts if either is enabled (the loop guards each step independently).
        _cfg = STATE.graph_config
        if _cfg is not None and (
            (STATE.checkpoint_path and _cfg.checkpoint_prune_interval_hours > 0)
            or getattr(_cfg, "telemetry_retention_days", 0) > 0
            or getattr(_cfg, "ledger_retention_days", 0) > 0
            or getattr(_cfg, "background_retention_days", 0) > 0
        ):
            import asyncio

            STATE.checkpoint_prune_task = asyncio.create_task(_checkpoint_prune_loop())
        else:
            # The prune loop also settles interrupted chat-delete forgets (#3957); with it
            # off, still do that once after boot so hidden rows don't stay in limbo.
            _start_forget_sweep_once()

        # Watch cadence (ADR 0067) — out-of-band verifier ticks so a met watch reacts
        # without waiting for a session turn. Started UNCONDITIONALLY: it used to ride
        # `goal_enabled` (a leftover of the deleted ADR 0030 monitor-goal loop it grew
        # out of), which meant an instance with goal mode off accepted watches on
        # `POST /api/watches` — that route has no gate — persisted them, listed them in
        # the console as `active`, and never polled a single one. The loop is cheap when
        # idle (it no-ops on an empty store), and `watches.enabled` gates only whether
        # the AGENT gets the tools, never whether stored watches are honored.
        import asyncio

        STATE.watch_task = asyncio.create_task(_watch_loop())
        STATE.fleet_health_task = asyncio.create_task(_fleet_health_loop())

        # Web Push joins the notice seam (ADR 0135 W2/D8): one core adapter plus the
        # loop that drains its delivery ledger, so notices reach enrolled devices with no
        # chat plugin installed. Hub-only (a member registers nothing) and no setting:
        # enrollment is the opt-in. Best-effort — a broken push store never blocks boot.
        try:
            _start_push_delivery()
        except Exception:
            log.exception("[push] notice adapter startup failed")

        # Memory ceiling (#3365). Started unconditionally like the loops above: it
        # idles at one attribute read a minute while the ceiling is 0 (the default),
        # so turning it on in Settings takes effect without a restart.
        STATE.memory_guard_task = asyncio.create_task(_memory_guard_loop())

        # Orphaned-WORKING A2A task reaper (#3418). Started unconditionally like the
        # loops above; it self-guards on STATE.a2a_task_engine (no-op until the durable
        # stores exist, or when A2A is off). Covers the hole between boot reconciliation
        # and the executor stall guard — a producer that vanished without either firing —
        # so a WORKING task can't leave the console spinner permanent.
        STATE.a2a_reaper_task = asyncio.create_task(_a2a_reaper_loop())

        # Task PR-link sweep (ADR 0129 Q1). Started unconditionally like the loops
        # above; idles when no open task links an unresolved PR.
        STATE.task_link_sweep_task = asyncio.create_task(_task_link_sweep_loop())
        # Task stall sweep (ADR 0129 D9). Started unconditionally like the loops above;
        # self-guards on STATE.tasks_store + STATE.inbox_store and nudges an in-progress
        # task that nothing is driving, parking it waiting after the nudge cap.
        STATE.task_stall_task = asyncio.create_task(_task_stall_loop())
        # Directive GitHub-ref sweep (ADR 0129 D4/Q2). Started unconditionally like the
        # loops above; idles when no in-force directive links an unresolved issue/PR.
        STATE.directive_link_sweep_task = asyncio.create_task(_directive_link_sweep_loop())

        # Opt-in plugin auto-update (#1720) — only sweeps plugins the operator lists
        # in ``plugins.update_policy``; the loop self-guards each pass (empty policy
        # or interval 0 ⇒ idle). Start it unconditionally so a later config reload
        # that turns it on takes effect without a restart — the idle loop just sleeps.
        if STATE.graph_config is not None:
            import asyncio

            STATE.plugin_autoupdate_task = asyncio.create_task(_plugin_autoupdate_loop())

        # External secrets-manager refresh (ADR 0080) — re-pull env vars on the
        # configured interval so rotation lands without a restart. Started
        # unconditionally for the same reason as the auto-update loop above: the
        # loop self-guards (disabled / refresh 0 ⇒ idle), so enabling it via a
        # config reload takes effect without a restart.
        if STATE.graph_config is not None:
            import asyncio

            STATE.secrets_refresh_task = asyncio.create_task(_secrets_refresh_loop())

        # (The inbound Discord gateway now starts as the discord plugin's surface,
        # below — ADR 0018/0019.)

        # Plugin-contributed surfaces (ADR 0018) — start each on the loop. `start`
        # may be sync or async and may return a handle (kept for shutdown).
        # Best-effort: a failing surface logs, never breaks boot.
        for s in STATE.plugin_surfaces:
            try:
                res = s["start"]()
                if asyncio.iscoroutine(res):
                    res = await res
                STATE.plugin_surface_handles.append(
                    {
                        "plugin_id": s.get("plugin_id"),
                        "name": s["name"],
                        "start": s.get("start"),  # a failed restart falls back to it (#3593)
                        "stop": s.get("stop"),
                        "reload": s.get("reload"),
                        "modules": s.get("modules"),  # its code generation (#5822)
                        "handle": res,
                    }
                )
                log.info("[plugins] started surface: %s", s["name"])
            except Exception:
                log.exception("[plugins] surface %s failed to start", s.get("name"))
        # The startup surface-start loop has run — a config reload may now RECONCILE
        # (hot-start newly-enabled surfaces, stop removed ones) instead of leaving them
        # until a full restart. Before this point a reload must not hot-start, or a
        # surface would start twice (here AND in reconcile). ADR 0018.
        STATE.plugin_surfaces_started = True

        from graph.notice_hold import DELIVERY

        DELIVERY.start()

        # Home entries (ADR 0135 D9) are appended under the same per-thread lock a turn
        # holds; ``graph`` cannot import it, so hand it in.
        from graph import home_entries
        from server.turn_control import _thread_lock

        home_entries.set_thread_lock(_thread_lock)

        # Priority-now inbox backlog recovery (#3351): run one bounded recovery pass
        # only after the accepted self-A2A route is mounted and startup has started
        # plugin surfaces. This owns pre-existing backlog recovery; newly posted now
        # pages still use the ingest-time path in operator_api.console_handlers.
        try:
            _start_inbox_now_recovery_once()
        except Exception:  # noqa: BLE001 — backlog recovery must never break boot
            log.exception("[inbox] now-recovery startup scheduling failed")
        # Background outcomes a restart stranded (#5053): reconciled-interrupted jobs and
        # ones whose push-resume died with the process reach their sessions now.
        try:
            from server.stores import _start_background_redelivery_once

            _start_background_redelivery_once()
            # The manager captured only pre-boot jobs. Start their drives after the
            # redelivery scan is queued, so their own terminal hooks own the push.
            if STATE.background_mgr is not None:
                STATE.background_mgr.start_recovery(STATE.interrupted_recovery, STATE.delegate_registry)
        except Exception:  # noqa: BLE001 — never break boot
            log.exception("[background] redelivery startup scheduling failed")

        # Fleet discovery (ADR 0042 §I) — advertise this agent on mDNS so siblings on the LAN can
        # find it. Best-effort; never breaks boot. Off the loop (to_thread): sync Zeroconf
        # constructed on a running event loop attaches to it, then register_service blocks that
        # same loop waiting on its own future — a guaranteed ~10s EventLoopBlocked boot stall.
        try:
            from graph.fleet import discovery

            from operator_api.pairing_routes import bind_host

            # The RESOLVED bind (what uvicorn got), so a loopback-bound instance stays quiet
            # instead of announcing a LAN address it doesn't listen on (ADR 0113 D9).
            await asyncio.to_thread(
                discovery.advertise, agent_name(), int(getattr(STATE, "active_port", 0) or 0), bind_host()
            )
            # …and kick off a one-shot BACKGROUND sweep so peers that booted alongside us are
            # cached and the first console GET /api/fleet/discover is instant (instead of only
            # finding them after a manual rescan). Fire-and-forget on the loop — discover()
            # offloads the sync zeroconf browse to a thread itself, so boot is never blocked;
            # every failure is swallowed inside, and discovered peers are only surfaced as
            # candidates (never auto-added to the fleet).
            discovery.start_boot_sweep()
        except Exception:
            log.exception("[discovery] mDNS advertise failed")

        # Co-location heartbeat (#706) — mark this process in the data root and warn
        # loudly if a live sibling already shares it (the runtime status re-checks on
        # every poll, so the console banners it too). Off the loop: the check shells
        # out to `ps` per sibling.
        try:
            from infra import paths as _paths

            _paths.register_instance(int(getattr(STATE, "active_port", 0) or 0) or None, agent_name())
            _w = await asyncio.to_thread(_paths.colocation_warning)
            if _w:
                log.warning("[instance] %s", _w)
        except Exception:
            log.exception("[instance] co-location check failed")

        # Orphaned owned trees (#3463). An owner that was SIGKILLed or crashed ran none of
        # the #3428 teardown, so its ACP / shell trees still run at ppid=1. Sweep the
        # machine's records now, and keep sweeping — a sibling can die at any time. Off
        # the loop: the sweep shells out to `ps` and waits a grace before SIGKILL.
        global _ORPHAN_SWEEP_TASK
        await _sweep_orphaned_trees_once()
        _ORPHAN_SWEEP_TASK = asyncio.create_task(_sweep_orphaned_trees_forever())

        # Fleet boot runs in the background so the hub serves the console right away.
        # Awaited here, autostart held startup until every member had bound its port: an
        # 8-member desktop hub showed nothing for about a minute after launch.
        global _FLEET_BOOT_TASK
        _FLEET_BOOT_STOP.clear()
        _FLEET_BOOT_TASK = asyncio.create_task(_fleet_boot())

    async def _fleet_boot() -> None:
        # First-boot-after-update reconcile (version-coherence P2): stamp this
        # boot's app version beside fleet.json and log the transition when it
        # changed (in-app update, DMG swap, git pull — all land here). The live
        # member-skew warning rides runtime status per poll; this records the
        # moment. Hub-scoped, off the loop (file IO + liveness probes), best-effort.
        try:
            from graph.fleet import supervisor as _sup

            await asyncio.to_thread(_sup.reconcile_on_boot)
            # Autostart roster (ADR 0072 slice): bring declared members back up after a
            # container recreate / host restart killed their detached processes. Off the
            # loop (spawns + per-member boot-watch, a few at a time), best-effort.
            await asyncio.to_thread(_sup.start_autostart_members, stop=_FLEET_BOOT_STOP)
        except Exception:
            log.exception("[fleet] boot version reconcile failed")
        if _FLEET_BOOT_STOP.is_set():
            return  # shutting down — this boot never finished

        # System lifecycle: app.loaded (ADR 0074). Boot is done — graph compiled, scheduler
        # + surfaces + fleet autostart up — so broadcast it on the bus, fire plugin
        # lifecycle hooks, and run any configured `lifecycle_hooks` reactions (opt-in; empty
        # config ⇒ just the broadcast). Fire-and-forget on the loop so a webhook/prompt
        # reaction never stalls the last step of boot; the dispatcher isolates every failure.
        try:
            import time as _time

            from graph import lifecycle as _lifecycle

            payload = {
                "ts": _time.time(),
                "agent": agent_name(),
                "port": getattr(STATE, "active_port", None),
                "previous_state": "boot",
            }
            asyncio.create_task(_lifecycle.fire("app_loaded", payload))
        except Exception:
            log.exception("[lifecycle] app.loaded emit failed")

    @fastapi_app.on_event("shutdown")
    async def _scheduler_shutdown() -> None:
        # FIRST, before anything awaits: the memory guard is the one background task
        # that can end the process outright (os._exit on a breach, #3365). Every
        # cleanup below yields to the loop — fleet members, mDNS withdrawal, surface
        # stops — so a guard left running through them could exit mid-teardown and
        # skip the rest. Shutdown is also exactly when a long-lived process sits
        # closest to its ceiling, so this is not a theoretical race. Its siblings
        # below only stop work; they can wait their turn.
        if STATE.memory_guard_task is not None:
            STATE.memory_guard_task.cancel()
        if STATE.fleet_health_task is not None:
            STATE.fleet_health_task.cancel()
            try:
                await STATE.fleet_health_task
            except asyncio.CancelledError:
                pass
        if _ORPHAN_SWEEP_TASK is not None:
            _ORPHAN_SWEEP_TASK.cancel()
        try:
            from infra import keep_awake

            keep_awake.stop_serving_hold()
        except Exception:
            log.exception("[keep-awake] serving hold shutdown failed")
        # Drop the co-location heartbeat (#706). Best-effort.
        try:
            from infra import paths as _paths

            _paths.unregister_instance()
        except Exception:  # noqa: BLE001 — shutdown teardown is best-effort
            pass
        # Spin down LOCAL fleet members so they don't outlive the host running OLD
        # code (the stale-member desync — docs/dev/version-coherence.md Axis 1).
        # Default on; opt out with PROTOAGENT_FLEET_KEEP_MEMBERS_ON_EXIT=1. Hub-only
        # (a member's scoped fleet.json is empty), bounded + off the loop, best-effort.
        # Done early so members start exiting while the hub tears down the rest.
        try:
            from graph.fleet import supervisor as _sup

            # Stop a still-running autostart BEFORE the sweep. start() checks this under
            # the fleet.json lock that shutdown_all also takes, so every member autostart
            # spawned is recorded for the sweep and none spawns after it. Cancelling the task
            # only ends its await; the worker thread still sees the stop and returns.
            _FLEET_BOOT_STOP.set()
            if _FLEET_BOOT_TASK is not None:
                _FLEET_BOOT_TASK.cancel()
            stopped = await asyncio.to_thread(_sup.shutdown_all)
            if stopped:
                log.info("[fleet] spun down %d member(s) on host exit", len(stopped))
        except Exception:  # noqa: BLE001 — member teardown is best-effort on shutdown
            log.exception("[fleet] spin-down on host exit failed")
        # Withdraw the mDNS advertisement (ADR 0042 §I). Off the loop — same deadlock as
        # advertise (zc.close() posts to and waits on the loop it's called from).
        try:
            from graph.fleet import discovery

            await asyncio.to_thread(discovery.stop_advertise)
        except Exception:  # noqa: BLE001 — mDNS withdraw is best-effort on shutdown
            pass
        # Stop plugin surfaces first (ADR 0018) — best-effort.
        for h in STATE.plugin_surface_handles:
            stop = h.get("stop")
            if not callable(stop):
                continue
            try:
                res = stop()
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                log.exception("[plugins] surface %s failed to stop", h.get("name"))
        if STATE.scheduler is not None:
            try:
                await STATE.scheduler.stop()
            except Exception:
                log.exception("[scheduler] shutdown failed")
        if STATE.cache_warmer is not None:
            try:
                await STATE.cache_warmer.stop()
            except Exception:
                log.exception("[cache-warmer] shutdown failed")
        if STATE.checkpoint_prune_task is not None:
            STATE.checkpoint_prune_task.cancel()
        if STATE.watch_task is not None:
            STATE.watch_task.cancel()
        if STATE.plugin_autoupdate_task is not None:
            STATE.plugin_autoupdate_task.cancel()
        if STATE.a2a_reaper_task is not None:
            STATE.a2a_reaper_task.cancel()
        try:
            from graph.notice_hold import DELIVERY

            DELIVERY.stop()
            await _stop_push_delivery()
        except Exception:
            log.exception("[push] notice adapter shutdown failed")
        if STATE.task_link_sweep_task is not None:
            STATE.task_link_sweep_task.cancel()
        if STATE.task_stall_task is not None:
            STATE.task_stall_task.cancel()
        if STATE.directive_link_sweep_task is not None:
            STATE.directive_link_sweep_task.cancel()
        # (memory_guard_task was cancelled at the top — it can os._exit.)
        # Close the long-lived A2A push-notification client (created below in
        # _main) so its connection pool doesn't leak on shutdown/reload — matters
        # in the desktop-sidecar restart loop. Best-effort; NameError if boot
        # never reached its construction is swallowed.
        try:
            await _a2a_push_client.aclose()
        except Exception:
            log.exception("[a2a] push client close failed")
        # Flush buffered Langfuse observations LAST (after every surface above
        # has stopped emitting) so in-flight spans survive process exit instead
        # of dying in the SDK's batch buffer. Off the loop — flush() blocks on
        # the exporter. Best-effort, like everything else in this hook.
        try:
            from observability import tracing

            # A span is exported only when it ENDS: work still running now (a coder
            # dispatch no surface cancelled, a turn mid-stream) would otherwise vanish
            # with the process, leaving its already-exported children orphaned in a
            # nameless trace. End those as interrupted first, then flush.
            ended = tracing.end_open_spans("the process shut down (restart or exit)")
            if ended:
                log.info("[tracing] ended %d open span(s) at shutdown", ended)
            await asyncio.to_thread(tracing.flush)
        except Exception:  # noqa: BLE001 — shutdown teardown is best-effort
            log.exception("[tracing] flush on shutdown failed")
        # The final sweep of owned process trees (#3428), after every owner above has
        # had its turn to close its own. Anything still tracked here is a tree whose
        # owner never got to it — and on the restart route this is the last chance
        # before os.execv replaces the image that knew about it. Off the loop: it
        # sleeps its grace when there is something to reap, and returns at once when
        # there isn't.
        try:
            from infra.proc import reap_tracked_trees

            reaped = await asyncio.to_thread(reap_tracked_trees)
            if reaped:
                log.info("[lifecycle] reaped %d owned process tree(s) on shutdown", reaped)
        except Exception:  # noqa: BLE001 — shutdown teardown is best-effort
            log.exception("[lifecycle] owned-tree sweep on shutdown failed")

    # Chat / goal / health / OpenAI-compat HTTP surface. Extracted to
    # operator_api/chat_routes.py (ADR 0023 phase 3); ``ui`` is passed in
    # because /healthz echoes the active tier.
    register_chat_routes(fastapi_app, ui)

    # Knowledge store + Playbooks (ADR 0020). Extracted to
    # operator_api/knowledge_routes.py (ADR 0023 phase 3).
    register_knowledge_routes(fastapi_app)

    # Memory inspector (ADR 0069 D7) — /api/memory/*: the session summaries
    # behind the <prior_sessions> digest + always-injected hot memory.
    from operator_api.memory_routes import register_memory_routes

    register_memory_routes(fastapi_app)

    # Agent snapshot export (ADR 0091 D1/D2) — POST /api/agent/export: this agent's
    # declarative, secret-free recipe as a zip. Bearer-gated like every operator route.
    from operator_api.snapshot_routes import register_snapshot_routes

    register_snapshot_routes(fastapi_app)
    register_plugin_routes(fastapi_app)

    # Operator server controls — POST /api/restart (graceful self-restart). Gated by
    # the /api/* bearer middleware like every operator route; _main re-execs below.
    from operator_api.runtime_routes import register_runtime_control_routes

    register_runtime_control_routes(fastapi_app)

    # Managed Node runtime (ADR 0085) — /api/runtime/node status + one-click install,
    # so the console can provision node/npx for the npx-based ACP agents + MCP servers
    # on a machine that has no Node of its own.
    from operator_api.node_routes import register_node_routes

    register_node_routes(fastapi_app)

    # Managed Python runtime (ADR 0094) — /api/runtime/python status + one-click install,
    # so the console can provision the CPython the execute_code child spawns on the
    # packaged desktop app (where sys.executable is the frozen server binary, #2137).
    from operator_api.python_routes import register_python_routes

    register_python_routes(fastapi_app)

    # Device pairing (ADR 0087) — /api/pairing/* + /api/devices. Lets the operator add a
    # phone by QR instead of hand-typing a bearer, and revoke it individually afterwards.
    # NOTE: /api/pairing/claim is on the auth allowlist by necessity (it mints the
    # credential); see a2a_impl/auth.py `_PUBLIC_EXACT` and ADR 0087 D4.
    from operator_api.pairing_routes import register_pairing_routes

    register_pairing_routes(fastapi_app, agent_name=agent_name)

    # Fleet control plane (ADR 0042) — /api/fleet (list/create/start/stop) +
    # /api/archetypes. The CLI + the desktop GUI panels both drive these.
    from operator_api.fleet_routes import register_fleet_routes

    register_fleet_routes(fastapi_app)

    # Developer flags (ADR 0068) — /api/flags serves the resolved flag states the
    # console Developer panel renders + toggles.
    from operator_api.flags_routes import register_flags_routes

    register_flags_routes(fastapi_app)

    # Home conversation (ADR 0135 D9, #5545) — /api/home names this instance's one Home
    # chat and holds its read marker. 404 while the `home_conversation` flag is off.
    from operator_api.home_routes import register_home_routes
    from server import session_registry as _home_session_registry

    register_home_routes(
        fastapi_app,
        read_session_list=_home_session_registry.read_session_list,
        register_session=_home_session_registry.register_session,
    )

    # External secrets manager (ADR 0080) — /api/secrets status / sync-now /
    # connection-test for the Settings panel.
    from operator_api.secrets_routes import register_secrets_routes
    from server.secrets_reload import reload_after_secrets

    register_secrets_routes(fastapi_app, reload_after_sync=reload_after_secrets)

    # Per-agent theme (ADR 0042) — each agent saves its own look; the console repaints
    # to the focused agent's theme (proxied via /agents/<slug>/api/theme, slug routing).
    from operator_api.theme_routes import register_theme_routes

    register_theme_routes(fastapi_app)

    # Server-side directory listing behind the console's folder pickers. The console
    # may be on a different machine than the server it configures, so a browser-native
    # picker can't produce these paths — see operator_api/browse_routes.py.
    from operator_api.browse_routes import register_browse_routes

    register_browse_routes(fastapi_app)

    # Console ↔ Zed chat hand-off (offer from the console / open_in_editor, claim from the
    # Zed ACP shim) — operator_api/editor_routes.py over runtime/editor_handoff.py.
    from operator_api.editor_routes import register_editor_routes

    register_editor_routes(fastapi_app)
    register_mcp_routes(fastapi_app)

    # --- Telemetry (ADR 0006 Slice 2) --------------------------------------
    # Per-turn cost/latency + advise-only insights (ADR 0006). Extracted to
    # operator_api/telemetry_routes.py (ADR 0023 phase 3).
    from server.turn_control import spend_cap_status

    register_telemetry_routes(fastapi_app, spend_cap_status=spend_cap_status)
    # Per-turn user feedback (ADR 0126 E2 / D3) — POST/GET /api/feedback stores a thumbs
    # rating and writes a Langfuse user_feedback score on that turn's trace. Same operator
    # auth as its telemetry neighbours (the default-deny /api/* middleware).
    register_feedback_routes(fastapi_app)
    register_eval_case_routes(fastapi_app)
    # Subscription-usage read surface (ADR 0122 D6) — GET /api/usage over the
    # on-demand observability/usage_store cache + the usage.snapshot op.
    register_usage_routes(fastapi_app)
    # Trajectory read surface (ADR 0102 S2) — events + call reconstruction over
    # the S1 writer's per-conversation log.
    register_trajectory_routes(fastapi_app)
    # --- Fleet diagnostics (#3168) -----------------------------------------
    # Member-local, read-only, operator-tier: bounded log tail + exact A2A task
    # inspection. Served on EVERY member so the hub reaches a local peer and a
    # registered remote through the one /agents/{slug}/* proxy.
    from operator_api.diagnostics_routes import register_diagnostics_routes

    register_diagnostics_routes(fastapi_app)

    # Memory-injection record (ADR 0069 D6) — which memory items entered which
    # turn. Read-only forensics surface over observability/injection_log.py.
    from operator_api.injection_routes import register_injection_routes

    register_injection_routes(fastapi_app)

    # "Decision needed" ledger (#4725) — the agent's request_decision records a decision
    # (no pause since #5678 slice 10; a policy ask or pre-upgrade pause still parks a turn);
    # the operator lists/answers pending decisions here, which delivers the answer or resumes
    # the parked turn over the HITL-resume path. Full-scope operator auth via the middleware.
    from operator_api.decision_routes import register_decision_routes

    register_decision_routes(fastapi_app)
    from operator_api.notice_routes import register_notice_routes

    register_notice_routes(fastapi_app)

    # System-prompt snapshots (#2243) — /api/prompts/*: the exact prompt any
    # captured model call received, behind the console's "View prompt".
    from operator_api.prompt_routes import register_prompt_routes

    register_prompt_routes(fastapi_app)

    # Live config / SOUL editing, model probe/test, setup wizard, and
    # schema-driven settings. Extracted to operator_api/config_routes.py
    # (ADR 0023 phase 3).
    register_config_routes(fastapi_app)
    register_provider_routes(fastapi_app)

    # GET /api/operations — the ops-layer catalog (ADR 0075 D2), derived from ops.registry().
    from operator_api.operations_routes import register_operations_routes

    register_operations_routes(fastapi_app)

    # OpenAI-compatible /v1/chat/completions + /v1/models are registered above
    # by register_chat_routes (operator_api/chat_routes.py, ADR 0023 phase 3).

    # --- A2A protocol (a2a-sdk 1.0) -----------------------------------------
    # a2a-sdk owns all protocol mechanics: JSON-RPC dispatch, SSE streaming,
    # the task lifecycle, and push delivery. Our ProtoAgentExecutor bridges
    # protoagent's LangGraph stream onto it, and protolabs_a2 builds the card +
    # emits the four custom extensions. Task + push-config state is durable
    # (SQLite via a2a_impl.stores), and push callbacks are SSRF-guarded.
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.routes.fastapi_routes import add_a2a_routes_to_fastapi

    from a2a_impl import auth
    from a2a_impl.executor import set_progress_hook, set_terminal_hook
    from a2a_impl.hitl_routing import install_parked_task_routing
    from a2a_impl.stores import (
        build_a2a_stores,
        build_push_sender,
        initialize_a2a_stores,
    )
    from a2a_impl.v03_compat import create_a2a_jsonrpc_routes

    STATE.telemetry_store = _build_telemetry_store(STATE.graph_config)

    # Langfuse deep tracing — ADR 0006's other half (#3017). Init here rather than in
    # the early observability block for the same reason as the export below: only now
    # is the config loaded, and the credentials are config-or-env. A desktop-launched
    # fleet member has no LANGFUSE_* in its environment, so the config layer is the
    # only one that can turn tracing on there. Still before any request is served
    # (uvicorn.run is further down), so no turn can run untraced because of the move.
    from observability import tracing

    tracing.init(config=STATE.graph_config)

    # Fleet trace export → lab (the flywheel Observe, #1897). Init here (not in the
    # early observability block) so it can honor the telemetry.fleet_trace_export
    # config toggle — the env var still overrides in both directions.
    from observability import trace_export

    trace_export.init(config_enabled=getattr(STATE.graph_config, "fleet_trace_export_enabled", False))

    # ADR 0003 / 0006: record telemetry + surface Activity output on terminal.
    set_terminal_hook(_a2a_terminal)
    # ADR 0051: surface a detached (background) turn's realtime tool frames on the bus.
    set_progress_hook(_a2a_progress)

    # Request-time auth + origin enforcement (a2a-sdk advertises schemes on the
    # card but does not enforce them). Bearer = YAML auth.token / A2A_AUTH_TOKEN;
    # X-API-Key = <AGENT>_API_KEY; origin = A2A_ALLOWED_ORIGINS.
    #
    # Pass auth_token / federation_token raw: None (field absent) tells configure()
    # to fall back to the env var; "" (explicitly set to empty) means bearer off
    # with no env fallback (#2691). Collapsing either to None before the call would
    # silently re-enable auth via the env var when the operator intended it off.
    # Plugin-declared auth-exempt prefixes (namespace-scoped in the manifest parser)
    # — registered before the gate is installed so an inbound webhook / public view
    # page passes under a token-gated deployment.
    auth.set_public_prefixes(getattr(STATE, "plugin_public_paths", []) or [])
    # Plugin-declared federation-tier prefixes (#2747) — same lifecycle, lowers the
    # ADR 0066 /api ceiling on the plugin's own routes instead of exempting auth.
    auth.set_federation_prefixes(getattr(STATE, "plugin_federation_paths", []) or [])
    # Fleet service token (ADR 0089): the instance's internal, loopback-only credential. A
    # member reads it from PROTOAGENT_FLEET_TOKEN (injected by the hub at spawn); a hub /
    # standalone instance reads-or-creates the persisted file. Accepted as operator so the
    # hub can present it to a member in place of the caller's credential — never fatal.
    from graph.fleet.service_token import resolve_service_token

    try:
        fleet_token = resolve_service_token()
    except Exception:  # noqa: BLE001 — a fleet-token hiccup must not take down boot
        log.exception("[a2a] could not resolve fleet service token — intra-fleet auth degraded")
        fleet_token = None
    # Resolve the bind interface now so configure() can pick the log level for its open-mode
    # notices (#4569): a loopback-only bind — the uvx/desktop default — logs "token not
    # configured" / "origins not set" at INFO, anything reachable keeps them at WARNING. This
    # mirrors the authoritative resolution + args.host mutation below (--host flag > cascade),
    # which runs later; reuse this value there so the two never drift.
    resolved_bind_host = (
        args.host
        or (STATE.graph_config.bind_host if STATE.graph_config else os.environ.get("PROTOAGENT_HOST", "127.0.0.1"))
        or "127.0.0.1"
    )
    auth.install(
        fastapi_app,
        bearer_token=(STATE.graph_config.auth_token if STATE.graph_config else None),
        api_key=os.environ.get(f"{AGENT_NAME_ENV.upper()}_API_KEY", ""),
        allowed_origins_raw=os.environ.get("A2A_ALLOWED_ORIGINS", ""),
        federation_token=(STATE.graph_config.federation_token if STATE.graph_config else None),
        fleet_token=fleet_token,
        bind_host=resolved_bind_host,
    )

    # Member-public deferral for the fleet proxy (#1890): a member's plugin view
    # pages are public chrome on the MEMBER, but through the hub they live at
    # /agents/<slug>/… — a prefix the hub's own public list can't know (the member
    # may run plugins the hub doesn't). Every instance serves its live auth-exempt
    # list on a public /.well-known endpoint (the listed paths are anonymously
    # reachable by definition, so the list discloses nothing new), and the hub's
    # auth gate defers slug-prefixed plugin-namespace paths to that list.
    from graph.fleet import member_public as _member_public

    auth.set_member_public_resolver(_member_public.is_member_public)

    @fastapi_app.get(_member_public.WELL_KNOWN_PATH, include_in_schema=False)
    async def _plugin_public_paths():
        return {"public_paths": auth.public_prefixes(), "federation_paths": auth.federation_prefixes()}

    # Short-lived SSE token endpoint (Part 3 of auth inversion): the React
    # console fetches a 30s HMAC token here (bearer-gated under /api/) and
    # passes it to ``EventSource("/api/events?token=...")``. Server-to-server
    # callers that already carry an Authorization header are unaffected.
    # The token carries the MINTING caller's credential scope (ADR 0121 D4), so a stream a
    # paired phone opens is still ``device`` scope when it comes back. No scope stamped (an
    # app assembled without the middleware) mints the narrow one. A paired device's id rides
    # along too (ADR 0121 D5), so the stream re-verifies that device and closes on revoke.
    @fastapi_app.get("/api/sse-token", include_in_schema=False)
    async def _sse_token(request: Request):
        return {"token": auth.sse_token_for(request)}

    # Live ACP coding-agent sessions (#2889): the per-thread runtime registry in
    # server/chat.py had no read surface, leaving coding-delegation triage blind.
    # Bearer-gated by the default-deny middleware like every /api/ path.
    @fastapi_app.get("/api/acp/sessions")
    async def _acp_sessions():
        return await acp_sessions_snapshot()

    # Session attendance (#3110) — the SSE boundary that tells the server a live operator is
    # watching a chat session. The console holds this stream open while the session is on
    # screen; for its whole lifetime the session reads as attended, so a background-resume
    # report delivered into it may PARK for ask_human / request_user_input (a human can
    # answer) instead of taking the unattended autonomous auto-answer. ``attendance_stream``
    # releases the registration in a ``finally``, so a tab close / navigation / dropped socket
    # always cleans up and presence fails back to unattended. Bearer-gated under /api/ like
    # every operator route (the console passes the same short-lived SSE token as /api/events).
    @fastapi_app.get("/api/chat/attend", include_in_schema=False)
    async def _chat_attend(request: Request, session: str = ""):
        return StreamingResponse(
            attendance_stream(session, is_disconnected=request.is_disconnected),
            media_type="text/event-stream",
        )

    # Console presence report (#5669): which chat a console is focused on and how recently
    # the operator typed or clicked there. Stored in memory; see graph/operator_presence.py.
    # The attend stream above is not presence evidence and is left as it is.
    _register_chat_presence_route(fastapi_app)

    # Core media output channel (#1929): ONE route serves every artifact a plugin
    # tool saved via registry.save_media() — signed-URL / opt-in-public access is
    # enforced by the auth middleware installed above (see infra/media.py).
    from server.media import register_media_routes

    register_media_routes(fastapi_app)

    a2a_card = _build_agent_card_proto()
    # Deploy-time guard (opt-in): refuse to start if the card would advertise a
    # loopback URL — a deployed agent that does so is silently unreachable to
    # remote consumers. No-op unless a2a.require_routable_url is set.
    assert_routable_card_url()

    # Durable SQLite-backed task + push-config stores (survive restart; 24h TTL
    # sweep on tasks). The push-config store rejects SSRF callback URLs at
    # set-time; the matching push sender re-validates at send-time.
    task_store, push_config_store, task_db, push_db = build_a2a_stores()
    # ADR 0129 D7 (S6): tasks the scheduler still holds accepted dispatch claims for
    # are spared from blanket restart failure — once the scheduler starts, each is
    # classified from its LangGraph checkpoint and the safe cases resume against the
    # original thread and task handle. Interactive chat turns carry no claim and keep
    # the fail-on-boot behavior.
    _scheduler_claim_handles = (
        getattr(STATE.scheduler, "unresolved_task_handles", set)() if STATE.scheduler is not None else set()
    )
    _background_handles = STATE.background_mgr.interrupted_task_handles() if STATE.background_mgr else set()
    _interrupted_job_tasks = asyncio.run(
        initialize_a2a_stores(task_store, push_config_store, spare_task_ids=_scheduler_claim_handles | _background_handles)
    )
    # Hand the engine to the periodic prune loop so the 24h TTL sweep keeps
    # running on an always-on agent (boot-only before — rows grew unbounded
    # between restarts).
    STATE.a2a_task_engine = task_store.engine
    STATE.a2a_push_engine = push_config_store.engine  # for the orphan push-config sweep (ADR 0051)
    from server.interrupted_turns import InterruptedTurnRecovery

    # ADR 0129 D7 (S7): the recovery seam also answers the operator's Needs-you items
    # (Resume / Re-run / Drop) through the decision routes, which must not import
    # server — exposed on STATE like the other cross-layer seams, every boot (an
    # answer can arrive long after the boot that raised the item).
    STATE.interrupted_recovery = InterruptedTurnRecovery()
    if STATE.scheduler is not None:
        _note_interrupted = getattr(STATE.scheduler, "note_interrupted_tasks", None)
        if _note_interrupted is not None:
            # Even with nothing newly interrupted the seam must reach the scheduler:
            # its recovery pass also repairs the Needs-you card of every occurrence
            # still held from an earlier boot (S7 — an answer a crash cut down between
            # the ledger CAS and the action must get its card back).
            _note_interrupted(_interrupted_job_tasks & _scheduler_claim_handles, recovery=STATE.interrupted_recovery)
    log.info("[a2a] durable stores ready (tasks=%s, push=%s)", task_db, push_db)

    async def _structured_finalizer(skill_id: str, final_text: str):
        """Enforce a declared skill's output_schema on the lead's free-text
        answer + emit it as a DataPart (#476). None ⇒ text-only. Closes over the
        skill registry so the executor needn't import server (no circular dep)."""
        spec = structured_skill_schema(skill_id)
        if not spec:
            return None
        from graph.structured_skill import finalize_structured

        return await finalize_structured(skill_id, spec["schema"], spec["mime"], final_text, STATE.graph_config)

    def _context_meta() -> dict:
        """Static compaction context for the context-v1 DataPart (#1372): whether compaction
        is on, the configured trigger, the model's context window, and the absolute token
        threshold compaction fires at. The window comes from the gateway (#1378), so a
        `fraction:` trigger now resolves to `fraction × window`; `tokens:N` is taken verbatim;
        `messages:` has no token threshold (the meter shows size without a bar)."""
        cfg = STATE.graph_config
        trigger = str(getattr(cfg, "compaction_trigger", "") or "")
        meta: dict = {"enabled": bool(getattr(cfg, "compaction_enabled", False)), "trigger": trigger}
        from graph.model_window import context_window_for

        window = context_window_for(cfg)
        if window:
            meta["maxTokens"] = window
        kind, _, val = trigger.partition(":")
        val = val.strip()
        if kind == "tokens" and val.isdigit():
            meta["compactionAtTokens"] = int(val)
        elif kind == "fraction" and window:
            try:
                frac = float(val)
            except ValueError:
                frac = 0.0
            if 0 < frac <= 1:
                meta["compactionAtTokens"] = int(window * frac)
        return meta

    def _stall_timeout() -> float:
        """Seconds of stream SILENCE after which a turn is declared wedged (#2344).
        Read live off STATE.graph_config, like _context_meta, so an operator's change
        applies to the next turn instead of needing a restart. A non-zero value under the
        liveness cadence's floor is raised to it (``effective_stall_timeout``); 0 = off."""
        from graph.turn_liveness import effective_stall_timeout

        return effective_stall_timeout(getattr(STATE.graph_config, "turn_stall_timeout_seconds", 0.0))

    _a2a_push_client = httpx.AsyncClient(timeout=30)
    a2a_request_handler = DefaultRequestHandler(
        agent_executor=_a2a_executor(
            structured_finalizer=_structured_finalizer,
            context_meta_provider=_context_meta,
            stall_timeout_provider=_stall_timeout,
        ),
        task_store=task_store,
        agent_card=a2a_card,
        push_config_store=push_config_store,
        push_sender=build_push_sender(push_config_store, _a2a_push_client),
    )
    # One parked HITL task per context (#3930): a console form answer sent without the
    # parked task's id continues THAT task (A2A §3.4.3), and a pause re-raised on a newer
    # task settles the older one — no input-required task is left orphaned.
    install_parked_task_routing(a2a_request_handler)
    # The handler captured the card at construction; register it so a hot reload
    # that changes the skill set (server.a2a.refresh_served_card) updates its
    # copy in lockstep with the served route (#2754).
    register_card_consumer(a2a_request_handler)
    add_a2a_routes_to_fastapi(
        fastapi_app,
        # ``agent_card_routes`` (server.a2a) serves the same well-known card as
        # a2a-sdk's ``create_agent_card_routes`` plus a proto-free protocolVersion
        # hint, so a delegating peer can pre-check version compatibility (ADR 0051).
        agent_card_routes=agent_card_routes(a2a_card),
        # enable_v0_3_compat: a2a-sdk 1.1.0 renamed the JSON-RPC methods; without the
        # compat adapter every classic client (`message/send` — the fleet's delegate
        # spine, our own docs' curl examples) gets -32601 Method not found (#1854).
        # Both vocabularies serve on the same endpoint until the fleet migrates.
        # create_a2a_jsonrpc_routes also fixes the compat adapter's error codes: a2a-sdk
        # 1.1.0 turns every v0.3 handler error into -32603, so a missing task read as an
        # internal error instead of -32001 like the v1 path (#3929).
        jsonrpc_routes=create_a2a_jsonrpc_routes(a2a_request_handler, rpc_url="/a2a"),
    )
    log.info("[a2a] a2a-sdk routes mounted (JSON-RPC at /a2a + v0.3 compat, card at /.well-known/agent-card.json)")

    # --- Prometheus metrics -------------------------------------------------
    if metrics.is_enabled():
        try:
            from prometheus_client import generate_latest, CONTENT_TYPE_LATEST
            from fastapi import Response as FastAPIResponse

            @fastapi_app.get("/metrics", include_in_schema=False)
            async def _prometheus_metrics():
                return FastAPIResponse(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
        except ImportError:
            pass

    # --- React operator console (tiers full/console; skipped in 'none') ------
    static_dir = _bundle_root() / "static"
    web_dist_dir = _bundle_root() / "apps" / "web" / "dist"
    from operator_api.web import mount_ds_plugin_kit, mount_react_app

    # The DS plugin-kit (/_ds/plugin-kit.{css,js}) rides EVERY tier — including
    # `--ui none` fleet members, which serve their plugins' view pages but never
    # mount the console SPA. Without it, a proxied plugin view renders with no design
    # system (Axis 3 of docs/dev/version-coherence.md). Independent of the SPA mount.
    mount_ds_plugin_kit(fastapi_app, web_dist_dir)

    # The console SPA (/app) — console/full tiers only; 'none' (members/headless) skip it.
    if ui != "none":
        if mount_react_app(fastapi_app, web_dist_dir):
            log.info("React operator console mounted at /app")
        else:
            # The console tier was requested but the build output is missing — /app
            # would silently 404 (the #874 footgun: a no-Node Docker image, or a
            # source checkout that never ran `npm run build`). Warn LOUDLY with the
            # exact fix instead of a single quiet log line.
            log.warning(
                "--ui %s requested but the React console build is missing at %s — "
                "/app will 404. Build it with `npm ci && npm run build --workspace "
                "@protoagent/web` (or use a Docker image built from the multi-stage "
                "Dockerfile, which builds it for you). Use `--ui none` to run headless "
                "without the console.",
                ui,
                web_dist_dir,
            )

    # --- Static + PWA assets (skipped in 'none') ---------------------------
    if ui != "none" and static_dir.exists():
        manifest_path = static_dir / "manifest.json"
        if manifest_path.exists():

            @fastapi_app.get("/manifest.json", include_in_schema=False)
            async def _serve_manifest() -> FileResponse:
                return FileResponse(str(manifest_path), media_type="application/manifest+json")

        # Root favicon so a bare browser request (the agent's base URL, not just
        # /app) shows the brand mark instead of a 404. Both /favicon.svg and the
        # legacy /favicon.ico path resolve to the SVG mark.
        favicon_path = static_dir / "favicon.svg"
        if favicon_path.exists():

            @fastapi_app.get("/favicon.svg", include_in_schema=False)
            @fastapi_app.get("/favicon.ico", include_in_schema=False)
            async def _serve_favicon() -> FileResponse:
                return FileResponse(str(favicon_path), media_type="image/svg+xml")

        fastapi_app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # --- Bare `/` → the console -------------------------------------------
    # The React console (at /app) owns the UI; the Gradio root mount was removed.
    # Redirect a bare `/` to it so the agent's base URL lands on the console instead
    # of a 404 — only when the console is actually served (not the headless 'none').
    if ui != "none":
        from fastapi.responses import RedirectResponse

        @fastapi_app.get("/", include_in_schema=False)
        async def _root_to_console(request: Request) -> RedirectResponse:
            query = request.url.query
            return RedirectResponse(url=f"/app/?{query}" if query else "/app/")

    app = fastapi_app

    # Resolve the bind interface (Host layer, ADR 0047 D8). An explicit --host wins;
    # otherwise take the cascade-resolved network.bind (leaf > host-config.yaml > env
    # PROTOAGENT_HOST > 127.0.0.1). STATE.graph_config is loaded by now (agent_init);
    # the env read is a defensive fallback for the degenerate no-config path.
    host_from_flag = bool(args.host)
    if not args.host:
        # Same cascade computed above as resolved_bind_host (leaf > host-config.yaml >
        # env > 127.0.0.1); reuse it so the bind we announce and the loopback-ness
        # configure() logged against stay in lockstep.
        args.host = resolved_bind_host

    log.info("Starting %s (ui=%s) on http://%s:%d", agent_name(), ui, args.host, args.port)

    # Boot gate: a non-loopback bind with no A2A auth token exposes the full
    # operator API (plugin install+enable = code execution, config/SOUL
    # rewrite) to anything that can reach the port — refuse to start unless
    # PROTOAGENT_ALLOW_OPEN=1 explicitly opts in (the posture for binds fenced
    # by a published-port/network-policy boundary, e.g. compose publishing to
    # 127.0.0.1 only). Loopback (the default) and token-gated binds pass.
    allowed, gate_msg = auth.evaluate_open_bind(
        args.host,
        bearer_configured=_bearer_configured(),
        allow_open=os.environ.get("PROTOAGENT_ALLOW_OPEN", "") == "1",
    )
    if not allowed:
        log.error("%s", gate_msg)
        raise SystemExit(2)
    if gate_msg:
        log.warning("%s", gate_msg)
    # Boot gate 2 (ADR 0121 D2): a declared public console URL with no credential is never a
    # state the agent runs in — refused even under PROTOAGENT_ALLOW_OPEN=1. Then publish the
    # origin to the allowlists and the claim throttle's `public` ingress class.
    _public_console_gate(STATE.graph_config)

    # Listen on the picked interface AND loopback (server/bind.py, #4336 S4): uvicorn binds
    # one host, and a single-IP bind used to drop 127.0.0.1 — the desktop webview's way to its
    # own sidecar (#2147). An IP that's gone from this machine falls back to loopback only.
    from server.bind import plan_listen

    requested_host = args.host
    listen = plan_listen(args.host, args.port)
    for msg in listen.warnings:
        log.warning("%s", msg)
    args.host = listen.host

    # Tell the pairing routes what we actually bound to (ADR 0087 D6). Enumerating the
    # host's interfaces isn't enough: a loopback-bound server still HAS a LAN address, and
    # offering it as a pairing target produces a QR that silently can't work.
    from a2a_impl.hosts import set_bind_host as set_trusted_bind_host
    from operator_api.pairing_routes import set_bind_host

    set_bind_host(args.host, extra=listen.extra, pinned_by_flag=host_from_flag, requested=requested_host)
    STATE.bind_host = args.host
    # The open-mode Host allowlist (#3668, and the fleet proxy's remote gate #3662) admits a
    # named bind. Set before uvicorn serves the first request.
    set_trusted_bind_host(args.host)
    # Which proxies' X-Forwarded-* to believe (ADR 0121 D3): uvicorn rewrites the client from
    # them, and the pairing-claim throttle keys on that client. One list for both.
    trusted_proxies = _trusted_proxies(STATE.graph_config)

    # Reachability guardrail (#2147): when loopback still ISN'T served (a hostname bind, or
    # 127.0.0.1:<port> was taken), the desktop webview is locked out of its own console with
    # nothing to say why. Warn (don't refuse: a headless box legitimately binds one
    # interface, and refusing to boot would replace a reachable-elsewhere server with none).
    reach_msg = None if listen.loopback_served else auth.evaluate_bind_reachability(args.host)
    if reach_msg:
        log.warning("%s", reach_msg)
    # A non-loopback bind with no A2A_PUBLIC_URL advertises a loopback card URL and loopback
    # file links (#4252) — unusable to the remote peers that bind exists for. Warn once.
    public_msg = auth.evaluate_public_url(args.host, os.environ.get("A2A_PUBLIC_URL"))
    if public_msg:
        log.warning("%s", public_msg)

    # Don't outlive the launcher. When run as a desktop sidecar the Tauri shell
    # sets PROTOAGENT_PARENT_PID; a PyInstaller-frozen onefile runs as a
    # bootloader + child, so the shell killing the bootloader can leave this
    # server orphaned (holding its port). Poll the launcher and exit if it dies.
    _install_parent_death_watchdog()

    # Keep signed media links out of the access log (#4274 item 6). uvicorn logs every
    # request's full path, and every media link carries a replayable credential in its query
    # (/media/?sig=…, the expiring /media/?exp=…&sig=…, the fleet /agents/<slug>/media/?sig=…,
    # and the artifact /plugins/artifact/media/?t=…). Install the redactor in CORE startup,
    # before uvicorn serves the first request, so it runs regardless of which plugins are on.
    from infra.access_log_redact import install as install_access_log_redaction

    install_access_log_redaction()

    # Bound the graceful drain. The console holds long-lived connections that
    # never close on their own — SSE streams (chat, runtime status) and the
    # fleet proxy's stream-to-member. With uvicorn's default (no timeout), the
    # first Ctrl-C waits forever ("Waiting for connections to close"), forcing a
    # second Ctrl-C whose KeyboardInterrupt fires mid-request and dumps noisy
    # CancelledError tracebacks. A bounded timeout lets in-flight work finish,
    # then force-closes the streams cleanly on a single Ctrl-C.
    # Construct the Server explicitly rather than calling uvicorn.run(), so the restart
    # route can ask it to exit (`should_exit`) instead of signalling this process. That
    # self-signal was fatal on Windows — os.kill turns anything but CTRL_C_EVENT into
    # TerminateProcess, so the server died where it should have drained and the re-exec
    # below never ran (#2585). Same drain semantics on every platform now.
    uvicorn_config = uvicorn.Config(
        app,
        host=args.host,
        port=args.port,
        timeout_graceful_shutdown=5,
        proxy_headers=True,
        forwarded_allow_ips=trusted_proxies,
    )
    # The one line a new user needs: which URL to open, printed once the server is
    # actually listening (not now — the bind can still fail). #4567.
    uvicorn_server = build_uvicorn_server(uvicorn_config, ready_line=_ready_line(args.host, args.port, ui))
    STATE.uvicorn_server = uvicorn_server
    try:
        # Our own sockets when bind.py opened them (picked IP + loopback); else uvicorn binds.
        uvicorn_server.run(sockets=listen.sockets or None)
    finally:
        listen.close()  # before a restart's execv, so the new process can rebind the port

    # uvicorn.run() returns once the server has fully drained and released the port —
    # either a real shutdown (Ctrl-C) or an operator restart (POST /api/restart set the
    # flag + signalled SIGINT). On a restart, re-exec a fresh process HERE, so the new
    # server can rebind the now-free port. os.execv never returns.
    if STATE.restart_requested:
        from operator_api.runtime_routes import reexec_command

        cmd = reexec_command(sys.executable, sys.argv, bool(getattr(sys, "frozen", False)))
        log.info("[restart] re-exec: %s", " ".join(cmd))
        os.execv(cmd[0], cmd)


if __name__ == "__main__":
    _main()
