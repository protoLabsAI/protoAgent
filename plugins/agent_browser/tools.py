"""The browser tools — thin subprocess wrappers over the `agent-browser` CLI.

agent-browser (vercel-labs) is a native-Rust CLI + daemon: each invocation talks to
a persistent browser session, so these tools are stateless shells. The model's loop
is **open → snapshot → act on an `@eN` ref → verify**; `snapshot` returns the
accessibility tree with the refs the other tools consume.

Tools return the CLI's stdout (refs, extracted text, file paths) for the model to
read, and degrade to a readable ``Error: …`` string rather than raising — a failed
browser action should inform the loop, not crash it.

The CLI each call runs is RESOLVED per call (``preflight.cli_for_run``): PATH first, then a
path pinned in ``binary``, then the pinned download ``cli_fetch`` keeps in the box cache —
and on FIRST USE with none of those, that download happens inline (``cli_autofetch``, on by
default), so the agent's first ``browser_open`` just works once Chrome is there. Chrome
itself is never installed from here; that's the operator's banner button.

Three things the in-tree copy adds (#3451):

* **A broken setup is an operator banner, not just a tool-loop error.** The tools start
  in the state the boot probe found, re-probe on a failing run (``FileNotFoundError``
  always; a non-zero exit at most once a minute, since a missed click exits non-zero too)
  and on a success while a banner is up — so the banner appears mid-session and clears on
  the next good call, with no restart (``graph/plugins/setup_gaps.py``).
* **Captures are fenced, and only claimed when they exist.** ``browser_screenshot`` /
  ``browser_pdf`` resolve their path inside this plugin's own instance store
  (``storage.resolve_capture_path``) and refuse an escape — what the manifest's
  ``filesystem: scoped`` claim had been asserting without enforcing — and the file is
  stat'd before the tool says "Saved to", because the CLI can exit 0 having written
  nothing.
* **A model-supplied argv element may not look like a CLI option** (a dash, then a
  letter: ``--headed``, ``-h``). The CLI reads options anywhere in the command, so such a
  value is swallowed as a flag — and ``--headed`` / ``--allow-file-access`` take effect on
  a first launch. Everything else (``-5``, ``-$50.00``, ``- buy milk``, a lone ``-``) goes
  through untouched, so negative amounts and the minus key still work.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import functools
import logging
import re
import secrets
# runner.run calls subprocess.Popen through this same module object; the tests patch
# tools.subprocess.Popen, which is why the import stays here.
import subprocess  # noqa: F401
import threading
import time
import weakref
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any

from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState

from graph.sdk import multimodal_tool_result

from . import boundaries, cli_fetch, display, forms, gate, preflight, runner, runtime, storage, walls
from .runtime import bad_operand, flag, launch_flags, number

log = logging.getLogger("protoagent.plugins.agent_browser")

# Default aggregate stdout+stderr byte cap when `max_response_bytes` is unset.
_DEFAULT_MAX_RESPONSE_BYTES = 200_000
# browser_upload's post-attach verify: how long an EMPTY read-back (no filename, no chip) is
# re-checked before it is reported as "nothing is attached", and how often.
_UPLOAD_SETTLE_S = 2.5
_UPLOAD_POLL_S = 0.25
# browser_wait's longest wait. The daemon's wait has to finish INSIDE the CLI's fixed 30 s IPC
# read timeout (cli/src/connection.rs) or the CLI re-sends it; 25 s is the CLI's own documented
# safe default for actions. It is further capped below the plugin's `timeout_s` (see the tools).
_WAIT_MAX_S = 25.0
# browser_screenshot's own time limit (#5971). A capture of a loaded, live page normally takes a
# second or two; one that hasn't finished in 15 s is waiting on something that may never settle
# (web fonts still loading, a running animation, a very tall page for a full-page capture), and
# the plugin-wide `timeout_s` (60 s) only let it fail after a minute — twice, when the agent
# retried. It is passed to the CLI as AGENT_BROWSER_DEFAULT_TIMEOUT (the daemon's own limit) and,
# with _CAPTURE_GRACE_S on top, bounds the subprocess, so a capture can't hang past ~20 s either
# way. Capped below `timeout_s` like browser_wait. `browser_pdf` keeps the plugin-wide limit.
_CAPTURE_TIMEOUT_S = 15.0
_CAPTURE_GRACE_S = 5.0
# What a stuck capture reports about the page: is it still loading fonts, and how tall is it.
_CAPTURE_PROBE_JS = (
    "(() => { const d = document.documentElement || {}; "
    "return 'fonts ' + ((document.fonts && document.fonts.status) || 'unknown') + "
    "', page height ' + (d.scrollHeight || 0) + 'px, viewport height ' + (window.innerHeight || 0) + 'px'; })()"
)
_LOAD_STATES = ("load", "domcontentloaded", "networkidle")
# A Cloudflare-style JS challenge usually clears itself in a few seconds: browser_open
# re-probes a TRANSIENT wall this many times, this far apart (~5s), before reporting it.
_WALL_RECHECKS = 2
_WALL_RECHECK_S = 2.5
# How often a tool re-tries the cross-thread session guard a plugin client holds (runner.guard).
_GUARD_POLL_S = 0.05


# ── browser actions are serialised per session ───────────────────────────────────────
# The model can emit several tool calls in one step and the harness runs them CONCURRENTLY.
# But the browser session is ONE page with ONE focus: two parallel `browser_fill`s each
# focus their field and type, and the keystrokes interleave — observed live on an Ashby
# form, where the LinkedIn URL was appended into Email and location + LinkedIn into Phone.
# Multi-step tools (upload's locate → attach → verify, select's open → pick → read-back)
# are equally unsafe to interleave. So every tool holds its session's lock for its WHOLE
# body: parallel calls run one at a time, in arrival order (asyncio.Lock is FIFO).
#
# Keyed by the agent-browser session name RESOLVED for the call (see _resolve_session_name):
# normally the instance's main session (the operator's AGENT_BROWSER_SESSION, else a name
# derived from this instance), but under `session_scope: per_session` a name derived from
# the calling chat session — the CLI is pointed at the SAME name via its env, so the lock and
# the daemon session always agree. DIFFERENT sessions still run concurrently. Read-only tools
# take the lock too: a snapshot taken mid-fill is a torn read, and simplicity beats the
# little parallelism a read would win. asyncio.Lock binds to one event loop, so the table is
# per loop; parallel tool calls from one graph step always share the step's loop. No tool
# calls another tool, so the lock need not be reentrant. Mirrors edit_file's per-path lock
# (#3400).
_SESSION_LOCKS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

# The agent-browser session name resolved for the in-flight tool call. `_serialized` sets it
# ONCE per call in the event-loop thread, before any `asyncio.to_thread`, so the lock key and
# the CLI env (_run) key off one agreed name. A contextvar because `asyncio.to_thread` copies
# the current context into its worker thread, so `_run` reads the same value there. Unset
# (None) outside a tool call — `_session_key` then falls back to the shared env name, exactly
# as before (and the direct `_session_lock()` callers in the tests keep working).
_SESSION_NAME: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "agent_browser_session_name", default=None)
# The in-flight call's injected graph state, for the action gate (gate.interrupt_context reads
# its operator_chat_turn / subagent_fence stamps). Set beside _SESSION_NAME by `_serialized`.
_CALL_STATE: contextvars.ContextVar[Any] = contextvars.ContextVar("agent_browser_call_state", default=None)


def _shared_session_name() -> str:
    """The instance's main session: the operator's ``AGENT_BROWSER_SESSION``, else a name
    derived from this instance (``runtime.shared_session_name`` — the one helper the panel
    and the screencast use too). This is the whole of ``session_scope: shared``."""
    return runtime.shared_session_name()


def _session_name_for(session_id: str) -> str:
    """A CLI-safe agent-browser session name for a chat session id, namespaced by instance
    (``runtime.chat_session_name``). Deterministic, and made only of ``[a-z0-9-]``."""
    return runtime.chat_session_name(session_id)


def _current_session_id() -> str:
    """Tracing fallback for direct callers without injected graph state."""
    try:
        from observability import tracing
        return tracing.current_session_id() or ""
    except Exception:  # noqa: BLE001 — a telemetry read must never break a browser call
        return ""


def _resolve_session_name(scope: str, state: dict | None = None) -> str:
    """The agent-browser session name for THIS tool call, per the plugin's ``session_scope``:

    * ``shared`` (default) — the instance's main session (``_shared_session_name``).
    * ``per_session`` — a name derived from the calling chat session id, so two chats driving
      the browser at once land on two different pages (#4509). Falls back to the shared name
      when that id is empty (a call outside a graph turn).
    """
    if scope == "per_session":
        # Graph state is authoritative, including an empty id: an enclosing trace may
        # belong to another turn. Only direct calls without state use the tracing fallback.
        sid = state.get("session_id", "") if state is not None else _current_session_id()
        if sid:
            return _session_name_for(sid)
    return _shared_session_name()


def _session_key() -> str:
    """The name the lock table and the CLI env key off: the in-flight call's resolved name
    (set by ``_serialized``), or the shared env name when no call is in flight."""
    name = _SESSION_NAME.get()
    return name if name is not None else _shared_session_name()


def _session_lock() -> asyncio.Lock:
    """The lock serialising actions on the current agent-browser session (this event loop).
    Created on first use; a check-and-set with no await between, so it is atomic on the loop."""
    per_loop = _SESSION_LOCKS.setdefault(asyncio.get_running_loop(), {})
    key = _session_key()
    lock = per_loop.get(key)
    if lock is None:
        lock = per_loop[key] = asyncio.Lock()
    return lock


# Setup re-probe rate limits (see _recheck). A probe is ~40 ms, but it is two subprocesses,
# and a failing agent loop can fire several calls a second.
_RECHECK_AFTER_FAILURE_S = 60.0
_RECHECK_AFTER_SUCCESS_S = 10.0

# The argv option guard lives in runtime.bad_operand: the panel's /nav route needs the SAME
# rule, and keeping a second copy is how the panel came to have none (#3451 review).

# "Does this page have anything on it?" — 1 or 0. The URL alone can't say: an agent can open
# a blank page, write a report into it with browser_eval and print THAT, all at about:blank.
_PAGE_HAS_CONTENT_JS = "+!!(document.body && (document.body.innerText.trim() || document.body.children.length))"


# A stale/unknown `@eN` ref. The CLI (0.27.1 and 0.45.0, cli/src/native/element.rs) says `Unknown ref: eN`
# when the ref isn't in the current ref map (no snapshot issued it, or a newer snapshot replaced
# it), and `Could not locate element with role=… name=…` when the cached node is gone AND its
# role+name re-query found nothing (the page re-rendered). Raw, neither tells the model what to
# do, so jobCoach retried the dead ref; this says it.
_STALE_REF = re.compile(r"Unknown ref: @?(e\d+)|Could not locate element with role=")


def _explain_stale_ref(out: str) -> str:
    m = _STALE_REF.search(out)
    if not m:
        return out
    ref = f"@{m.group(1)}" if m.group(1) else "that @ref"
    return (f"Error: {ref} is stale or unknown — the page changed since the snapshot that issued "
            f"it. Run browser_snapshot again and use a fresh ref; for a form field, address it by "
            f"its visible LABEL instead (browser_form_read lists them), which survives re-renders.")


def _screenshot_result(text: str, target: Path) -> str:
    """Fit oversized Chrome captures for vision without rewriting the saved artifact."""
    from graph import image_limits

    # Use the actual capture dimensions: a running browser can predate a scale change.
    # Only decode the extra range a 2x capture adds over a safe 1x page. Leave larger
    # canvases to the normal omission guard, and ordinary screenshots to the SDK.
    attachment = {"path": str(target)}
    with target.open("rb") as capture:
        dims = image_limits.image_dimensions(capture.read(65536))
        cap = image_limits.MAX_DECODE_PIXELS
        if dims and cap < dims[0] * dims[1] <= 4 * cap:
            from PIL import Image

            side = image_limits.max_side()
            with Image.open(capture) as image:
                image.thumbnail((side, side), Image.Resampling.LANCZOS)
                buf = BytesIO()
                image.save(buf, format="PNG")
            attachment = {"b64": base64.b64encode(buf.getvalue()).decode(), "mime": "image/png"}
    return multimodal_tool_result(text, images=[attachment])


def get_browser_tools(cfg: dict | None, refresh_gaps=None, *, start_gap: bool = False, navigate=None):
    """Build the browser toolset.

    ``refresh_gaps`` (optional) re-probes the setup and re-reports the banner. It should
    return the ``preflight.Probe``, so the tools know whether a banner is ACTUALLY up
    (``register()`` passes a closure over ``preflight.report``). ``start_gap`` is what the
    boot probe found: without it, a banner raised at boot was never cleared if the operator
    fixed the setup before any call failed. Both are omitted in unit tests, where the tools
    stay host-free.
    """
    cfg = cfg or {}
    binary = str(cfg.get("binary") or "agent-browser")
    timeout = number(cfg, "timeout_s", 60.0, positive=True)
    # First use with no CLI anywhere → download the pinned build (see the module doc).
    autofetch = flag(cfg, "cli_autofetch", True)
    # Plugin-owned cap on the total bytes a single invocation may buffer. Untrusted page
    # content (get text/html, eval) can emit unbounded output that would otherwise pile up
    # in memory and flood the model's context window, so we read the pipes incrementally
    # and stop the child the moment the aggregate crosses the cap.
    # A non-positive/garbage configured value would make EVERY command fail "output
    # exceeded -1 bytes", so it falls back to the default rather than bricking the toolset.
    try:
        max_bytes = int(cfg.get("max_response_bytes", _DEFAULT_MAX_RESPONSE_BYTES))
    except (TypeError, ValueError):
        max_bytes = _DEFAULT_MAX_RESPONSE_BYTES
    if max_bytes <= 0:
        if cfg.get("max_response_bytes") not in (None, "", 0):
            log.warning("[agent_browser] ignoring max_response_bytes=%r (must be > 0); using %d",
                        cfg.get("max_response_bytes"), _DEFAULT_MAX_RESPONSE_BYTES)
        max_bytes = _DEFAULT_MAX_RESPONSE_BYTES
    # How the agent-browser SESSION is named per tool call (#4509). `shared` (default) keeps
    # one session for everyone — the console Browser panel and screencast follow it, so
    # changing the default would leave the operator's live view on an empty session; hence
    # opt-in. `per_session` derives a session from the calling chat so two chats driving the
    # browser at once don't share one page. Anything unrecognised falls back to `shared`.
    scope = str(cfg.get("session_scope") or "shared").strip().lower()
    # The action gate's categories (gate.py). `confirm_actions` is core's list now, never passed
    # to the CLI: a key that's ABSENT means the default (`submit`); an empty value means off.
    gated = gate.parse_categories(cfg.get("confirm_actions"))
    # The CLI daemon's idle reaper (runtime.idle_timeout_ms): per-chat browsers reap after
    # `idle_timeout_min`, the main session after `main_idle_timeout_min` (default never).
    chat_idle_ms = runtime.idle_timeout_ms(cfg, chat=True)
    main_idle_ms = runtime.idle_timeout_ms(cfg, chat=False)
    # browser_wait's cap: 25 s, and always below the subprocess timeout so the daemon reports
    # its own timeout before we kill the CLI (a killed CLI leaves the daemon still waiting).
    wait_cap_s = max(0.5, min(_WAIT_MAX_S, timeout - 2.0))
    # browser_screenshot's limits (_CAPTURE_TIMEOUT_S): the daemon's, then the subprocess's.
    capture_cap_s = max(0.5, min(_CAPTURE_TIMEOUT_S, timeout - 2.0))
    capture_proc_s = min(timeout, capture_cap_s + _CAPTURE_GRACE_S)
    # Page-derived output reaches the model inside the CLI's untrusted-content markers (see
    # boundaries.py); the bot-wall / sign-in-wall check after browser_open (walls.py).
    bounded = flag(cfg, "content_boundaries", True)
    detect_walls = flag(cfg, "detect_walls", True)

    def _serialized(fn):
        """Run the async tool ``fn`` while holding its session's lock (see above). The session
        name is resolved and pinned for the WHOLE call FIRST — in the event-loop thread, before
        any ``asyncio.to_thread`` — so the lock key and the CLI env (_run) agree on one name, and
        so per_session reads the injected ProtoAgentState before entering a worker thread."""
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            state = kwargs.pop("state", None)
            name = _resolve_session_name(scope, state)
            token = _SESSION_NAME.set(name)
            state_token = _CALL_STATE.set(state)
            try:
                async with _session_lock():
                    # Also the process-wide guard a plugin client on the SAME session takes
                    # (runner.guard): it runs in another thread or loop, which the asyncio lock
                    # can't see. Uncontended (the normal case — a client has its own session)
                    # this is one non-blocking acquire. Polled, not a blocking acquire in a worker
                    # thread: a cancelled turn must never leave the guard held.
                    guard, owner = runner.guard(name), object()
                    while not guard.try_acquire(owner):
                        await asyncio.sleep(_GUARD_POLL_S)
                    try:
                        return await fn(*args, **kwargs)
                    finally:
                        guard.release(owner)
            finally:
                _CALL_STATE.reset(state_token)
                _SESSION_NAME.reset(token)
        return wrapper

    # What the operator's banner currently says (seeded by the boot probe), and when each
    # direction last re-probed. See _recheck.
    gap = {"up": bool(start_gap), "fail_at": float("-inf"), "ok_at": float("-inf")}
    gap_lock = threading.Lock()
    # How many CLI launches have failed (missing/unstartable binary). browser_click's
    # no-change check reads it to skip its pre-click evals once the CLI is known gone.
    launch_failures = [0]

    def _recheck(*, failed: bool, force: bool = False) -> None:
        """Re-probe the setup when a call's outcome disagrees with the banner.

        * A FAILED call while no banner is up might be a new gap — but a missed click or a
          stale ``@ref`` exits non-zero too, so this direction runs at most once per
          ``_RECHECK_AFTER_FAILURE_S``. ``force`` bypasses that: ``FileNotFoundError`` is
          unambiguous.
        * A SUCCESSFUL call while a banner is up is evidence the setup was fixed — re-probe
          so the banner clears (rate-limited too, in case the probe still disagrees).

        The new state comes from the probe itself when ``refresh_gaps`` returns one, so a
        routine failure the probe finds harmless doesn't leave the tools marked broken.
        """
        now = time.monotonic()
        with gap_lock:
            if failed:
                if gap["up"] or (not force and now - gap["fail_at"] < _RECHECK_AFTER_FAILURE_S):
                    return
                gap["fail_at"] = now
            else:
                if not gap["up"] or now - gap["ok_at"] < _RECHECK_AFTER_SUCCESS_S:
                    return
                gap["ok_at"] = now
        result = None
        if callable(refresh_gaps):
            try:
                result = refresh_gaps()
            except Exception:  # noqa: BLE001 — a banner refresh must never fail a tool call
                log.exception("[agent_browser] refreshing the setup gap failed")
                return
        with gap_lock:
            # A probe says what the banner now shows; without one (no host), take the call's
            # outcome as the state.
            gap["up"] = bool(preflight.hint(result)) if isinstance(result, preflight.Probe) else failed

    def _launch_error(e: OSError) -> str:
        """Two problems raise from Popen and one of them is misleading: a binary that ISN'T
        there, and one that is but the kernel won't start — the npm launcher
        (`#!/usr/bin/env node`) with no node on this process's PATH raises the SAME
        FileNotFoundError, and a non-executable file raises PermissionError. "Install it"
        is the wrong advice for the second, so tell them apart."""
        found = preflight.resolve_binary(binary)
        if isinstance(e, FileNotFoundError) and not found:
            fetch = cli_fetch.fetch_state() if preflight.is_default(binary) else {}
            if fetch.get("state") == "fetching":
                return (f"Error: the {binary!r} CLI is still downloading (a slow connection) — it "
                        f"carries on in the background; try again in a minute. The console's setup "
                        f"banner shows its progress.")
            if fetch.get("state") == "failed":
                return (f"Error: {binary!r} isn't installed, and downloading it failed "
                        f"({str(fetch.get('error'))[:200]}). The console's setup banner has a Retry "
                        f"button; or install it yourself: `{preflight.INSTALL_HINT}`.")
            return (f"Error: {binary!r} not on PATH — install it: "
                    f"`{preflight.INSTALL_HINT}`. The console's setup banner now says so too.")
        reason = e.strerror or str(e) or e.__class__.__name__
        where = f" at {found}" if found else ""
        return (f"Error: {binary!r} was found{where} but could not be started ({reason}). If it's "
                f"the npm launcher script, its interpreter (node) isn't on this process's PATH — "
                f"point the plugin's `binary` setting at the native agent-browser binary, or put "
                f"node on PATH. The console's setup banner says so too.")

    def _run(*args: str, stdin: str | None = None, truncate: str = "",
             env_extra: dict | None = None, timeout_s: float | None = None) -> str:
        """Run `agent-browser <args>` and return stdout, or a readable error.

        The subprocess itself runs in ``runner.run`` (byte cap, process-group kill, bounded
        joins — shared with the plugin client). On overflow a call that passes
        ``truncate`` (a narrowing hint — the reading tools: snapshot, get text/html) then
        returns the FIRST part of stdout cut on a line boundary plus a marker naming that
        hint, while every other call keeps the bounded "output exceeded" error (a cut eval
        result would be unparseable JSON). On timeout the child is terminated. Either way the
        child is reaped — no zombies.

        `env_extra` is merged over the child's env for this one call (browser_wait's
        per-call AGENT_BROWSER_DEFAULT_TIMEOUT); it never touches os.environ. `timeout_s`, when
        given, replaces the plugin-wide subprocess timeout for this one call (browser_screenshot's
        shorter bound).

        `stdin`, when given, is fed to the child on its standard input — the path
        `browser_eval` takes so the JS goes to `agent-browser eval --stdin` rather than
        into argv, where a script over ~24K chars overruns Windows' 32,767-char
        command-line limit and CreateProcess rejects it before it runs (#3689). A feeder
        thread does the write so a script larger than the OS pipe buffer can't deadlock
        against the concurrent output drains.
        """
        # PATH > pinned path > the fetched CLI; on first use with none, the pinned download.
        exe = preflight.cli_for_run(binary, autofetch=autofetch,
                                    on_done=refresh_gaps if callable(refresh_gaps) else None)
        # Every call pins the CLI's daemon session to THIS call's resolved name through a COPY
        # of the env (runtime.cli_env) — never a mutation of os.environ, which is
        # process-global and would race across concurrent sessions. Both scopes: leaving it
        # to inheritance put every instance on the machine on the CLI's one "default" Chrome.
        limit = timeout if timeout_s is None else timeout_s
        session = _session_key()
        is_chat = scope == "per_session" and session != _shared_session_name()
        child_env = runtime.cli_env(session, chat_idle_ms if is_chat else main_idle_ms)
        # The subprocess mechanics — byte cap, process-group kill, bounded joins, the stdin
        # feeder — live in runner.run, shared with the plugin client (client.py).
        res = runner.run([exe, *args], env={**child_env, **env_extra} if env_extra else child_env,
                         timeout=limit, max_bytes=max_bytes, stdin=stdin)
        if res.launch_error is not None:
            # Surface it to the OPERATOR too, not just into the model's loop: the console
            # showed `warnings: []` while every browser call failed, which is the gap the
            # setup-gap seam exists for.
            launch_failures[0] += 1
            _recheck(failed=True, force=True)
            return _launch_error(res.launch_error)
        out_bytes, err_bytes = res.out, res.err
        timed_out, overflow = res.timed_out, res.overflow

        if timed_out:
            return f"Error: `agent-browser {' '.join(args)}` timed out after {limit:g}s"
        if overflow:
            if truncate and out_bytes.strip():
                _recheck(failed=False)
                return _truncated(out_bytes, truncate)
            return f"Error: output exceeded {max_bytes} bytes (truncated)"
        out = out_bytes.decode("utf-8", "replace").strip()
        if res.returncode != 0:
            err = (err_bytes.decode("utf-8", "replace") or out or "").strip()
            # A non-zero exit can ALSO be a setup gap the boot-time preflight didn't catch
            # — most often "the CLI is here but has no Chrome to drive", which never raises
            # FileNotFoundError. Re-probe so that banner appears (and clears) mid-session
            # too, instead of only on the CLI-missing path.
            _recheck(failed=True)
            # A `profile` dir another browser holds: the cause sits past the 500-char cut in
            # Chrome's long stderr, so name it and the fix (runtime.profile_in_use_error).
            if (locked := runtime.profile_in_use_error(err, cfg, session)):
                return locked
            return f"Error: `agent-browser {' '.join(args)}` failed: {err[:500]}"
        _recheck(failed=False)  # a clean run is evidence the setup works — clear any banner
        return out or "(ok)"

    def _truncated(data: bytes, hint: str) -> str:
        """The first part of an over-cap output, cut at its last line break (so a snapshot
        doesn't end mid-line) and marked as cut — unless that break is in the first half (one
        huge text line), where dropping the line would drop most of the content; then it is cut
        at the cap, never mid-UTF-8-character. The rest was never read — reading stopped at
        the cap — so its size is unknown."""
        cut = data.rfind(b"\n")
        if cut >= len(data) // 2:
            data = data[:cut]
        text = data.decode("utf-8", "ignore").rstrip()
        # A cut --content-boundaries output lost its closing marker with the rest: close the
        # block (same nonce) so the truncation note below sits OUTSIDE the page data.
        text = boundaries.close_cut(text)
        return (f"{text}\n…[truncated: output passed the {max_bytes}-byte cap and the rest was "
                f"not read; narrow it with {hint}]")

    async def _ab(*args: str, stdin: str | None = None, truncate: str = "",
                  env_extra: dict | None = None, timeout_s: float | None = None) -> str:
        out = await asyncio.to_thread(_run, *args, stdin=stdin, truncate=truncate, env_extra=env_extra,
                                      timeout_s=timeout_s)
        return _explain_stale_ref(out) if out.startswith("Error:") else out

    async def _page(*args: str, stdin: str | None = None, truncate: str = "") -> str:
        """``_ab`` for a call whose output is PAGE DATA bound for the model: with
        ``content_boundaries`` on, the CLI wraps it in its untrusted-content markers. Internal
        evals the form parsers read never come through here (a wrapped eval isn't JSON)."""
        if bounded:
            return await _ab(boundaries.FLAG, *args, stdin=stdin, truncate=truncate)
        return await _ab(*args, stdin=stdin, truncate=truncate)

    def _wall_message(wall) -> str:
        """The wall's handoff, plus how to open the panel for a caller that can (browser_show's
        own conditions); a subagent, an unattended turn or a per-chat browser isn't told to."""
        text = walls.message(wall)
        if (navigate is not None and "Browser panel" in text and _session_key() == _shared_session_name()
                and gate.interrupt_context(_CALL_STATE.get())[0]):
            text += " Call browser_show to open that panel for them."
        return text

    async def _wall_check(opened: str, url: str) -> str:
        """Post-process a ``browser_open`` result: a bot check / block page / sign-in wall that
        answered instead of the site becomes an ``Error: blocked by …`` handoff (walls.py). A
        TRANSIENT wall (a JS challenge) is re-probed ``_WALL_RECHECKS`` times first; one that
        clears reports the page it cleared to. An unreadable probe leaves the result as it was."""
        if not detect_walls or not url:
            return opened
        if opened.startswith("Error:"):
            wall = walls.classify_failure(opened, url)
            return _wall_message(wall) if wall else opened
        for attempt in range(_WALL_RECHECKS + 1):
            probe = walls.parse_probe(await _ab("eval", "--stdin", stdin=walls.PROBE_JS))
            if probe is None:
                return opened
            wall = walls.classify(probe, url)
            if wall is None:
                return opened if attempt == 0 else f"✓ {probe.get('title') or ''}\n  {probe.get('url') or url}"
            if not wall.transient or attempt == _WALL_RECHECKS:
                return _wall_message(wall)
            await asyncio.sleep(_WALL_RECHECK_S)
        return opened  # unreachable: the loop always returns

    _bad_operand = bad_operand  # runtime.bad_operand — shared with the panel's /nav route

    async def _css_safe(selector: str) -> str:
        """``selector``, or ``[id="…"]`` when it is a ``#…`` id holding CSS-special characters
        (``#input-candidate.name-3``) that matches nothing as CSS but names an element's exact
        id — decided in the page (see ``forms.id_probe_target``). Plain selectors cost nothing;
        a probe that fails leaves the selector as given, so the CLI's own error still speaks."""
        sel = selector.strip()
        if bad_operand(selector=sel):  # belt and braces: never hand a flag-shaped value to argv
            return selector
        raw_id = forms.id_probe_target(sel)
        if not raw_id:
            return sel
        out = await _ab("eval", "--stdin", stdin=forms.id_probe_js(sel, raw_id))
        return forms.id_attr_selector(raw_id) if forms.parse_id_probe(out) == "id" else sel

    async def _resolve_field(selector: str, *, group_ok: bool = False) -> tuple[str, str]:
        """Resolve a model-supplied locator to a selector the CLI can act on THIS call.

        A ``@eN`` ref or a CSS selector passes straight through to the CLI unchanged (so a
        snapshot ref keeps working exactly as before); a visible LABEL is re-resolved in the
        page on every call via the shared ``forms`` resolver — the one copy of the locator
        logic — so label addressing survives the re-renders that make an ``@eN`` ref go stale.

        Returns ``(selector, "")`` on success, or ``("", "Error: …")`` with a ready-to-return
        message: a flag-shaped operand, an eval/CLI failure, or a label that matches no field
        (closest candidates) or more than one (the ambiguous matches — never a guess).
        """
        # A flag-shaped operand is refused before ANY subprocess — the eval resolver included
        # — exactly as the direct-to-CLI path did.
        if (bad := _bad_operand(selector=selector)):
            return "", bad
        kind = forms.classify(selector)
        if kind == "ref":
            return selector.strip(), ""
        if kind == "css":
            return await _css_safe(selector), ""
        out = await _ab("eval", "--stdin", stdin=forms.resolve_js(selector))
        if out.startswith("Error:"):
            return "", out
        match = forms.resolve_target(selector, forms.parse_resolve(out), group_ok=group_ok)
        return ("", match.error) if not match.ok else (match.selector, "")

    # ── the action gate (gate.py) ────────────────────────────────────────────────────────
    # Each hook below costs NOTHING unless a category that can apply to its verb is gated by the
    # operator or wanted by a plugin policy; then it resolves the real target (1-2 CLI calls; a
    # ref the probe can't line up costs 2 more) and asks the operator through an approval card.
    def _wants(verb: str) -> frozenset:
        return gate.VERB_CATEGORIES.get(verb, frozenset()) & (gated | gate.policy_categories())

    async def _page_url() -> str:
        out = await _ab("get", "url")
        return "" if out.startswith("Error:") else (out.splitlines() or [""])[0].strip()

    async def _target_of(sel: str) -> gate.Target | None:
        """What a click on ``sel`` (a ref or CSS, already label-resolved) will hit."""
        if not forms.is_ref(sel):
            return gate.parse_probe(await _ab("eval", "--stdin", stdin=gate.probe_js("css", selector=sel)), "css")
        # A ref is the CLI's: ask it for the box, then name what sits at the box centre — where
        # the CLI's click lands.
        box_out = await _ab("--json", "get", "box", sel)
        if box_out.startswith("Error:"):
            return None  # an unknown ref / no browser / no CLI: the action fails the same way
        box = gate.parse_box(box_out)
        probe = None
        if box is not None:
            probe = gate.parse_probe(await _ab("eval", "--stdin", stdin=gate.probe_js("point", box=box)), "point")
            if probe is not None and probe.found:
                return probe
        # Frame / overlay / off-screen: decide by what the CLI says the ref is.
        text = await _ab("get", "text", sel)
        type_attr = await _ab("get", "attr", sel, "type")
        if text.startswith("Error:") and type_attr.startswith("Error:"):
            return None  # the ref doesn't resolve — the action itself will fail the same way
        return gate.fallback_target(text, type_attr, page_url=probe.page_url if probe else "",
                                    note=(probe.note if probe else "no-box"))

    async def _enforce(verb: str, verdict: gate.Verdict, *, tool: str, selector: str = "", key: str = "",
                       target: gate.Target | None = None, page_url: str = "") -> str | None:
        """Core verdict → plugin policies → approval. ``None`` = go ahead; else the Error to return."""
        page_url = page_url or (target.page_url if target else "")
        action = {"tool": tool, "verb": verb, "selector": selector, "key": key, "page_url": page_url,
                  "target": target.to_dict() if target else None}
        decision = gate.decide(gated, action, verdict)
        if decision.kind == gate.ALLOW:
            return None
        if decision.kind == gate.DENY:
            return gate.denied_by_policy(decision.description, decision.reason)
        return gate.ask(decision, _CALL_STATE.get(), tool=tool, selector=selector, page_url=page_url)

    async def _gate_click(sel: str, shown: str) -> str | None:
        if not _wants("click"):
            return None
        target = await _target_of(sel)
        return await _enforce("click", gate.classify_click(target), tool="browser_click", selector=shown, target=target)

    def _capture_timed_out(out: str) -> bool:
        """Did a capture fail by running out of time (ours, the daemon's or the CLI's IPC read)?"""
        low = out.lower()
        return "timed out" in low or "timeout" in low or display._READ_TIMEOUT.lower() in low

    async def _capture_stuck(verb: str, tried_full: bool) -> str:
        """The fast, explained error for a capture of a live page that didn't finish (#5971)."""
        # Best-effort: what the page is doing now. Bounded short; any failure just drops it.
        seen = await _ab("eval", "--stdin", stdin=_CAPTURE_PROBE_JS, timeout_s=min(timeout, 5.0))
        seen = (seen.splitlines() or [""])[0].strip().strip('"')
        state = f" The page reports: {seen}." if seen and not seen.startswith("Error:") and len(seen) < 200 else ""
        what = ("the full-page capture and the viewport-only retry both" if tried_full
                else "the capture")
        return (f"Error: browser_{verb} did not finish: {what} ran past the {capture_cap_s:g}s "
                "screenshot limit, so nothing was saved (any existing file with that name is "
                "unchanged). The browser and page are still alive — this is the page, not a "
                "crash. Likely it was waiting on web fonts still loading, running animations, or "
                f"(for full_page) a very tall page.{state} Read the page with browser_get_text "
                "or browser_eval instead; to try another capture, wait for the page to settle "
                "(browser_wait) and call browser_screenshot without full_page.")

    async def _capture(verb: str, path: str, default_name: str, *, view: bool = False,
                       pre: tuple = (), post: tuple = (), bounded_time: bool = False) -> str:
        """Run a file-producing command (``screenshot`` / ``pdf``) inside the fence.

        The fence is resolved BEFORE the subprocess, so a rejected path never reaches
        Chrome, and the tool reports the absolute file on success — the handoff the artifact
        plugin's ``save_file_artifact`` takes.

        **"Saved to …" means THIS call's bytes are on disk, and the previous file is never
        at risk.** The CLI writes a short temp name beside the target (``storage.temp_path_for``);
        only a finished, non-empty temp is swapped into place with one ``os.replace``, and on
        any failure — including the turn being cancelled — just the temp is dropped. So:

        * a run that exits 0 having written nothing (or zero bytes) is an error, and any
          previous file with that name is untouched;
        * a cancelled turn or a ``kill -9`` can leave at most a disposable temp (swept by the
          next prune once it's an hour old) — never a missing target;
        * two exports racing for one name: the last to FINISH wins, and neither deletes the
          other's output;
        * the target is marked in flight, so a concurrent capture's prune can't take it.

        A blank page is refused up front: with nothing open the CLI still exits 0 and prints a
        blank ~860-byte PDF of ``about:blank``. But ``about:blank`` isn't necessarily EMPTY —
        an agent can write a report into it with ``browser_eval`` — so the check is on the
        page's content, and the URL only decides whether that check is needed.

        ``bounded_time`` (browser_screenshot, #5971): the run gets the short capture limit
        (``_CAPTURE_TIMEOUT_S``) instead of the plugin-wide one; a timed-out ``--full`` capture is
        retried once viewport-only (saved with a note saying so), and a capture that still times
        out returns a fast, explained error. Each attempt keeps the guarantees above.
        """
        try:
            target = await asyncio.to_thread(
                storage.resolve_capture_path, path,
                default_name=storage.unique_default_name(default_name),
            )
        except ValueError as e:
            return f"Error: {e}"
        except Exception as e:  # noqa: BLE001 — an unwritable store informs the loop
            return f"Error: could not prepare a capture directory: {e}"

        current = await _ab("get", "url")
        if current.startswith("Error:"):
            return current
        if (current.splitlines() or [""])[0].strip() == "about:blank":
            has = await _ab("eval", "--stdin", stdin=_PAGE_HAS_CONTENT_JS)
            if (has.splitlines() or [""])[0].strip() != "1":
                return ("Error: the page is blank (about:blank, with nothing on it), so there is "
                        "nothing to capture. Open a page with browser_open first. If you have HTML "
                        "rather than a URL, open it as a data:text/html,… URL (URL-encoded) or save "
                        "it to a file and open its file:// URL — or write it into this blank page "
                        f"with browser_eval — then call browser_{verb} again.")

        # A timed-out full-page capture gets ONE viewport-only retry (bounded_time only).
        attempts = [post]
        if bounded_time and "--full" in post:
            attempts.append(tuple(a for a in post if a != "--full"))
        limits = ({"env_extra": {"AGENT_BROWSER_DEFAULT_TIMEOUT": str(int(capture_cap_s * 1000))},
                   "timeout_s": capture_proc_s} if bounded_time else {})
        fell_back = False
        with storage.in_flight(target):
            for i, opts in enumerate(attempts):
                temp = storage.temp_path_for(target)
                try:
                    # `pre` = global flags before the verb (--annotate), `post` = verb options (--full).
                    out = await _ab(*pre, verb, *opts, str(temp), **limits)
                except BaseException:
                    # Cancelled mid-capture: the target was never touched. Drop our temp; if the
                    # CLI writes it after we've gone, the next prune sweeps the orphan.
                    storage.discard(temp)
                    raise
                failed = out.startswith("Error:")
                size = -1
                if not failed:
                    try:
                        size = temp.stat().st_size
                    except OSError:
                        size = -1
                    if size <= 0:
                        failed = True
                        out = (f"Error: `agent-browser {verb}` reported success but wrote "
                               f"{'an empty file' if size == 0 else 'no file'}, so nothing was saved"
                               f"{' and ' + target.name + ' is unchanged' if target.exists() else ''}. "
                               f"Check the page with browser_snapshot (or browser_open a URL), then retry.")
                if not failed:
                    break
                storage.discard(temp)
                timed_out = bounded_time and _capture_timed_out(out)
                if timed_out and i + 1 < len(attempts):
                    fell_back = True
                    continue
                explained = display.explain_capture_timeout(out, verb)
                if explained != out or not timed_out:
                    return explained  # the Mac's sleeping display, or a non-timeout failure
                return await _capture_stuck(verb, fell_back)
            try:
                storage.commit(temp, target)
            except OSError as e:
                storage.discard(temp)
                return f"Error: could not save {target.name}: {e}"
        await asyncio.to_thread(storage.prune_captures, keep=target)
        note = ""
        if size > storage.ARTIFACT_BLOB_LIMIT_BYTES:
            # Say it HERE: save_file_artifact would reject it, and the agent would have no
            # way to connect that refusal back to this capture.
            note = (f"\nNote: {size // (1024 * 1024)} MB exceeds save_file_artifact's default "
                    f"{storage.ARTIFACT_BLOB_LIMIT_BYTES // (1024 * 1024)} MB limit — raise the "
                    f"artifact plugin's max_blob_kb, or capture a smaller page.")
        body = f"{out}\nSaved to {target}" if out and out != "(ok)" else f"Saved to {target}"
        if fell_back:
            body += (f"\nNote: the full-page capture timed out (it ran past the {capture_cap_s:g}s "
                     "screenshot limit — likely a very tall page, fonts still loading or running "
                     "animations), so a viewport-only capture was saved instead.")
        if view:
            try:
                return await asyncio.to_thread(_screenshot_result, body + note, target)
            except Exception as e:  # noqa: BLE001 — the capture is already saved
                log.warning("Could not attach screenshot for viewing: %s", e)
        return body + note

    # ── navigation ────────────────────────────────────────────────────────────
    @tool
    @_serialized
    async def browser_open(url: str = "", *, state: Annotated[Any, InjectedState] = None) -> str:
        """Launch the browser (or navigate the current session) to `url`; blank opens
        about:blank. Start every browsing task here. A bot check or sign-in wall returns
        `Error: blocked by …` — hand it to the user, don't work around it."""
        # The configured runtime options (headed/profile/device/allowed_domains/stealth/...) are
        # applied here, where the session launches.
        if (bad := _bad_operand(url=url)):
            return bad
        flags = launch_flags(cfg)
        # On a Mac whose display is asleep, a browser launched now can never capture
        # (display.py). Wake the display first; it's a no-op when it's on or off macOS.
        await asyncio.to_thread(display.wake_if_asleep)
        if not url:
            return await _ab(*flags, "open")
        return await _wall_check(await _ab(*flags, "open", url), url)

    @tool
    @_serialized
    async def browser_back(*, state: Annotated[Any, InjectedState] = None) -> str:
        """Navigate back in history."""
        return await _ab("back")

    @tool
    @_serialized
    async def browser_forward(*, state: Annotated[Any, InjectedState] = None) -> str:
        """Navigate forward in history."""
        return await _ab("forward")

    @tool
    @_serialized
    async def browser_reload(*, state: Annotated[Any, InjectedState] = None) -> str:
        """Reload the current page."""
        return await _ab("reload")

    # ── perception ────────────────────────────────────────────────────────────
    @tool
    @_serialized
    async def browser_snapshot(full: bool = False, scope: str = "", depth: int = 0, *,
                               state: Annotated[Any, InjectedState] = None) -> str:
        """List the page's interactive elements (fields, buttons, links, headings) with `@eN`
        refs — call before acting; the action tools target these refs. Body text is omitted:
        read content with `browser_get_text`. `full=true`: the whole tree incl. text (large).
        `scope`: CSS selector to limit it to; `depth`: max tree depth (0 = no limit)."""
        # Default is `snapshot -i -c` (interactive + compact): 5-8x smaller than the bare full
        # tree on real pages (Wikipedia article 381 KB -> 71 KB; a Greenhouse application
        # 23.8 KB -> 2.8 KB) with every form field, button, link and heading still carrying its
        # ref. `--urls` is not default: it more than doubles a link-heavy page (71 -> 184 KB).
        if (bad := _bad_operand(scope=scope)):
            return bad
        if depth < 0:
            return "Error: depth must be 0 (no limit) or a positive number of levels."
        argv = ["snapshot"] if full else ["snapshot", "-i", "-c"]
        if scope.strip():
            argv += ["-s", await _css_safe(scope)]
        if depth:
            argv += ["-d", str(int(depth))]
        return await _page(*argv, truncate="browser_snapshot(scope=<CSS selector>) or depth=")

    @tool
    @_serialized
    async def browser_get_text(selector: str = "body", *, state: Annotated[Any, InjectedState] = None) -> str:
        """Get the visible text of an element (`@eN` ref or CSS selector; default the whole
        `body`) — use it to read page content."""
        if (bad := _bad_operand(selector=selector)):
            return bad
        return await _page("get", "text", await _css_safe(selector),
                           truncate="browser_get_text(selector=<a narrower CSS selector or @ref>)")

    @tool
    @_serialized
    async def browser_get_html(selector: str = "", *, state: Annotated[Any, InjectedState] = None) -> str:
        """Get the HTML of an element (a `@eN` ref or CSS selector), or the page."""
        if (bad := _bad_operand(selector=selector)):
            return bad
        hint = "browser_get_html(selector=<a narrower CSS selector or @ref>)"
        if not selector:
            return await _page("get", "html", truncate=hint)
        return await _page("get", "html", await _css_safe(selector), truncate=hint)

    @tool
    @_serialized
    async def browser_get_value(selector: str, *, state: Annotated[Any, InjectedState] = None) -> str:
        """Get a form field's current value. Address it by visible LABEL, `@eN` ref, or CSS
        selector. For a whole-form view prefer `browser_form_read`."""
        # A LABEL is re-resolved in the page each call, so it survives re-renders.
        sel, err = await _resolve_field(selector)
        return err or await _ab("get", "value", sel)

    @tool
    @_serialized
    async def browser_form_read(scope: str = "", *, state: Annotated[Any, InjectedState] = None) -> str:
        """Read every form field in ONE call (JSON: label, kind, name, id, required, committed
        value, options) — use before filling a form and to verify it after. The labels it
        returns are what the other form tools address by. `scope`: optional CSS selector or
        visible container label (not a `@eN` ref); blank = whole page."""
        # Field details for maintainers: `kind` is text/textarea/email/tel/number/native-select/
        # combobox/checkbox/radio-group/file/other; `value` is the COMMITTED value (a react-select
        # combobox's rendered selection, not half-typed search text; a radio group's checked label; a
        # file input's attached filename); `options` appear where they live in the DOM (native-select /
        # radio-group). Label addressing is re-resolved in the page on every call, so it survives the
        # re-renders that make a `browser_snapshot` `@eN` ref go stale. The web-browse skill carries the
        # full form-filling workflow.
        # scope is embedded in the eval script (stdin), never an argv element, so it needs no
        # argv-option guard — but a snapshot @ref can't be resolved inside an eval, so say so
        # rather than silently reading the whole page.
        if scope and forms.is_ref(scope):
            return ("Error: browser_form_read can't scope by a @ref — those are resolved by the "
                    "CLI, not in the page. Pass a CSS selector or a visible container label, or "
                    "leave scope blank to read the whole page.")
        out = await _page("eval", "--stdin", stdin=forms.read_form_js(scope))
        if out.startswith("Error:"):
            return out
        # Parse the JSON inside the markers, then re-wrap the rendered fields in the same ones.
        inner, marker = boundaries.unwrap(out)
        rendered = forms.render_form_read(inner, scope)
        return boundaries.rewrap(rendered, marker) if bounded else rendered

    @tool
    @_serialized
    async def browser_wait(selector: str = "", text: str = "", url: str = "", load: str = "",
                           js: str = "", timeout_s: float = 0, *,
                           state: Annotated[Any, InjectedState] = None) -> str:
        """Wait until ONE condition holds — use instead of sleeps or browser_eval polling loops:
        `selector` (CSS) is visible, `text` appears on the page, the URL contains `url`, `load`
        state (`load`/`domcontentloaded`/`networkidle`) is reached, or JS expression `js` is
        truthy (e.g. `!document.querySelector('.spinner')` for "gone"). `timeout_s`: default and
        max ~25s."""
        given = {k: v for k, v in (("selector", selector), ("text", text), ("url", url),
                                   ("load", load), ("js", js)) if str(v).strip()}
        if len(given) != 1:
            return ("Error: browser_wait takes exactly ONE of selector, text, url, load, js "
                    f"(got {', '.join(given) or 'none'}).")
        if (bad := _bad_operand(**given)):
            return bad
        try:
            requested = float(timeout_s or 0)
        except (TypeError, ValueError):
            return "Error: timeout_s must be a number of seconds."
        if requested < 0:
            return "Error: timeout_s must be positive (or 0 for the default)."
        secs = min(requested, wait_cap_s) if requested else wait_cap_s
        ms = str(max(100, int(secs * 1000)))
        if selector:
            if forms.is_ref(selector):
                return ("Error: browser_wait's selector is CSS (the CLI checks it in-page), not a "
                        "@ref — pass a CSS selector, or wait for its text with text=.")
            if selector.strip().isdigit():
                return ("Error: a bare number would be a fixed sleep — wait for a selector, text, "
                        "url, load state or js condition instead.")
            argv = ["wait", await _css_safe(selector)]
        elif text:
            argv = ["wait", "--text", text, "--timeout", ms]
        elif url:
            # CLI 0.27.1 matches `location.href.includes(url)` (a plain substring still matches on 0.45.0) — a plain substring, despite the
            # README's `**/dash` example — so a glob would never match. Strip edge globs; refuse
            # an inner one rather than wait the full timeout for nothing.
            pat = url.strip().strip("*")
            if "*" in pat or not pat:
                return ("Error: url is a plain substring of the page URL (no wildcards) — e.g. "
                        "url=\"/dashboard\".")
            if (bad := _bad_operand(url=pat)):
                return bad
            argv = ["wait", "--url", pat]
        elif load:
            if load.strip() not in _LOAD_STATES:
                return "Error: load must be one of: load, domcontentloaded, networkidle."
            argv = ["wait", "--load", load.strip()]
        else:
            argv = ["wait", "--fn", js]
        # Every wait carries an explicit timeout. The daemon's own default (30 s) EQUALS the CLI's
        # IPC read timeout, so an un-timed wait that never succeeds makes the CLI retry it 5x and
        # queues ~2.5 min of waits on the session (seen live). Only `--text` takes `--timeout`;
        # the other forms take the CLI's AGENT_BROWSER_DEFAULT_TIMEOUT, which it injects into the
        # command. That env var ALSO sets the default of a daemon the CLI launches, so make sure
        # the daemon is up first (`get url` starts it with the normal env).
        current = await _ab("get", "url")
        if current.startswith("Error:"):
            return current
        # No content-boundaries flag: a wait prints only the condition it was GIVEN (`waited
        # text "…"`, the selector, the url pattern), never page data (actions.rs handle_wait).
        out = await _ab(*argv, env_extra={"AGENT_BROWSER_DEFAULT_TIMEOUT": ms})
        if out.startswith("Error:") and ("timed out" in out.lower() or "timeout waiting" in out.lower()):
            what = next(iter(given))
            return (f"Error: waited {int(ms) / 1000:g}s for {what}={given[what]!r} and it didn't "
                    "happen. Check the page with browser_snapshot (or browser_get_text) before "
                    "waiting again.")
        return out

    # ── interaction ───────────────────────────────────────────────────────────
    @tool
    @_serialized
    async def browser_click(selector: str, js_fallback: bool = False, *, state: Annotated[Any, InjectedState] = None) -> str:
        """Click an element by visible LABEL (form fields), `@eN` ref, or CSS selector (buttons/
        links: ref or CSS). The result tells you when nothing on the page changed.
        Set `js_fallback=true` only when a click reports success but the
        page visibly does nothing: it re-clicks in-page only if the page looks unchanged, so an
        action with no visible effect (e.g. a background request) can run twice. `js_fallback`
        works with a `@eN` ref, a LABEL or CSS; a ref must be on screen (else scroll it into
        view, then take a fresh browser_snapshot)."""
        # js_fallback mechanics: fingerprint the page, do the normal CLI click, re-fingerprint, and only
        # if nothing changed dispatch an in-page click (bubbling mousedown/mouseup + el.click()), reported
        # as `(JS fallback)`. Motivating cases: the Greenhouse "Enter manually" button, and Square's
        # MARKET-ROW custom-element options — controls that ignore a synthetic click.
        # The default (js_fallback off) reports unchanged state after one CLI click. Labels are re-resolved in the page
        # each call, so they survive re-renders.
        # A @ref is the CLI's handle — "@e5" is invalid CSS in-page — so for the fallback it is first
        # resolved to the in-page element: the CLI's `get box` for the ref, then an in-page hit-test
        # of the box centre that marks the element `data-ab-click="<token>"` (forms.tag_ref_target_js).
        # The fingerprint and the in-page dispatch address that marker; the CLI click still uses the
        # ref. A ref that can't be lined up (off-screen / covered / mismatched) is an Error — never a
        # fallback reported that didn't run.
        sel, err = await _resolve_field(selector)
        if err:
            return err
        launches_failed = launch_failures[0]
        if (blocked := await _gate_click(sel, selector)):
            return blocked
        if not js_fallback:
            if launch_failures[0] != launches_failed:
                # The gate's probe could not even start the CLI: one click attempt, no cascade.
                return await _ab("click", sel)
            return await _plain_click(sel, selector)
        in_page = sel
        if forms.is_ref(sel):
            in_page, err = await _tag_ref(sel, selector)
            if err:
                return err
        # Fingerprint → CLI click → re-fingerprint. Only a click that moved NOTHING (and whose
        # fingerprints we could actually read) earns the in-page dispatch; see fingerprint_changed.
        before = await _ab("eval", "--stdin", stdin=forms.fingerprint_js(in_page))
        clicked = await _ab("click", sel)
        if clicked.startswith("Error:"):
            return clicked            # the CLI click itself failed — nothing to fall back from
        after = await _ab("eval", "--stdin", stdin=forms.fingerprint_js(in_page))
        if forms.fingerprint_changed(before, after):
            return clicked            # the click DID something (or we can't tell) — no second click
        dispatched = await _ab("eval", "--stdin", stdin=forms.js_click_js(in_page))
        return forms.render_js_click(dispatched, selector, clicked)

    async def _plain_click(sel: str, shown: str) -> str:
        in_page = sel
        if forms.is_ref(sel):
            launches_failed = launch_failures[0]
            in_page, _ = await _tag_ref(sel, shown)
            if launch_failures[0] != launches_failed:
                return await _ab("click", sel)  # the CLI is gone: no fingerprints to compare
            # A failed tag still permits page-level comparison (empty selector).
        script = forms.fingerprint_js(in_page, require_target=bool(in_page))

        async def fingerprint() -> str:
            out = await _ab("eval", "--stdin", stdin=script)
            try:
                data = forms.loads(out)
            except (ValueError, TypeError):
                return ""  # Includes empty stdout, which the runner renders as "(ok)".
            return out if isinstance(data, dict) and "n" in data else ""

        before = await fingerprint()
        clicked = await _ab("click", sel)
        if clicked.startswith("Error:") or not before:
            return clicked
        # Give asynchronous handlers time to react; stop as soon as anything changes.
        for delay in (0.3, 0.3, 0.4):
            await asyncio.sleep(delay)
            after = await fingerprint()
            if forms.fingerprint_changed(before, after):
                return clicked
        return (f"Clicked {shown}, but nothing on the page changed "
                "(no new elements, focus, URL or selection change). "
                "If you expected a change, retry with js_fallback=true.")

    _REF_TAG_WHY = {
        "offscreen": "its box is off-screen (or has no size)",
        "not-found": "nothing in the page sits at its box",
        "mismatch": "the element at its box centre is not the ref's element (an overlay or another "
                    "element covers it)",
    }

    async def _tag_ref(ref: str, shown: str) -> tuple[str, str]:
        """Resolve a ``@eN`` ref to its in-page element for the JS fallback: the CLI's box for
        the ref, then ``forms.tag_ref_target_js`` marks the element there. Returns
        ``(marker_selector, "")`` or ``("", "Error: …")`` — a stale ref keeps its stale-ref
        message (``_ab`` explains it)."""
        box_out = await _ab("--json", "get", "box", ref)
        if box_out.startswith("Error:"):
            return "", box_out
        box = gate.parse_box(box_out)
        if box is None:
            stale = _explain_stale_ref("Error: " + box_out)
            if stale != "Error: " + box_out:
                return "", stale
            return "", (f"Error: browser_click couldn't read {shown}'s position, so its JS fallback "
                        "did not run (no click was made). Run browser_snapshot again and retry with "
                        "a fresh ref, or pass the element's visible LABEL or a CSS selector.")
        token = secrets.token_hex(6)
        tagged = await _ab("eval", "--stdin", stdin=forms.tag_ref_target_js(box, token))
        if tagged.startswith("Error:"):
            return "", tagged
        ok, reason = forms.parse_ref_tag(tagged)
        if ok:
            return forms.ref_click_selector(token), ""
        why = _REF_TAG_WHY.get(reason, f"the in-page lookup failed ({reason})")
        return "", (f"Error: browser_click couldn't run its JS fallback on {shown}: {reason} — {why}. "
                    "No click was made. Scroll it into view (browser_press PageDown/PageUp, or "
                    "browser_eval with window.scrollBy), then take a fresh browser_snapshot and "
                    "retry with the new ref.")

    @tool
    @_serialized
    async def browser_fill(selector: str, text: str, *, state: Annotated[Any, InjectedState] = None) -> str:
        """Clear a field and fill it with `text`. Address it by visible LABEL, `@eN` ref, or CSS
        selector; a label matching zero or several fields is an error (see `browser_form_read`)."""
        # A LABEL is re-resolved in the page each call, so it survives re-renders.
        if (bad := _bad_operand(text=text)):
            return bad
        sel, err = await _resolve_field(selector)
        if err:
            return err
        filled = await _ab("fill", sel, text)
        if filled.startswith("Error:"):
            return filled
        # Read the value back (#4954 eval: a GitLab email went blank and only the final verify saw
        # it). A widget that reformats (phone masks, thousands separators) still passes — see
        # forms.fill_matches; an element with no readable value (contenteditable) keeps the CLI result.
        actual = await _ab("get", "value", sel)
        if actual == "(ok)" and text != "(ok)":
            actual = ""          # _run's stand-in for empty output: the field reads blank
        if actual.startswith("Error:") or forms.fill_matches(text, actual):
            return filled
        return (f"Error: {selector} reads {actual[:200]!r} after filling {text[:200]!r} — the page "
                "rejected or rewrote the value. Check it with browser_form_read.")

    @tool
    @_serialized
    async def browser_type(selector: str, text: str, *, state: Annotated[Any, InjectedState] = None) -> str:
        """Type `text` into a field without clearing it. Address it by visible LABEL, `@eN` ref,
        or CSS selector."""
        if (bad := _bad_operand(text=text)):
            return bad
        sel, err = await _resolve_field(selector)
        if err:
            return err
        # A newline types an Enter, which can submit the form (gate: submit).
        if ("\n" in text or "\r" in text) and _wants("type"):
            target = await _target_of(sel)
            if (blocked := await _enforce("type", gate.classify_type(text, target), tool="browser_type",
                                          selector=selector, target=target)):
                return blocked
        return await _ab("type", sel, text)

    @tool
    @_serialized
    async def browser_select(field: str, option_text: str, *, state: Annotated[Any, InjectedState] = None) -> str:
        """Set a choice field to the option whose visible text is `option_text`, and verify it:
        native `<select>`, react-select combobox, phone country picker, a radio or checkbox GROUP
        (field = the question; ticks that option, never unticks), or an AUTOCOMPLETE text box
        (types it, picks the matching suggestion). Use it for every dropdown instead of
        `browser_fill`/type+Enter. `field`: visible LABEL or CSS, NOT a `@eN` ref. Match is
        case-insensitive: exact, else a UNIQUE prefix; `A|B|C` tries alternatives in order.
        No/ambiguous match lists the options and changes nothing. PHONE: select the country
        BEFORE you `browser_fill` the number."""
        # Matching is whitespace-collapsed. The combobox is cleared before typing (never appended to) and
        # committed by CLICKING the option, never Enter (Enter commits whatever row is highlighted).
        # Success reads `Selected "<text>" in <label>`. Changing the phone country after the number is
        # filled reformats or clears it, hence country first. The ref limit: the widget is set in-page,
        # where a CLI ref can't be resolved (same as browser_form_read).
        if (bad := _bad_operand(field=field, option_text=option_text)):
            return bad
        # A @ref is resolved by the CLI, not in the page — but browser_select sets the widget
        # via an in-page document.querySelector, where "@e5" is invalid CSS and throws, which
        # was swallowed as 'not-found' so EVERY ref-addressed select failed. Refuse it up front
        # (browser_form_read does the same) rather than claim support it cannot honour.
        if forms.is_ref(field):
            return ("Error: browser_select can't address a field by a @ref — a ref is resolved "
                    "by the CLI, not in the page, and this tool sets the widget in-page. Pass "
                    "the field's visible LABEL or a CSS selector; browser_form_read lists them.")
        sel, err = await _resolve_field(field, group_ok=True)
        if err:
            return err
        out = await _ab("eval", "--stdin", stdin=forms.select_js(sel, option_text))
        if out.startswith("Error:"):
            return out
        # A plain text input, or a type-to-search combobox that showed nothing to in-page typing:
        # its suggestions need REAL typing — the autocomplete path.
        if (ac := forms.autocomplete_target(out)):
            return await _autocomplete(ac, field, option_text)
        # A react-select that refused EVERY in-page open strategy (the pointer sequence AND
        # ArrowDown) reports reason:'not-open'. A REAL, trusted CLI click opens a widget that
        # gates on isTrusted where a synthetic event cannot — do ONE on the control, then re-run
        # the in-page select once. If it STILL won't open, render_select returns the explicit
        # "could not open the dropdown" error (never the misleading "no options were found").
        fresh = False
        if (control_sel := forms.select_reopen_target(out)):
            clicked = await _ab("click", control_sel)
            if not clicked.startswith("Error:"):
                fresh = True   # a re-run that finds the option ticked is OUR tick, not a prior one
                out = await _ab("eval", "--stdin", stdin=forms.select_js(sel, option_text))
                if out.startswith("Error:"):
                    return out
        return forms.render_select(out, field, option_text, fresh=fresh)

    async def _autocomplete(ac: dict, field: str, option_text: str) -> str:
        """browser_select on a field whose suggestions appear only after typing (Lever location,
        Google Places). The CLI types — `fill` (insertText), then a real `End` keypress, because
        key-driven widgets search on keyup — and the in-page scripts wait for THIS field's
        suggestions, match by visible text, and read the commit back. A miss restores the field."""
        inp, label = ac["input"], ac.get("label") or field
        typed, last = [], {}
        for want in forms.alternatives(option_text):
            if (bad := _bad_operand(option_text=want)):
                return bad
            nonce = secrets.token_hex(6)
            # Type the text; if NO suggestion appears and it has a comma, retry once with just the
            # first part (the city: "Portland, OR" → "Portland") and match the full text first,
            # then the city alone. Commit is a CLICK, never Enter.
            city = want.split(",")[0].strip()
            for typed_text in ([want, city] if city and city != want else [want]):
                typed.append(typed_text)
                filled = await _ab("fill", inp, typed_text)
                if filled.startswith("Error:"):
                    return filled
                await _ab("press", "End")
                last = forms.parse_json(await _ab("eval", "--stdin", stdin=forms.autocomplete_pick_js(inp, want, nonce)))
                if typed_text != want and last.get("reason") == "no-option":
                    last = forms.parse_json(await _ab("eval", "--stdin", stdin=forms.autocomplete_pick_js(
                        inp, typed_text, nonce, timeout_ms=500)))
                if last.get("reason") != "no-suggestions":
                    break
            if not last.get("ok"):
                continue
            chosen, opt = last.get("chosen") or want, last.get("option") or ""
            clicked = await _ab("click", opt)
            if clicked.startswith("Error:"):  # covered / off-screen: an in-page click instead
                await _ab("eval", "--stdin", stdin=forms.js_click_js(opt))
            check = forms.parse_json(await _ab("eval", "--stdin", stdin=forms.autocomplete_verify_js(inp, chosen)))
            if check.get("ok"):
                return f'Selected "{chosen}" in {label} (autocomplete; the field reads "{check.get("value", "")}")'
            return (f'Error: {label} reads "{check.get("value", "")}" after picking the suggestion '
                    f'"{chosen}" — the pick did not commit.')
        # Nothing picked: put the field back the way it was.
        orig = ac.get("value") or ""
        await _ab("fill", inp, orig)
        await _ab("eval", "--stdin", stdin="(function(){var a=document.activeElement; if(a&&a.blur)a.blur(); return 'ok';})()")
        return forms.render_autocomplete_miss(last or {"label": label}, field, typed, orig)

    @tool
    @_serialized
    async def browser_upload(field: str, file_path: str, *, state: Annotated[Any, InjectedState] = None) -> str:
        """Attach a local file to a form's file input (e.g. a résumé) and verify the attached
        filename. `file_path` is FENCED to this plugin's capture directory — anything outside
        (`..`, symlinks, other absolute paths) is refused; produce the file with `browser_pdf`
        and pass the path it returns (must exist, non-empty). `field`: visible LABEL, CSS
        selector, or the input's `#id`/bare id — NOT a `@eN` ref; when two file fields share a
        label, use the id. Unverified attach or a different read-back name is an `Error:`."""
        # Why the fence: a prompt-injected page must not make the agent upload an arbitrary local file
        # (~/.ssh/...). A bare filename or relative path resolves inside the capture dir; an absolute
        # path is accepted only if already inside it.
        # Locating: a #id/bare id of an input[type=file] resolves directly even when hidden behind an
        # "Attach" button (Greenhouse/Ashby); otherwise, if the located element isn't the file input, the
        # single file input in its container is used (none or several -> clear error). The input is
        # located and tagged in-page, where a CLI @ref can't be resolved.
        # Verify: success `Uploaded <name> to <label>` only after reading the filename back from the input
        # (re-found by id/name after a re-render) or, when the widget replaced the input, from the
        # displayed filename chip (the line says so). Any field validation message is surfaced.
        if (bad := _bad_operand(field=field)):
            return bad
        # A @ref is resolved by the CLI, not in the page — but the file input is located AND
        # tagged via an in-page querySelector, where "@e5" is invalid CSS and throws. Refuse it
        # up front (browser_select / browser_form_read do the same) rather than fail obscurely.
        if forms.is_ref(field):
            return ("Error: browser_upload can't address a field by a @ref — a ref is resolved "
                    "by the CLI, not in the page, and the file input is located and tagged "
                    "in-page. Pass the field's visible LABEL or a CSS selector; browser_form_read "
                    "lists them.")
        # Fence the SOURCE path FIRST — a rejected path never reaches the CLI, and the file must
        # exist and be non-empty. The résumé flow hands this the path browser_pdf returned.
        try:
            source = await asyncio.to_thread(storage.resolve_upload_path, file_path)
        except ValueError as e:
            return f"Error: {e}"
        except Exception as e:  # noqa: BLE001 — an unreadable store informs the loop, never crashes it
            return f"Error: could not prepare the upload: {e}"
        # Resolve the field FRESH this call (the bd-12mo.1 locator), then refine to the file
        # input and tag it with a nonce so the CLI acts on a stable selector, never a stale ref.
        sel, err = await _resolve_field(field)
        if err:
            return err
        nonce = secrets.token_hex(8)
        located = await _ab("eval", "--stdin", stdin=forms.upload_js(sel, nonce))
        if located.startswith("Error:"):
            return located
        info, locate_err = forms.parse_upload(located, field)
        if locate_err:
            return locate_err
        target, label = info["selector"], info["label"]
        if _wants("upload"):  # gate: upload
            if (blocked := await _enforce("upload", gate.classify_upload(label or field, source.name, await _page_url()),
                                          tool="browser_upload", selector=field)):
                return blocked
        # A file being uploaded must not be pruned mid-call (a concurrent capture's prune, or
        # one over budget) — mark it in flight for the duration of the CLI call.
        with storage.in_flight(source):
            up = await _ab("upload", target, str(source))
        if up.startswith("Error:"):
            return up
        # Verify against the input's id/name/container/label too, not just the nonce: a Greenhouse
        # widget either re-renders its file input after the attach (the nonce rode off with the old
        # node) OR removes it from the DOM entirely, so the attach is confirmed by re-finding the
        # fresh input, or re-finding the field container (by its stored selector or its label) and
        # reading the filename chip there.
        # The widget may render its chip a beat AFTER the attach (live Greenhouse, cold page), so an
        # empty first read-back is re-checked every _UPLOAD_POLL_S until _UPLOAD_SETTLE_S has passed;
        # the first read with a filename or a chip returns at once.
        verify_js = forms.upload_verify_js(
            target, info["id"], info["name"], info["container"], source.name,
            info["label_for"], info["label_text"], info["field_box"], info["group_label"])
        deadline = time.monotonic() + _UPLOAD_SETTLE_S
        while True:
            read = await _ab("eval", "--stdin", stdin=verify_js)
            if read.startswith("Error:"):
                return read
            if not forms.upload_settling(read) or time.monotonic() >= deadline:
                break
            await asyncio.sleep(_UPLOAD_POLL_S)
        return forms.render_upload(read, field, source.name, label=label)

    @tool
    @_serialized
    async def browser_press(key: str, *, state: Annotated[Any, InjectedState] = None) -> str:
        """Press a key or chord on the focused element (e.g. `Enter`, `Control+a`)."""
        if (bad := _bad_operand(key=key)):
            return bad
        # Enter/Space on the focused element can submit a form (gate: submit): probe what has focus.
        if _wants("press") and gate.is_activation_key(key):
            target = gate.parse_probe(await _ab("eval", "--stdin", stdin=gate.probe_js("focus")), "focus")
            if (blocked := await _enforce("press", gate.classify_press(key, target), tool="browser_press",
                                          key=key, target=target)):
                return blocked
        return await _ab("press", key)

    @tool
    @_serialized
    async def browser_hover(selector: str, *, state: Annotated[Any, InjectedState] = None) -> str:
        """Hover over a form field by visible LABEL, or any element by `@eN` ref or CSS selector
        (buttons/links: ref or CSS)."""
        sel, err = await _resolve_field(selector)
        return err or await _ab("hover", sel)

    @tool
    @_serialized
    async def browser_eval(expression: str, *, state: Annotated[Any, InjectedState] = None) -> str:
        """Evaluate a JavaScript `expression` in the page and return the result. Use sparingly —
        prefer snapshot + the action tools. Wrap an expression starting with dash+letter, `(-a)`,
        or the CLI reads it as an option."""
        # The script goes to `agent-browser eval --stdin` on stdin, never into argv: a large
        # script (design-system-plugin's ~32K SITE_PROBE_JS) would otherwise overrun
        # Windows' 32,767-char command-line limit and fail before running (#3689).
        if (bad := _bad_operand(expression=expression)):
            return bad
        verdict = gate.classify_eval(expression)
        if verdict.categories & _wants("eval"):  # gate: eval, or a JS form submit (gate: submit)
            page = await _page_url()
            if (blocked := await _enforce("eval", gate.classify_eval(expression, page), tool="browser_eval",
                                          page_url=page)):
                return blocked
        # Output stays RAW (no content-boundary markers, `_ab` not `_page`): `eval` returns the
        # result of the CALLER's own script — commonly JSON a caller then parses (any
        # `json.loads`) — not page prose the tool chose to surface. A wrapped eval is no longer
        # JSON, which is why the flag is never set globally (boundaries.py); the user-facing
        # tool matches that. To read untrusted page text, use browser_get_text — it's bounded.
        return await _ab("eval", "--stdin", stdin=expression)

    # ── capture + session ─────────────────────────────────────────────────────
    @tool
    @_serialized
    async def browser_screenshot(path: str = "", full_page: bool = False, annotate: bool = False, *,
                                 state: Annotated[Any, InjectedState] = None) -> str:
        """Save a PNG screenshot of the page and return its absolute path (also attached for
        vision); pass that to `save_file_artifact` to show it. `path`: optional filename/relative
        path inside this plugin's capture directory (blank = auto-named); outside it is refused.
        `full_page`: the whole scrollable page (if that times out, a viewport capture is saved
        instead and the result says so); `annotate`: draw numbered `@eN` ref labels. A capture
        that can't finish in ~15s returns a fast `Error:` — read the page with browser_get_text."""
        # Two unnamed captures never overwrite each other. CLI 0.27.1 and 0.45.0: `--full` is a screenshot
        # option; `--annotate` is a GLOBAL flag (it labels interactive elements [N] = @eN, prints
        # the legend, and caches those refs so the action tools can use them at once).
        return await _capture("screenshot", path, "page.png", view=True,
                              pre=("--annotate",) if annotate else (),
                              post=("--full",) if full_page else (), bounded_time=True)

    @tool
    @_serialized
    async def browser_pdf(path: str = "", *, state: Annotated[Any, InjectedState] = None) -> str:
        """Print the current page to PDF (the HTML→PDF path) and return its absolute path; pass
        it to `save_file_artifact` so the user can download it. `path`: optional filename/relative
        path inside this plugin's capture directory (blank = auto-named); outside it is refused.
        Output is always US Letter (CSS `@page size` is ignored) — never promise A4."""
        # Chrome's print-to-PDF; the CLI has no paper-size option. Two unnamed captures never overwrite
        # each other.
        return await _capture("pdf", path, "page.pdf")

    @tool
    @_serialized
    async def browser_show(*, state: Annotated[Any, InjectedState] = None) -> str:
        """Open the console's Browser panel for the user, showing your current page live so they
        can click and type in it. The user can't see your browser until you do this. Use it when
        they ask to see the browser, or must act in it (a CAPTCHA, a sign-in, a final Submit).
        Keep the browser open while they work."""
        # The panel follows the instance's MAIN session only (browser_panel.py).
        if _session_key() != _shared_session_name():
            return ("Error: the Browser panel can't show this chat's browser, because the plugin's "
                    "session_scope is per_session. Send a browser_screenshot instead, and tell the user "
                    "that session_scope: shared lets the panel follow you.")
        can, why, _key = gate.interrupt_context(state)
        if not can:
            return ("Error: the Browser panel was not opened — " +
                    ("a delegated subagent can't open it; end the step and report that the user needs to see "
                     "this page." if why == "subagent" else
                     "this isn't a chat turn the user is on. Tell them to open the Browser view in the console."))
        current = await _ab("get", "url")
        if current.startswith("Error:"):
            return current
        page = (current.splitlines() or [""])[0].strip()
        if page in ("", "about:blank"):
            return "Error: no page is open in your browser. Use browser_open first, then browser_show."
        if navigate is None:
            return "Error: this host can't open console views. Tell the user to open the Browser view in the console."
        navigate("panel")
        return (f"Asked the console to open the Browser panel, live on {page[:300]}. There is no confirmation "
                "that it appeared: tell the user it's the Browser view if they don't see it.")

    @tool
    @_serialized
    async def browser_close(*, state: Annotated[Any, InjectedState] = None) -> str:
        """Close the browser session when the task is done."""
        return await _ab("close")

    return [
        browser_open, browser_back, browser_forward, browser_reload,
        browser_snapshot, browser_get_text, browser_get_html, browser_get_value,
        browser_form_read, browser_wait,
        browser_click, browser_fill, browser_type, browser_select, browser_upload,
        browser_press, browser_hover,
        browser_eval, browser_screenshot, browser_pdf, browser_show, browser_close,
    ]
