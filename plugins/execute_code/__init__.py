"""execute_code plugin — a sandboxed Python code interpreter, as an opt-in plugin.

Moved out of the lean core (bd-37i). The model writes a Python script that runs
in an isolated subprocess; its stdout comes back. The script can do anything
Python can — compute, parse, transform data. Its
headline use is programmatic tool-calling (call several tools, compose their
results in code, print only what matters — collapsing a think→call→read chain
into one turn), but it is **not** limited to tool calls.

This runs **arbitrary model-authored code** — subprocess + scrubbed env (no
credentials) + hard timeout is isolation, NOT a true sandbox (the script can
reach the disk/network as the server user; the `tools` allowlist scopes only the
bridge, not what code runs) — so it ships DISABLED; enable only for a trusted
model or inside a hardened container.

It uses the late-tools seam (``register_late_tool_factory``) because the tool
must proxy the FULLY assembled toolset, which a normal ``register_tool`` can't
see. On the packaged desktop build the child runs on the managed CPython
runtime (ADR 0094), provisioned once from Settings ▸ Tools; until then the tool
answers with the install path instead of silently not existing — the old
"don't register when frozen" gate presented a toggle that structurally did
nothing (#2137).
"""

from __future__ import annotations

import json
import logging
import secrets
import sys

from . import kernel
from .engine import (
    _DEFAULT_BRIDGE_TOOLS,
    _bridge_tool_map,
    _build_enforcement_gate,
    _invoke_bridged,
    build_execute_code_tool,
    run_code,
)

log = logging.getLogger("protoagent.plugins.execute_code")


async def _on_session_event(payload) -> None:
    """Stop a session's kernel when its chat ends (ADR 0134 D2 teardown).

    Subscribed in :func:`register` to BOTH bus topics; the plugin never reads chat
    state directly, it matches the publishers' payloads (read both to confirm the
    shape before matching):

    * ``session.changed`` with ``status == "deleted"`` — the chat was deleted or
      cleared (``server.session_state.note_session_deleted`` publishes the deleted
      status for a delete AND a ``retire=false`` clear). A status-only transition
      (idle/running/paused) is active use and is left alone.
    * ``session.closed`` — the tab closed (``server.session_registry``); ALWAYS stop,
      which covers ADR 0134's "always when an incognito chat closes" without the
      plugin reading incognito state.

    The payload is the bus envelope ``{event, data, seq, ts}``; the entity lives under
    ``data`` (``session_id`` key, ``status`` field). Best-effort — the bus isolates a
    raised handler, but the chat is already gone, so swallow and log."""
    try:
        data = (payload or {}).get("data") or {}
        event = (payload or {}).get("event") or ""
        session_id = str(data.get("session_id") or "").strip()
        if not session_id:
            return
        if event == "session.closed" or data.get("status") == "deleted":
            await kernel.stop_session(session_id)
    except Exception:  # noqa: BLE001 — a teardown handler must never break the bus
        log.exception("[execute_code] session-end kernel teardown failed")


def _effective_tools(explicit, extra, all_tools):
    """Fold the additive ``extra_tools`` config into the bridge allowlist (#3701).

    ``explicit`` (the ``tools`` config) REPLACES the curated default when set;
    ``extra`` (the ``extra_tools`` config) is UNIONED on top of whichever base
    applies — the curated ``_DEFAULT_BRIDGE_TOOLS`` when ``tools`` is empty,
    otherwise the explicit list. That lets an operator bridge one plugin read
    tool (say ``github_search_issues``) without re-listing every core tool.

    Names that aren't registered tools — and ``execute_code`` itself, which is
    never self-bridgeable — are dropped with a single log line, never raised: a
    typo in Settings must not wedge tool assembly. Removed tool names (ADR 0125:
    ``memory_recall`` and friends) are translated to their new names in both
    lists, with a one-time warning, and an explicit ``tools`` name that isn't
    registered is warned about once. Returns ``explicit`` (``None`` still lets the
    engine apply its curated default) when ``extra_tools`` widens nothing.
    """
    from graph.tool_renames import migrate_tool_names, warn_once

    registered = {t.name for t in all_tools}
    unmatched = set()

    def expand(names, source):
        expanded = []
        for name in names:
            if isinstance(name, str) and name.startswith("mcp:") and name.endswith("/*"):
                server = name[4:-2]
                if server and not any(c in server for c in "/*?[]"):
                    matches = sorted(n for n in registered if n.startswith(f"{server}__"))
                    if not matches:
                        unmatched.add(name)
                        warn_once(
                            source, name,
                            "[execute_code] %s: '%s' matches no registered tools on this agent.",
                            source, name,
                        )
                    # An unmatched explicit selector stays ineligible, preventing an
                    # empty expansion from falling back to the curated defaults.
                    expanded.extend(matches or [name])
                    continue
            expanded.append(name)
        return expanded

    if explicit:
        # ADR 0125: an allowlist written before the memory tool rename still names the
        # old tools; translate it (warned once) rather than silently bridging nothing.
        explicit = expand(migrate_tool_names(explicit, source="execute_code.tools"), "execute_code.tools")
        for name in explicit:
            if name not in registered and name != "execute_code" and name not in unmatched:
                warn_once(
                    "execute_code.tools",
                    name,
                    "[execute_code] tools: '%s' is not a registered tool on this agent; scripts can't call it.",
                    name,
                )
    extra = expand(migrate_tool_names(extra, source="execute_code.extra_tools"), "execute_code.extra_tools")
    if not extra:
        return explicit

    additions, dropped = set(), []
    for name in extra:
        if name == "execute_code" or name not in registered:
            if name not in unmatched:
                dropped.append(name)
        else:
            additions.add(name)
    if dropped:
        log.warning(
            "[execute_code] extra_tools: ignoring unregistered/ineligible name(s): %s",
            ", ".join(sorted(dropped)),
        )
    base = set(explicit) if explicit else set(_DEFAULT_BRIDGE_TOOLS)
    return sorted(base | additions)


# run_code's success body is ``<stdout>\n--- result ---\n<json>`` — but with EMPTY stdout it
# is the bare JSON (or "(script produced no stdout)"), which can't be told apart from a
# script that printed JSON. The service prints a per-run sentinel line first so stdout is
# never empty and the result tail always carries the marker (the sentinel is stripped).
#
# The marker alone still can't be told apart from text the script printed itself — at any
# point, including from an atexit handler that runs AFTER the script's last statement. So
# the service's epilogue serialises the script's ``result`` itself and hands the engine a
# wrapper ``{<per-run key>: <json text>}``. The engine appends that after ALL stdout
# (atexit output included), so the reply's LAST marker is read as a result only when its
# JSON is exactly that wrapper: a key the script cannot guess.
_RESULT_MARKER = "\n--- result ---\n"
_STDOUT_BEFORE_FAILURE = "\n\n--- stdout before failure ---\n"
_ERROR_PREFIXES = (
    "Error: script exited with code",
    "Error: execute_code timed out",
    "Error: execute_code needs the managed Python runtime",
)


def _strip_sentinel(text: str, sentinel: str) -> str:
    head, sep, rest = text.partition(sentinel)
    if not sep or head.strip():
        return text
    return rest[1:] if rest.startswith("\n") else rest


# engine._truncate_or_spill's two overflow notices (spill-to-file, and its plain fallback);
# each begins exactly at the cut, i.e. at offset ``truncate`` of the reply.
_TRUNCATION_NOTICES = ("\n\n…[output truncated: showing ", "\n\n…[truncated to ")


def _was_truncated(out: str, truncate: int | None) -> bool:
    if truncate is None or len(out) <= truncate:
        return False
    return out[truncate:].startswith(_TRUNCATION_NOTICES)


def _crlf_to_lf(text: str) -> str:
    # A Windows child writes ``\r\n`` line endings; the service reports ``\n`` everywhere.
    return text.replace("\r\n", "\n")


def _result_epilogue(key: str) -> str:
    """Code appended after the script: wrap a set ``result`` under the per-run ``key``.

    Serialised here (same best-effort fallback as the engine's own epilogue) so the
    wrapper's value is always a plain string the engine can dump."""
    return (
        '\n\nif "result" in globals():\n'
        "    import json as _ec_svc_json\n"
        "    try:\n"
        "        _ec_svc_text = _ec_svc_json.dumps(result, default=str, ensure_ascii=False)\n"
        "    except (TypeError, ValueError):\n"
        "        _ec_svc_text = _ec_svc_json.dumps(str(result), ensure_ascii=False)\n"
        f"    result = {{{key!r}: _ec_svc_text}}\n"
    )


def _unwrap_result(tail: str, key: str) -> tuple[bool, object]:
    """``(True, value)`` when ``tail`` is exactly the service's result wrapper."""
    try:
        wrapper = json.loads(tail)
    except ValueError:
        return False, None
    if not (isinstance(wrapper, dict) and list(wrapper) == [key] and isinstance(wrapper[key], str)):
        return False, None
    try:
        return True, json.loads(wrapper[key])
    except ValueError:
        return True, wrapper[key]


def _cut_result_tail(text: str, key: str) -> str:
    """Drop the engine's (possibly cut) result wrapper from a truncated reply."""
    idx = text.find('{"' + key)
    if idx < 0:
        return text
    head = text[:idx]
    return head[: -len(_RESULT_MARKER)] if head.endswith(_RESULT_MARKER) else head


def _parse_run_output(out: str, sentinel: str, key: str, truncate: int | None = None) -> dict:
    """Map run_code's text reply onto the service's ``{ok, stdout, result, error}`` shape.

    ``sentinel`` is the line the service prints before the script; ``key`` the per-run key
    its epilogue wraps a set ``result`` under. The engine appends ``--- result ---`` + JSON
    after all of stdout — including anything an atexit handler prints after the script's
    last statement — so only the reply's LAST marker can be the engine's, and it is read
    as a result only when its JSON is exactly ``{key: <json text>}``. A script that prints
    its own ``--- result ---`` line (anywhere, with or without setting ``result``) can
    never be mistaken for the engine's marker, and none of its stdout is dropped.

    ``truncate`` is the ``output_truncate`` the reply was capped at. run_code appends the
    result AFTER stdout and then cuts the whole reply, so an over-long reply has lost its
    result tail. That is reported as ``ok=False`` with an explanatory ``error`` — never as a
    success with ``result=None``, which would look like a script that set no result."""
    if _was_truncated(out, truncate) and not out.startswith(_ERROR_PREFIXES):
        notice = out[truncate:].strip()
        return {
            "ok": False,
            "stdout": _strip_sentinel(_cut_result_tail(_crlf_to_lf(out[:truncate]), key), sentinel),
            "result": None,
            "error": (
                f"Error: the script's output exceeded output_truncate ({truncate} chars), so "
                "the reply was cut and any `result` was lost. Print less, or return a smaller "
                f"result. {notice}"
            ),
        }
    # Normalise only after the truncation check: its offsets index the raw reply.
    out = _crlf_to_lf(out)
    if out.startswith(_ERROR_PREFIXES):
        error, sep, before = out.partition(_STDOUT_BEFORE_FAILURE)
        stdout = _strip_sentinel(before, sentinel) if sep else ""
        return {"ok": False, "stdout": stdout, "result": None, "error": error.strip()}
    result = None
    stdout = out
    head, sep, tail = out.rpartition(_RESULT_MARKER)
    if sep:
        found, value = _unwrap_result(tail, key)
        if found:
            stdout, result = head, value
    # No wrapper (the script never set `result`, or sys.exit skipped the epilogue): it's
    # all stdout, printed markers included.
    stdout = _strip_sentinel(stdout, sentinel)
    return {"ok": True, "stdout": stdout, "result": result, "error": ""}


def _build_run_service(registry):
    """The ``execute_code.run`` service (ADR 0116) — run Python for another plugin.

    Workflow code steps (ADR 0136 D3) call this instead of importing the plugin."""

    async def run(
        code: str,
        *,
        inputs: dict | None = None,
        timeout: float | None = None,
        session_id: str = "",
    ) -> dict:
        """Run ``code`` in an isolated child Python process; return ``{ok, stdout, result, error}``.

        Async. ``inputs`` is JSON-encoded and exposed to the script as the global ``inputs``
        (``None`` → ``{}``). Set a JSON-serialisable global ``result`` to return a value: it
        comes back parsed under ``result`` (``None`` when unset). The script gets NO agent
        tools — the tool bridge is empty, so any ``tools.<name>(...)`` call fails. ``timeout``
        defaults to the plugin's configured ``timeout``; the whole reply (stdout plus the result)
        is capped at the configured ``output_truncate``; a reply over that cap loses its
        result, so it returns ``ok=False`` with an ``error`` saying so. A raised exception, non-zero exit, timeout or missing Python
        runtime — or a harness failure starting/driving the child — returns ``ok=False`` with
        the error text in ``error``; the service never raises for any of those.
        """
        cfg = registry.live_config() if hasattr(registry, "live_config") else getattr(registry, "config", None)
        cfg = cfg if isinstance(cfg, dict) else {}
        effective_timeout = float(timeout) if timeout is not None else float(cfg.get("timeout", 30.0))
        truncate = int(cfg.get("output_truncate", 6000))
        sentinel = f"__ec_run_{secrets.token_hex(8)}__"
        key = f"__ec_result_{secrets.token_hex(8)}__"
        inputs_json = json.dumps(inputs if inputs is not None else {}, default=str)
        prelude = f"import json as _j; inputs = _j.loads({inputs_json!r})\nprint({sentinel!r})\n"
        try:
            out = await run_code(
                prelude + (code or "") + _result_epilogue(key),
                {},  # no tool bridge: a workflow code step gets no agent tools
                timeout=effective_timeout,
                truncate=truncate,
                session_id=session_id,
            )
        except Exception as exc:
            log.exception("[execute_code] harness failure")
            return {
                "ok": False,
                "stdout": "",
                "result": None,
                "error": f"Error: execute_code harness failed: {type(exc).__name__}: {exc}",
            }
        return _parse_run_output(out, sentinel, key, truncate)

    return run


# The latest late-tools build, written by register()'s factory on every graph (re)build:
# ``all_tools`` (the full toolset), ``config`` (the graph config), ``tools`` (the
# effective bridge allowlist passed to build_execute_code_tool) and ``gate`` (the
# enforcement gate built from that config). Empty until the first
# build. Module-level so the call_tool service sees the newest build after a reload.
_LATEST_BUILD: dict = {}


def _build_call_tool_service():
    """The ``execute_code.call_tool`` service (ADR 0116) — run ONE allowed agent tool.

    Workflow tool steps (ADR 0136 D7) call this instead of reaching tools directly, so
    the call goes through the same policy as a bridged script call: the execute_code
    allowlist, the enforcement gate (denylist + rate limits) and the audited
    ``_invoke_bridged`` path that writes the ``ptc:`` row."""

    async def call_tool(name: str, args: dict | None = None, *, session_id: str = "") -> dict:
        """Call the agent tool ``name`` with ``args``; return ``{ok, output, error}``.

        Async. Only tools on execute_code's bridge allowlist are callable (the ``tools``
        setting, else the curated default, plus ``extra_tools``); ``execute_code`` itself
        never is. The enforcement denylist and rate limits apply and every call writes a
        ``ptc:`` audit row. A tool that isn't loaded yet, isn't allowed, is blocked by
        policy or raises returns ``ok=False`` with the reason in ``error``."""
        if "all_tools" not in _LATEST_BUILD:
            return {"ok": False, "output": "", "error": "execute_code has not loaded its tools yet"}
        tool_map = _bridge_tool_map(_LATEST_BUILD["all_tools"], _LATEST_BUILD.get("tools"))
        if name not in tool_map:
            return {
                "ok": False,
                "output": "",
                "error": (
                    f"tool '{name}' is not on execute_code's tool allowlist; add it to "
                    "execute_code's `extra_tools` setting to make it callable."
                ),
            }
        ok, payload = await _invoke_bridged(
            name,
            args or {},
            tool_map,
            session_id=session_id,
            gate=_LATEST_BUILD.get("gate"),
            fence=None,
        )
        return {"ok": ok, "output": payload if ok else "", "error": "" if ok else payload}

    return call_tool


def register(registry) -> None:
    """Wire execute_code as a late tool (ADR 0001 + the late-tools seam)."""
    if getattr(sys, "frozen", False):
        # Packaged desktop build: the child spawns the managed CPython (ADR 0094).
        # Register regardless of provisioning state — an unprovisioned runtime answers
        # every call with the actionable install path, which is honest-and-visible
        # where the old skip was silent (#2137).
        log.info("[execute_code] packaged desktop build — child runs on the managed Python runtime")

    def _factory(all_tools, config):
        # live_config(), not the register-time snapshot: factories run at every
        # graph (re)build, so an edited `tools` allowlist takes effect on reload
        # instead of waiting for a full plugin reload (ADR 0103 S4). `config` is
        # the full graph config the seam passes — the enforcement-parity source.
        cfg = registry.live_config() if hasattr(registry, "live_config") else registry.config
        # During a config reload the host builds the new graph BEFORE it swaps in the new
        # config, so live_config() still returns the previous values here: a changed setting
        # (session_state, the tools allowlist, the kernel limits) took a second reload to
        # apply. The graph config passed to this factory IS the new one, so read this
        # plugin's section from it when it has one.
        passed = (getattr(config, "plugin_config", None) or {}).get(getattr(registry, "config_section", "execute_code"))
        if isinstance(passed, dict):
            cfg = passed
        # ADR 0134 D2: push the operator's kernel limits into the process-wide pool on
        # each (re)build, so an edited idle TTL / cap takes effect without a restart.
        # Clamp to sane floors — a zero/negative TTL would sweep a just-used kernel and
        # a zero cap would stop every kernel the moment it starts.
        kernel.configure(
            idle_ttl=max(1.0, float(cfg.get("kernel_idle_ttl", 600.0))),
            max_kernels=max(1, int(cfg.get("max_kernels", 4))),
        )
        allowlist = _effective_tools(cfg.get("tools") or None, cfg.get("extra_tools") or [], all_tools)
        # The `execute_code.call_tool` service reads the toolset, allowlist and graph
        # config of the LATEST build, so it follows each reload just like the tool does.
        _LATEST_BUILD["all_tools"] = list(all_tools)
        _LATEST_BUILD["config"] = config
        _LATEST_BUILD["tools"] = allowlist
        # Built once per build (not per call) so the rate limiter's window spans calls.
        _LATEST_BUILD["gate"] = _build_enforcement_gate(config)
        return build_execute_code_tool(
            all_tools,
            tools=allowlist,
            timeout=float(cfg.get("timeout", 30.0)),
            truncate=int(cfg.get("output_truncate", 6000)),
            graph_config=config,
            session_state=bool(cfg.get("session_state", False)),
        )

    registry.register_late_tool_factory(_factory)

    # ADR 0134 D2 chat teardown: stop a session's kernel when its chat is deleted or
    # cleared (session.changed → deleted) or its tab closes (session.closed). Bundle-
    # owned during register() (ADR 0039 — the server binds these after the bus is up).
    registry.on("session.changed", _on_session_event)
    registry.on("session.closed", _on_session_event)

    # Periodic idle-sweep backstop, plus stop-every-kernel on plugin unload/reload and
    # server shutdown. Fresh closures each register() so a reload is a "different stop"
    # (register_surface #3593): the outgoing surface's stop() runs — stopping every
    # kernel — before the reloaded one starts its sweeper, so no process is orphaned.
    def _start_surface():
        kernel.start_sweeper()

    async def _stop_surface():
        await kernel.shutdown()

    registry.register_surface(_start_surface, stop=_stop_surface, name="execute_code-kernels")

    # ADR 0116 service seam: `execute_code.run` lets another plugin (workflow code steps,
    # ADR 0136 D3) run Python without importing this plugin.
    register_service = getattr(registry, "register_service", None)
    if register_service is not None:
        register_service(
            "run",
            _build_run_service(registry),
            description=(
                "Run a Python script in an isolated subprocess with JSON `inputs`; returns "
                "{ok, stdout, result, error}. No agent tools are bridged."
            ),
        )
        register_service(
            "call_tool",
            _build_call_tool_service(),
            description=(
                "Call one agent tool on execute_code's allowlist under the bridge policy "
                "(enforcement denylist + rate limits, ptc: audit row); returns {ok, output, error}."
            ),
        )
