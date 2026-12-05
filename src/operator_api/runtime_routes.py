"""Operator server controls — ``POST /api/restart`` (graceful self-restart).

Restarting the process is the only reliable way to apply changes that can't be
hot-mounted (a plugin's view code, a removed route, env/launch-flag changes). This
endpoint does it the safe way: set a flag, trigger the existing graceful-shutdown
path (the #882 Ctrl-C handler — spins down fleet members, withdraws mDNS, stops the
scheduler), and let ``server._main`` re-exec a fresh process AFTER ``uvicorn.run()``
returns (so the port is released first). A hard ``os.execv`` from inside the request
would skip that cleanup and could fail to rebind the port.

Gated by the ``/api/*`` bearer middleware (a2a_impl/auth.py) like every operator
route — only the authenticated operator can restart.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
from fastapi import Body, HTTPException, Request

log = logging.getLogger("protoagent.server.restart")
_BOOT_ID = uuid.uuid4().hex

# A when-idle restart only waits for a turn that raced in during the response
# flush (the route 409s unless idle at request time). Bound that wait so it never
# outlives the operator watching for the restart — the console gives up after
# ~120 one-second polls, so the server abandons at or before that and leaves the
# re-exec flag unset, rather than firing a restart the operator was told failed.
_RESTART_IDLE_GRACE_S = 120


def _coding_agent_dispatches() -> int | None:
    """Live ACP coder dispatches — clients waiting on a ``session/prompt`` answer (#5267).
    A board coder is neither a chat turn nor a background job, so nothing else here sees
    it. ``None`` means the registry could not be read, which the caller reports as busy.

    Read from ``sys.modules`` rather than imported: the client module is plugin code
    (loaded as ``plugins.coding_agent`` by its callers and under the plugin loader's own
    name when enabled), and one that was never loaded has no clients to count."""
    try:
        return sum(
            int(module.live_dispatch_count())
            for name, module in list(sys.modules.items())
            if name.endswith("coding_agent.acp_client") and module is not None
        )
    except Exception:  # noqa: BLE001 — an unreadable registry is "busy", never "idle"
        log.warning("[restart] coding-agent dispatch registry unreadable", exc_info=True)
        return None


# Per-member readiness read bound (#5941). Members are read concurrently, so one
# restart_readiness() call stays around this long however many members are running.
_MEMBER_READINESS_TIMEOUT_S = 1.0


def _member_label(ws: dict | None, port: object) -> str:
    """The member's display label for a busy line — never its slug."""
    if ws:
        label = str(ws.get("label") or ws.get("name") or "").strip()
        if label:
            return label
    return f"The fleet member on port {port}" if port else "A fleet member"


def _member_busy(label: str, port: object, token: str) -> str | None:
    """One member's readiness: ``None`` when it answers idle, else its busy line. Any
    failure to read it (timeout, error status, bad JSON, no port) is busy — fail closed."""
    try:
        if not port:
            raise ValueError("member has no port")
        response = httpx.get(
            f"http://127.0.0.1:{int(port)}/api/restart/readiness",
            headers={"authorization": f"Bearer {token}"},
            timeout=_MEMBER_READINESS_TIMEOUT_S,
        )
        response.raise_for_status()
        readiness = response.json()
        idle = readiness.get("idle") if isinstance(readiness, dict) else None
    except Exception:  # noqa: BLE001 — an unreadable member is "busy", never "idle"
        log.info("[restart] readiness of fleet member %s could not be read", label, exc_info=True)
        return f"{label} could not be checked"
    if idle is True:
        return None
    if idle is False:
        return f"{label} is busy"
    return f"{label} could not be checked"


def _fleet_members_busy() -> list[str]:
    """Busy lines for the running LOCAL fleet members a restart would stop (#5941).

    A hub restart runs ``supervisor.shutdown_all()``, which stops every running local
    member — so a when-idle restart must also wait for them. Each member is asked over
    loopback for its own ``/api/restart/readiness`` with the fleet service token (the same
    read ``ops.fleet.stop(when_idle=True)`` makes), concurrently and with a short timeout.
    Remote members are never stopped by a hub restart, and with
    ``PROTOAGENT_FLEET_KEEP_MEMBERS_ON_EXIT`` local members survive it, so neither is read.
    Inside a member the hub fleet state is empty, so this is a no-op there."""
    from graph.fleet import supervisor

    if supervisor.keep_members_on_exit():
        return []
    try:
        # Same liveness + pid-reuse filter shutdown_all() applies: exactly the members
        # a restart would stop.
        running = [
            (key, rec)
            for key, rec in supervisor._load_state().items()
            if isinstance(rec, dict)
            and supervisor._alive(rec.get("pid"))
            and supervisor._is_our_agent(int(rec["pid"]))
        ]
    except Exception:  # noqa: BLE001 — an unreadable registry is "busy", never "idle"
        log.warning("[restart] fleet member registry unreadable", exc_info=True)
        return ["fleet members could not be checked"]
    if not running:
        return []
    try:
        from graph.workspaces import manager

        workspaces = {str(ws.get("id") or ws.get("name")): ws for ws in manager.list_workspaces()}
    except Exception:  # noqa: BLE001 — labels are cosmetic; the readiness reads still run
        log.warning("[restart] workspace list unreadable; naming members by port", exc_info=True)
        workspaces = {}
    targets = []
    for key, rec in running:
        ws = workspaces.get(str(key))
        port = rec.get("port") or (ws or {}).get("port")
        targets.append((_member_label(ws, port), port))
    try:
        from graph.fleet.service_token import resolve_service_token

        token = resolve_service_token()
    except Exception:  # noqa: BLE001 — without the token no member can be read
        log.warning("[restart] fleet service token unavailable", exc_info=True)
        return [f"{label} could not be checked" for label, _ in targets]
    with ThreadPoolExecutor(max_workers=min(len(targets), 16)) as pool:
        results = list(pool.map(lambda t: _member_busy(t[0], t[1], token), targets))
    return [line for line in results if line]


def restart_readiness() -> dict:
    """Read existing work registries; never infer idle from an unavailable store.

    Also reads every running local fleet member a restart would stop (#5941), over HTTP —
    async callers run this via ``asyncio.to_thread`` so those reads never block the loop."""
    from runtime.state import STATE
    from runtime.turn_activity import active_sessions

    busy = []
    if active_sessions():
        busy.append("a chat turn is running")
    if STATE.background_mgr is not None:
        jobs = STATE.background_mgr.store.list(status="running", limit=500, include_dismissed=True)
        if jobs:
            count = f"{len(jobs)}" if len(jobs) < 500 else "500 or more"
            busy.append(f"{count} background job{'s' if len(jobs) != 1 else ''}")
    dispatches = _coding_agent_dispatches()
    if dispatches is None:
        busy.append("coding-agent dispatches could not be read")
    elif dispatches:
        busy.append(f"{dispatches} coding-agent dispatch{'es' if dispatches != 1 else ''} running")
    busy.extend(_fleet_members_busy())
    return {"idle": not busy, "busy": busy, **_supervision(), "boot_id": _BOOT_ID}


def _supervision() -> dict:
    """``supervised`` / ``how_to`` alone — no work registries, no member HTTP reads, so a
    sync caller on the event loop (``schedule_restart``) can check it without blocking."""
    from runtime.state import STATE

    supervised = STATE.uvicorn_server is not None or bool(os.environ.get("PROTOAGENT_FLEET_TOKEN"))
    return {
        "supervised": supervised,
        "how_to": "" if supervised else "Stop the server and start it again the way you launched it.",
    }


def audit_restart(
    request: Request | None, reason: str, *, actor: str | None = None, target: str = "self"
) -> None:
    """Write the restart audit row. The operator routes pass the live ``Request`` and the
    actor is read from its device id (falling back to ``"operator"``). An agent-driven
    self-restart (#4577's ``schedule_restart``) has no request, so it passes ``actor``
    explicitly with ``request=None`` — either way the audited row is the same shape."""
    from observability.audit import audit_logger

    if actor is None:
        actor = getattr(request.state, "device_id", None) or "operator"
    reason = " ".join(reason.split())[:1000]
    audit_logger.log(
        session_id="operator",
        tool="restart",
        args={"actor": actor, "reason": reason, "target": target},
        result_summary="Restart requested",
        duration_ms=0,
        success=True,
    )
    log.info("[restart] actor=%s target=%s reason=%s", actor, target, reason)


def reexec_command(executable: str, argv: list[str], frozen: bool) -> list[str]:
    """The argv to re-exec the server with, preserving the launch flags. A PyInstaller
    frozen build re-runs the binary directly; from source it's ``python -m server``.
    Pure (no side effects) so it's unit-testable; ``server._main`` feeds it the real
    ``sys.executable`` / ``sys.argv`` / ``sys.frozen`` and calls ``os.execv``."""
    rest = list(argv[1:])  # argv[0] is the script/binary; drop it
    if frozen:
        return [executable, *rest]
    return [executable, "-m", "server", *rest]


def request_server_exit() -> bool:
    """Ask the live uvicorn Server to wind down. True if a server was asked.

    The portable half of the restart (#2585). The old path signalled this process —
    ``os.kill(os.getpid(), signal.SIGINT)`` — which works on POSIX and is *fatal* on
    Windows: ``os.kill`` there delivers only ``CTRL_C_EVENT``/``CTRL_BREAK_EVENT`` as
    signals and turns every other value, ``SIGINT`` included, into ``TerminateProcess``.
    So the frozen Windows server was killed outright at exactly the point it was supposed
    to drain: the endpoint answered 202, the process vanished, ``uvicorn.run()`` never
    returned, and the re-exec in ``server._main`` never ran. Nothing restarted, and the
    operator's only recovery was launching the binary by hand.

    Setting ``should_exit`` is what uvicorn's own signal handler does, minus the signal —
    so the drain, the graceful timeout and the re-exec all behave identically everywhere,
    and the path is exercisable off Windows.
    """
    from runtime.state import STATE

    server = getattr(STATE, "uvicorn_server", None)
    if server is None:
        return False
    server.should_exit = True
    return True


def _shutdown_started() -> bool:
    """True once the live uvicorn Server has already been asked to wind down — by a
    Ctrl-C, a hub supervisor stop, or an earlier restart. The when-idle wait watches
    this so it drops a not-yet-armed restart instead of re-launching on a shutdown that
    is already underway (``_main`` only re-execs when ``STATE.restart_requested`` is set,
    and this path leaves it unset)."""
    from runtime.state import STATE

    server = getattr(STATE, "uvicorn_server", None)
    return bool(server is not None and getattr(server, "should_exit", False))


async def _wait_then_arm(wait_s: int) -> bool:
    """Poll ``restart_readiness()["idle"]`` once a second for up to ``wait_s`` seconds, then
    arm the re-exec and trigger the graceful exit. Shared by the route's when-idle drain and
    the agent-driven ``schedule_restart`` so there is one implementation of the wait-then-arm
    step.

    Abandons WITHOUT arming (returns ``False``, leaving ``STATE.restart_requested`` unset) if
    the process is already winding down for another reason — a Ctrl-C, a hub supervisor stop,
    an earlier restart — or the agent never goes idle within the grace. Otherwise it sets
    ``STATE.restart_requested`` and asks the live Server to exit, falling back to the SIGINT
    path when no Server is registered, and returns ``True``."""
    from runtime.state import STATE

    try:
        for _ in range(wait_s):
            if _shutdown_started():
                log.info("[restart] shutdown already underway; restart abandoned")
                return False
            # Off the loop: the readiness read queries running fleet members over HTTP.
            if (await asyncio.to_thread(restart_readiness))["idle"]:
                break
            await asyncio.sleep(1)
        else:
            log.warning("[restart] agent stayed busy; when-idle restart abandoned")
            return False
    except Exception:
        log.exception("[restart] could not verify idle; restart abandoned")
        return False
    STATE.restart_requested = True  # idle reconfirmed — arm the re-exec now
    if request_server_exit():
        return True
    # No live Server reference (an embedding host that runs the app itself). Fall back to the
    # signal — what this used to do unconditionally, and why Windows never restarted (see
    # request_server_exit).
    try:
        os.kill(os.getpid(), signal.SIGINT)
    except Exception:  # noqa: BLE001 — last resort if signalling fails
        log.exception("[restart] failed to signal graceful shutdown")
    return True


def schedule_restart(reason: str, *, actor: str = "agent", wait_s: int = 600) -> dict:
    """Arm a graceful self-restart that fires once the calling turn finishes.

    ``POST /api/restart`` 409s unless the agent is idle at request time, but a tool always
    runs inside a turn — so this writes the audit row and then starts a background task that
    waits for idle (up to ``wait_s`` seconds) before arming the re-exec, via the same
    ``_wait_then_arm`` helper the route's when-idle drain uses. Card 2/2 wires the
    consent-gated ``self_restart`` tool to this.

    Returns ``{"scheduled": False, "reason": how_to}`` when the process isn't supervised
    (nothing would relaunch it), otherwise ``{"scheduled": True, ...}``. The background task
    abandons silently without arming if the wait times out or a shutdown is already under way
    (``STATE.restart_requested`` stays unset)."""
    audit_restart(None, reason, actor=actor)
    # Only the supervision check here: this runs synchronously inside the async
    # ``self_restart`` tool, and the full restart_readiness() reads fleet members over
    # HTTP (#5941). The idle wait itself polls it off-loop in _wait_then_arm.
    supervision = _supervision()
    if not supervision["supervised"]:
        return {"scheduled": False, "reason": supervision["how_to"]}
    asyncio.create_task(_wait_then_arm(wait_s))
    return {
        "scheduled": True,
        "reason": f"Restart armed; it fires once the agent is idle (waiting up to {wait_s}s).",
    }


def register_runtime_control_routes(app) -> None:
    from fastapi import APIRouter
    from fastapi.responses import JSONResponse

    router = APIRouter()

    @router.get("/api/restart/readiness")
    async def _readiness():
        return await asyncio.to_thread(restart_readiness)

    @router.post("/api/restart")
    async def _restart(request: Request, body: dict = Body(default={})):
        """Gracefully restart the server. Returns 202 immediately; the process drains
        and re-execs a moment later, and the console reconnects via the boot gate."""
        from runtime.state import STATE

        audit_restart(request, str(body.get("reason", "operator request")))
        when_idle = bool(body.get("when_idle"))
        # Existing callers retain their graceful restart; Settings explicitly requests
        # the idle guard, rechecked here after the operator's confirmation.
        if when_idle:
            readiness = await asyncio.to_thread(restart_readiness)
            if not readiness["supervised"]:
                raise HTTPException(409, readiness["how_to"])
            if not readiness["idle"]:
                raise HTTPException(409, "; ".join(readiness["busy"]))
            # Don't arm the re-exec yet. STATE.restart_requested is the authoritative
            # "re-exec once uvicorn.run() returns" signal; setting it before the
            # bounded wait below would re-launch the server on an unrelated Ctrl-C or
            # hub supervisor stop during that wait. It is armed only once idle is
            # reconfirmed, just before the graceful exit is triggered.
        else:
            STATE.restart_requested = True  # no wait — commit as the self-restart always has

        async def _drain_then_signal():
            # Let the 202 flush to the client, then ask the server to wind down; _main
            # re-execs once its run() returns (iff STATE.restart_requested is set).
            await asyncio.sleep(0.3)
            if when_idle:
                # A turn may have started while the response flushed. _wait_then_arm gives
                # it a bounded grace to finish, bails the instant the process is already
                # winding down for another reason, and arms the re-exec (then exits) only
                # once idle is reconfirmed — leaving STATE.restart_requested unset on both
                # the time-out and the shutdown case, so the server exits cleanly instead
                # of re-launching on a restart the operator never saw through.
                await _wait_then_arm(_RESTART_IDLE_GRACE_S)
                return
            if request_server_exit():
                return
            # No live Server reference (an embedding host that runs the app itself).
            # Fall back to the signal — which is what this used to do unconditionally,
            # and why Windows never restarted (see request_server_exit).
            try:
                os.kill(os.getpid(), signal.SIGINT)
            except Exception:  # noqa: BLE001 — last resort if signalling fails
                log.exception("[restart] failed to signal graceful shutdown")

        asyncio.create_task(_drain_then_signal())
        log.info("[restart] operator requested a restart — draining then re-exec")
        return JSONResponse({"ok": True, "restarting": True}, status_code=202)

    app.include_router(router)
