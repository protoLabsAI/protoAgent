"""Plugin SDK — the stable surface a plugin uses to TAP CORE capabilities.

The plugin contract has two halves:

  • Contribution — ``PluginRegistry.register_*`` (tools, routers, recipe dirs, goal
    verifiers, …): what a plugin ADDS to the host.
  • Consumption — THIS module: what a plugin CALLS back into the host (run a subagent,
    read the live config, …).

Plugins import ``from graph.sdk import …`` rather than reaching into ``graph.agent`` /
``runtime.state`` internals, so core can refactor underneath them without breaking
plugins. Keep this surface **small, stable, and deliberate** — it's the seam we lean on
as plugins tap core more aggressively (the workflows plugin is the first real consumer:
its engine injects ``run_subagent`` as the per-step runner).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from events import ACTIVITY_CONTEXT
from runtime.state import STATE

log = logging.getLogger(__name__)

# Re-export the supervised background-task helper as part of the consumption surface, so a
# plugin writes `from graph.sdk import supervise` for a self-perpetuating, watchdog-backed
# engine instead of hand-rolling task/restart machinery (graph/supervisor.py is host-free).
from graph.supervisor import RetryAfter, Supervisor, supervise  # noqa: F401

# Re-export the telemetry + decision-log kit, so a plugin writes
# `from graph.sdk import DecisionLog, telemetry, render_html` for a standard observability
# surface (audit trail + envelope + themed panel). graph/telemetry.py is host-free.
from graph.telemetry import DecisionLog, render_html, telemetry  # noqa: F401

# Re-export the runtime-knobs + presets control surface, so a plugin writes
# `from graph.sdk import Knobs, make_knob_tools` for a bounded, reversible set of tunable
# engine knobs + presets + auto-generated agent tools (graph/knobs.py is host-free).
from graph.knobs import Knobs, make_knob_tools  # noqa: F401

# Re-export the multimodal tool-result envelope (#1930), so a tool that just produced an
# image writes `from graph.sdk import multimodal_tool_result` and returns
# `multimodal_tool_result(caption, images=[{"path": p}])` — on a vision model
# (`model.vision: true`) the image rides the ToolMessage as content blocks the model SEES;
# on a text-only model it degrades to the caption (+ the image_describe_model description,
# when configured). Limits: MAX_IMAGES_PER_RESULT images per result, MAX_IMAGE_BYTES
# decoded bytes each — over-limit images are dropped with an inline note (graph/multimodal.py).
from graph.multimodal import MAX_IMAGE_BYTES, MAX_IMAGES_PER_RESULT, multimodal_tool_result  # noqa: F401

# Re-export the component-v1 envelope (ADR 0051), so a tool that points at something in its
# plugin's console view writes `from graph.sdk import encode_component` and returns
# `text + "\n" + encode_component(kind, props)` — the server lifts the tail into a chat
# component frame and the model-facing text stays the card. A plugin-owned kind must be
# registered first with `registry.register_component(kind, validator)` (#3617).
from graph.components import encode_component  # noqa: F401


# ── plugin services (the plugin↔plugin call seam, ADR 0116) ─────────────────────────────


def service(name: str) -> Callable | None:
    """The callable another plugin offers as ``name`` (``"<plugin_id>.<name>"``), or ``None``.

    The way one plugin CALLS another without importing it: the provider registers it with
    ``registry.register_service`` and you resolve it here, at call time — never at
    ``register()`` time, since plugins load in no guaranteed order and a reload can swap the
    provider in or out. ``None`` means no loaded plugin provides it (disabled, not installed,
    or a core older than the provider needs): degrade with an actionable message rather than
    fail. Guard the lookup itself with ``getattr(sdk, "service", None)`` on cores older than
    this seam. The callable's signature and return shape are the PROVIDER's documented API —
    read its docstring (``help(sdk.service("artifact.show"))``). The reference provider is the
    artifact plugin's ``artifact.show``::

        show = sdk.service("artifact.show")
        if show is None:
            return "The Artifact plugin is off — enable it to see charts."
        r = show(kind="vega-lite", code=spec_json, title="Sales by weekday")
        return r["message"] + r["ref"]   # the artifact-ref chip tail goes LAST

    Its sibling ``artifact.save_file`` registers a FILE your plugin wrote (inside its
    :func:`plugin_store`) as a versioned file artifact from background code, with no agent
    turn — ``save(path, title=…, session_id=…, plugin_id=registry.plugin_id)``.
    """
    from graph.plugin_services import get_service

    return get_service(name)


def record_friction(kind: str, summary: str, detail: str = "", severity: str = "minor", *, source: str) -> str | None:
    """Record a friction point in THIS instance's friction ledger from plugin code.

    The agent's ``record_friction`` tool only captures what goes wrong inside a turn. A
    plugin's background work (a loop, a poller, a scheduled job) fails outside any turn, so
    without this its failures never reach the agent's friction review. Writes through the
    friction plugin's ``friction.record`` service (ADR 0116): the same ledger, grouping and
    review as the tool.

    - ``kind``: ``"harness"`` (tooling/infrastructure got in the way) or ``"model"``.
    - ``summary``: one line, kept STABLE across occurrences, because the ledger groups by
      ``(kind, summary)``: no ids, timestamps or counts in it. Put those in ``detail``.
    - ``severity``: ``"minor"`` or ``"major"`` (anything else records as minor).
    - ``source``: your plugin id; the record is stamped ``plugin:<source>``.

    Returns the grouped row's id, ``""`` when the provider refused the input or the write
    failed, and ``None`` when the friction plugin is off (or the core is older than the
    services seam). It never raises, and it is synchronous (one small file append), so it is
    safe from a worker thread or a background loop. It does not rate-limit: a caller whose
    failure can repeat every tick should dedupe before calling. Guard the call itself with
    ``getattr(sdk, "record_friction", None)`` on cores older than this seam."""
    fn = service("friction.record")
    if fn is None:
        return None
    try:
        out = fn(kind, summary, detail, severity, source=source)
    except Exception:  # noqa: BLE001 — a provider fault must never break the caller's work
        log.warning("[sdk] record_friction: the friction.record service raised", exc_info=True)
        return ""
    return out if isinstance(out, str) else ""


# ── agent + model access (the plugin↔agent channel, ADR 0043) ──────────────────────────


def config() -> Any:
    """The live runtime ``LangGraphConfig``."""
    return STATE.graph_config


def gateway_client(*, timeout: float | None = None) -> Any:
    """An ``httpx.AsyncClient`` pre-configured for the **model gateway** (#1931):
    ``base_url`` = the gateway connection the chat model runs on (its key as the bearer —
    ``graph.llm.resolve_gateway_route``), the allowlisted
    User-Agent (the gateway's WAF 403s default SDK UAs), and a sane timeout.

    For OpenAI-compatible endpoints the chat model doesn't cover —
    ``/images/generations``, ``/images/edits``, ``/audio/*`` (core's own
    transcription rides the same client). Request relative paths and use it per
    call::

        async with sdk.gateway_client(timeout=300) as client:
            resp = await client.post("/images/generations", json={...})
            resp.raise_for_status()

    Call gateway endpoints through this — never a provider backend directly: the
    ``api_base`` host is auto-trusted by the egress guard + OpenShell network
    policy (ADR 0008); other hosts are not (a private backend IP is denied
    outright). ``timeout=None`` keeps the factory default."""
    from graph.config import LangGraphConfig
    from graph.llm import gateway_client as _factory

    # Before the runtime has loaded a config there is still a gateway to describe: App
    # defaults WITH their registry, never a bare LangGraphConfig() (#3128).
    cfg = STATE.graph_config or LangGraphConfig.app_defaults()
    return _factory(cfg, **({} if timeout is None else {"timeout": timeout}))


def subagent_types() -> set[str]:
    """Ids of the configured subagents — for validating/listing recipe steps."""
    from graph.subagents.config import SUBAGENT_REGISTRY

    return set(SUBAGENT_REGISTRY)


@contextlib.contextmanager
def capture_tool_receipts():
    """Collect native tool executions in a fresh, context-local invocation scope.

    Use ``with sdk.capture_tool_receipts() as capture:`` around an awaited
    ``sdk.run_subagent(...)``; its text return is unchanged. After exit,
    ``capture.snapshot()`` returns a detached JSON-compatible envelope with
    ``schema_version=1``, ``source="native_audit"``, a unique ``invocation_id``,
    execution IDs, native tool-call IDs, start sequence, duration, redacted args,
    result state and bounded structured metadata. Result states are ``success``,
    ``tool_error``, ``exception``, ``cancelled`` or ``unknown`` (unrecognized result
    objects). Native IDs may repeat on retries. Policy short-circuits produce no
    entries; each handler invocation inside a retry produces its own entry.

    ``capture_status`` is ``unsupported`` until native receipt middleware participates
    (at agent start, independently of tools), ``captured`` even with zero calls,
    or ``partial`` on interruption, pending executions or data loss. Inspect
    ``dropped_count``, ``partial_count``, ``pending_count`` and each entry's
    ``dropped_fields``. Limits are included: 128 entries, depth 6, 32 fields per
    container, 256 visited value nodes per entry, 512 bytes per string, 8192 bytes
    per entry and 131072 aggregate entry bytes. Oversize entries are dropped. Redaction precedes truncation;
    unknown objects, file bodies and multipart payloads are omitted. Result text
    is never copied or parsed as evidence. Structured result leaves are limited to
    recognized metadata fields (paths, statuses, counts, sizes, line ranges, MIME
    types, exit codes and revisions); unknown leaves are omitted.

    Nested scopes replace inherited ownership; tasks and context-propagating
    threads share their scope's locked collector. Exit closes it and restores
    the parent even on cancellation; unfinished executions count as dropped and
    late writes are rejected. Raw threads without context propagation are outside
    capture. Use one scope per workflow step/run and associate its invocation ID
    externally. Receipts prove observed execution, not context isolation or review
    quality. This API adds no telemetry storage or workflow policy.
    """
    from graph.tool_receipts import capture_tool_receipts as _capture

    with _capture() as capture:
        yield capture


async def run_subagent(
    subagent_type: str,
    prompt: str,
    *,
    description: str,
    extra_tools: Any = None,
    truncate: int | None = None,
    turn_model: str | None = None,
    profile: str | None = None,
    check_prompt_tools: bool = True,
    session_id: str = "",
    task_id: str = "",
) -> str:
    """Run a subagent to completion and return its text output.

    A unique optional ``task_id`` joins this invocation to its live and durable ledger edge.

    Pulls the config + knowledge store + scheduler from runtime state, so a plugin
    tool only supplies the subagent + prompt. This is the capability the workflows
    plugin's engine injects as its per-step ``run_step``.

    ``extra_tools`` defaults to the host's plugin + MCP tools (the same set the
    lead graph and the console fan-out expose) — a subagent whose allowlist names
    a plugin tool (the review-finder's ``github_pr_diff``, a finance backtester)
    must see it here too, or every SDK-driven workflow step silently degrades to
    "No tools available". Pass an explicit list (even ``[]``) to override.

    ``turn_model`` is the calling turn's model override; ``None`` (the default) reads it
    from the in-flight turn (``graph.subagent_model.current_turn_model``, bound by the
    chat drivers), so a workflow step follows the model the operator picked for the
    turn — under the one precedence: the subagent's pin > the override >
    ``routing.aux_model`` > the main model (#3944, #3955). Outside a turn there is
    none and the step resolves pin > aux > main, as before.

    The subagent inherits the enclosing turn's incognito memory-write protection.

    ``profile`` names a generation profile, overriding the subagent's profile field by field.

    ``check_prompt_tools`` (default ``True``) refuses to start the subagent when the prompt
    names a tool it was never given, instead of letting it run to a "blocked" finish (#4327).
    Pass ``False`` when the prompt is your own fixed template with other steps' output
    interpolated into it: a tool name inside that data is not a request for the tool, and
    the check would refuse a step whose input merely mentions one (#4501).

    ``session_id`` supplies a ledger-only fallback identity (#4612). An enclosing
    edge or run scope's session takes precedence, so workflow steps inside a chat
    stay in that chat's session. Outside a session the workflows plugin supplies
    ``workflow:<run_id>``. This value never enters the subagent's tool state or
    telemetry session. The default ``""`` preserves existing behavior.
    """
    from graph.agent import run_manual_subagent
    from graph.subagent_model import current_turn_model
    from observability import tracing

    if extra_tools is None:
        extra_tools = list(getattr(STATE, "plugin_tools", None) or []) + list(getattr(STATE, "mcp_tools", None) or [])

    return await run_manual_subagent(
        STATE.graph_config,
        knowledge_store=getattr(STATE, "knowledge_store", None),
        scheduler=getattr(STATE, "scheduler", None),
        description=description,
        prompt=prompt,
        subagent_type=subagent_type,
        extra_tools=extra_tools,
        truncate=truncate,
        turn_model=current_turn_model() if turn_model is None else turn_model,
        check_prompt_tools=check_prompt_tools,
        ledger_session_id=session_id,
        ledger_task_id=task_id,
        profile=profile,
        incognito=not tracing.io_allowed(),
    )


def renders_ui(state: Any) -> bool:
    """Whether the client of the turn a tool runs in can display rendered UI — an artifact,
    a component chip — read from the tool's injected graph state (#4144).

    ``False`` for a plain API client that receives only the reply text (``/v1/chat/completions``,
    ``POST /api/chat``, a relay plugin's ``HOST.invoke`` turn such as Discord); ``True`` for the
    console and A2A, and whenever the state doesn't say (a host that predates the flag, a direct
    call). Read it the way you read the session id — from ``state: Annotated[Any,
    InjectedState]``, since per-turn contextvars are empty inside a tool body — and pass it on to
    a provider that shapes its reply by it, e.g. ``sdk.service("artifact.show")(...,
    renders_ui=sdk.renders_ui(state))``. A text-only reply should say what was made and that
    this client can't show it, never point at a view the client doesn't have."""
    return not (isinstance(state, dict) and state.get("renders_ui") is False)


def turn_stop_reason() -> str:
    """Why the turn this code runs under was stopped from above, or ``""``.

    Read it on a ``CancelledError`` to tell the two apart (#3940): ``""`` is a plain
    cancel (an operator's A2A ``CancelTask``, a shutdown); otherwise the stall guard ended
    the turn because it stopped making progress, and this is its message — a failure,
    not a cancel. See ``graph.turn_liveness``."""
    from graph.turn_liveness import turn_stop_reason as _reason

    return _reason()


async def complete(prompt: str, *, system: str | None = None, model_name: str | None = None) -> str:
    """Run a single **bare** LLM completion and return the text — no tools, no agent
    loop, no persona, no memory. The clean primitive for a plugin that just needs the
    model to answer a prompt (e.g. an interactive artifact calling back to the agent,
    a one-shot classifier/summarizer). Distinct from :func:`run_subagent`, which runs a
    full tool-using subagent. Uses the live config's model through the gateway; pass
    ``model_name`` to target a different model on the same gateway, ``system`` for a
    system instruction.
    """
    from langchain_core.messages import HumanMessage, SystemMessage

    from graph.llm import create_llm

    llm = create_llm(STATE.graph_config, model_name=model_name)
    messages: list[Any] = []
    if system:
        messages.append(SystemMessage(system))
    messages.append(HumanMessage(prompt))
    resp = await llm.ainvoke(messages)
    content = getattr(resp, "content", resp)
    return content if isinstance(content, str) else str(content)


# ── delivering a file with the answer (#4252) ───────────────────────────────────────────


def attach_file(ref: Any, *, name: str = "", mime: str = "", ttl_s: int | None = None) -> bool:
    """Attach a file your tool produced to THIS turn's answer, for a client that isn't the
    console. Call it from a tool body after ``registry.save_media(...)``::

        ref = registry.save_media(mp4_path, "video/mp4", {"title": title})
        sdk.attach_file(ref, name="overview.mp4")
        return f"Rendered [{title}]({ref.url})"   # the console renders the inline link

    An **A2A** client then receives the file as a ``FilePart`` on the answer artifact —
    ``{"url": <absolute signed URL>, "mediaType": mime, "filename": name}`` (the A2A 1.0
    file part) — and a ``/v1`` caller gets an absolute link appended to the content plus an
    ``attachments: [{url, mime_type, name}]`` field on the message. The console (an A2A
    ``message/stream`` client) gets the same file part stored on its task, but ignores it and
    renders the inline link instead — so keep the link in your return text.

    ``ref`` is the :class:`~infra.media.MediaRef` ``save_media`` returned, or its signed
    ``/media/…?sig=…`` URL — only files the media store serves can be attached, never an
    arbitrary URL. The link is made absolute against the agent's public base: ``A2A_PUBLIC_URL``
    (set it on any deployed agent), else the bound loopback port — the same address the A2A
    card advertises. ``name`` defaults to the stored filename; ``mime`` to the stored type.

    The delivered link EXPIRES: ``ttl_s`` seconds (default ``media.remote_link_ttl_s``, 7
    days; ``0`` = a permanent link). Past it the agent answers 403. The console's inline
    ``ref.url`` never expires. An expiring link works without a bearer, on a standalone agent
    and through a fleet hub (``/agents/<slug>/media/…``) alike: the member verifies its own
    signature. A permanent one (``ttl_s=0``) through a hub still needs the hub's bearer.

    Returns True when attached — in any A2A or ``/v1`` turn, console streams included; False
    (a no-op) outside an armed turn (e.g. a background job), after the turn's answer was
    built (a late background attach), for a non-media, unsigned or expired URL, or past 16
    files in one turn. Attaching the same content twice (or a re-run tool's fresh copy of the
    same bytes) collapses when either attachment is unnamed, keeping the given name. Two
    explicitly named attachments with different names stay separate even with identical
    bytes; a later file under the same explicit ``name`` replaces the earlier one.
    An unnamed attachment matching several named files refreshes only the first matching
    name, preserving the others.
    Files attached before a HITL pause are
    delivered with the answer of the turn that resumes it. Guard with
    ``getattr(sdk, "attach_file", None)`` on cores older than this seam (``ttl_s`` needs a
    core with #4258)."""
    from infra.media import attach_file as _attach

    return _attach(ref, name=name, mime=mime, ttl_s=ttl_s)


# ── the agent's own console URL + plugin-view deep links (#4256) ────────────────────────

# The hub's per-member tenant path (``{hub}/agents/<workspace id>``) — what the fleet supervisor
# injects as a spawned member's ``A2A_PUBLIC_URL`` so its CARD is dial-able through the hub.
_HUB_TENANT_PATH = re.compile(r"/agents/[^/]+$")


def console_url() -> str | None:
    """The base URL THIS agent's console is served on (no trailing slash), or ``None`` when
    it can't be known — so a plugin that drives its own console (records it, screenshots it,
    links into it) never guesses ``:7870``, which on a multi-agent machine is another agent::

        base = sdk.console_url()            # e.g. "http://127.0.0.1:7953"
        if base is None:
            return "pass the console URL explicitly"
        page.goto(f"{base}/app/")

    The SAME derivation as the A2A card and the absolute ``/media`` links (``infra.media``):

    1. ``A2A_PUBLIC_URL`` when set (whitespace and trailing slash trimmed) — a deployed agent's
       public address;
    2. else the bound host/port of the server running in this process — the wildcards
       (``0.0.0.0`` / ``::``) and ``localhost`` become ``127.0.0.1``; any other bind (a LAN
       interface, ``::1``) keeps its address, IPv6 bracketed, since that's what reaches it;
    3. else ``None`` — no server is serving in this process (a script, a test, the testkit).

    **Fleet members.** A member spawned by a fleet hub inherits an ``A2A_PUBLIC_URL`` of
    ``{hub}/agents/<id>``: the tenant path the hub proxies the member's A2A and API through.
    That is not a console base — the hub serves a member's console at ``{hub}/app/agent/<slug>/``,
    and an SPA loaded under ``/agents/<id>/app/`` would send its absolute ``/api`` calls to
    the hub's own agent. So on a hub-spawned member, a public URL of that shape is skipped and
    this returns the member's own bound console (its loopback port, on the same box as the
    hub and any local recorder). A member given an explicit ``A2A_PUBLIC_URL`` of any other
    shape keeps it.

    Guard with ``getattr(sdk, "console_url", None)`` on cores older than this seam."""
    from infra.media import configured_public_url, bound_base_url, console_base_url

    public = configured_public_url()
    if public and _HUB_TENANT_PATH.search(urlsplit(public).path or ""):
        try:
            from graph.workspaces.manager import is_workspace_member

            member = is_workspace_member()
        except Exception:  # noqa: BLE001 — no workspace record readable: not a member
            member = False
        if member:
            return bound_base_url() or None
    return console_base_url() or None


# A plugin id as the manifest accepts it (graph/plugins/manifest.py _VALID_PLUGIN_ID); a view id
# is free-form there (only ever matched against declared views), so anything short without
# whitespace/control characters. Mirrors apps/web/src/lib/viewDeepLink.ts.
_VIEW_LINK_PLUGIN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
_VIEW_LINK_VIEW_ID = re.compile(r"^[^\s\x00-\x1f\x7f]{1,100}$")  # free-form in manifests
_VIEW_LINK_MAX_QUERY = 2048  # the console's MAX_VIEW_QUERY


def view_url(plugin_id: str, view_id: str | None = None, params: Any = None) -> str | None:
    """An absolute console link that opens one of this agent's plugin views and hands the page
    ``params`` in its own ``location.search`` — for a QR label, a notification, an email::

        url = sdk.view_url("inventory", "view", {"bin": "B07"})
        # → "https://hub.example.ts.net/app/agent/merchantAgent-6604/?plugin=inventory&view=view&vp=bin%3DB07"

    The console reads ``?plugin=<id>&view=<view_id>&vp=<urlencoded params>`` on load (the same
    ``{plugin, view}`` pair as the ``ui.navigate`` intent; a blank view = the plugin's first),
    opens that view on desktop or the mobile shell, appends ``vp`` to the view's iframe src and
    strips the keys from the address bar. The path the frame loads always comes from the view
    the plugin declared, never from the link.

    The base is the address a person can actually open:

    1. on a hub-spawned fleet member (``A2A_PUBLIC_URL`` = ``{hub}/agents/<id>``) — the hub's
       slug window for this member, ``{hub}/app/agent/<id>/``, since the member's own loopback
       port is unreachable from a phone;
    2. else the declared public console (``network.public_console_url``) — ``{origin}/app/``;
    3. else :func:`console_url` — ``{base}/app/``;
    4. else ``None`` (no server in this process).

    ``params`` is a mapping (or a list of pairs, or an already-encoded query string) of plain
    query data, at most 2048 encoded characters. Raises ``ValueError`` on an id the console would
    refuse or an oversized query, so a bad label fails when it's minted, not when it's scanned.

    Guard with ``getattr(sdk, "view_url", None)`` on cores older than this seam."""
    from urllib.parse import parse_qsl, quote, urlencode

    from infra.media import configured_public_url

    pid = str(plugin_id or "").strip()
    if not _VIEW_LINK_PLUGIN_ID.match(pid):
        raise ValueError(f"view_url: {plugin_id!r} is not a plugin id")
    vid = str(view_id or "").strip()
    if vid and not _VIEW_LINK_VIEW_ID.match(vid):
        raise ValueError(f"view_url: {view_id!r} is not a view id")
    if params is None or params == "":
        vp = ""
    elif isinstance(params, str):
        vp = urlencode(parse_qsl(params.lstrip("?"), keep_blank_values=True))
    else:
        pairs = params.items() if hasattr(params, "items") else params
        vp = urlencode([(str(k), "" if v is None else str(v)) for k, v in pairs])
    if len(vp) > _VIEW_LINK_MAX_QUERY:
        raise ValueError(f"view_url: params encode to {len(vp)} characters; the console takes {_VIEW_LINK_MAX_QUERY}")

    public = configured_public_url()
    tenant = _HUB_TENANT_PATH.search(urlsplit(public).path or "") if public else None
    if tenant:
        # Only a hub-spawned member gets the hub's slug window — the same rule console_url()
        # applies to this URL shape. Anyone else with such an A2A_PUBLIC_URL keeps the plain base.
        try:
            from graph.workspaces.manager import is_workspace_member

            if not is_workspace_member():
                tenant = None
        except Exception:  # noqa: BLE001 — no workspace record readable: not a member
            tenant = None
    if tenant:
        slug = tenant.group(0).rsplit("/", 1)[-1]
        base = f"{public[: len(public) - len(tenant.group(0))]}/app/agent/{quote(slug, safe='')}/"
    else:
        try:
            from security.public_console import public_origin

            origin = public_origin()
        except Exception:  # noqa: BLE001 — no public console module state
            origin = ""
        root = origin or console_url()
        if not root:
            return None
        base = f"{root.rstrip('/')}/app/"
    query = [("plugin", pid)]
    if vid:
        query.append(("view", vid))
    if vp:
        query.append(("vp", vp))
    return f"{base}?{urlencode(query)}"


# ── model in-flight priority (the plugin↔limiter channel, ADR 0115 D6) ──────────────────
# The gateway in-flight limiter (graph/llm_limiter.py) serves queued model calls by class —
# `interactive` (a chat turn an operator is watching) ahead of `default` ahead of `bulk`
# (wide fan-outs, sweeps, review-panel finders) — reading the class from a ContextVar at
# slot acquisition. Core tags the obvious callers (`server/chat.py` → interactive chat turns,
# `plugins/workflows/engine.py` → recipe fan-outs); `llm_priority` is the seam a plugin uses
# to mark its own burst of model work, e.g. pr-reviewer marking its review panels `bulk` so
# they queue behind an operator's chat on a saturated lane.

# Reuse the priority ContextVar helpers from the host-free limiter module, so `llm_priority`
# writes the SAME class the limiter reads at acquisition (the constants stay one definition).
from graph.llm_limiter import PRIORITIES as _LLM_PRIORITIES  # noqa: E402
from graph.llm_limiter import reset_priority as _reset_llm_priority  # noqa: E402
from graph.llm_limiter import set_priority as _set_llm_priority  # noqa: E402


class _LlmPriorityScope:
    """The scope object :func:`llm_priority` returns. One implementation backs both ``with``
    and ``async with`` — entering/leaving the class is synchronous either way — so a plugin
    uses whichever form its call site is. Restores the enclosing class on exit via the
    ContextVar token, so scopes nest cleanly."""

    __slots__ = ("_priority", "_token")

    def __init__(self, priority: str) -> None:
        self._priority = priority
        self._token = None

    def __enter__(self) -> str:
        self._token = _set_llm_priority(self._priority)
        return self._priority

    def __exit__(self, *_exc: object) -> bool:
        if self._token is not None:
            _reset_llm_priority(self._token)
            self._token = None
        return False

    async def __aenter__(self) -> str:
        return self.__enter__()

    async def __aexit__(self, *_exc: object) -> bool:
        return self.__exit__(*_exc)


def llm_priority(cls: str) -> _LlmPriorityScope:
    """Run a block of model calls under the ADR 0115 D6 priority class ``cls`` on the gateway
    in-flight limiter, restoring the previous class on exit.

    When a lane is saturated the limiter serves waiters by class — ``interactive`` (a chat
    turn an operator is watching) first, then ``default`` (A2A / background / scheduled
    turns), then ``bulk`` (wide fan-outs, sweeps, review-panel finders) — with a slot
    reserved for interactive callers. A plugin running a burst of non-urgent model work marks
    it ``bulk`` so it queues behind an operator's chat instead of racing it::

        from graph import sdk

        async with sdk.llm_priority("bulk"):
            await asyncio.gather(*(run_finder(f) for f in finders))

    Usable as either ``with`` or ``async with`` — pick whichever the call site is. The class
    is carried in a ``contextvars.ContextVar``, so any subagent / ``asyncio`` task spawned
    inside the block inherits it, and nested scopes restore the enclosing class on exit. When
    the limiter is off (``model.max_inflight: 0``, the default) the class is still set but
    costs nothing — acquisition is a pass-through.

    Args:
        cls: one of ``"interactive"`` / ``"default"`` / ``"bulk"``.

    Raises:
        ValueError: if ``cls`` is not one of the three classes — the message names the valid
            ones.
    """
    cls = str(cls or "").strip()
    if cls not in _LLM_PRIORITIES:
        raise ValueError(f"unknown llm priority {cls!r}; expected one of {', '.join(_LLM_PRIORITIES)}")
    return _LlmPriorityScope(cls)


def llm_lanes() -> dict:
    """The ADR 0115 D8 gateway in-flight-limiter snapshot for this process, read straight
    out of memory (no HTTP, no DB).

    The same payload the operator console reads over ``GET /api/telemetry/llm-lanes``, but
    a plugin running *inside* the agent process (pr-reviewer's review panels, say) reads it
    here without a round-trip. Use it to tell a lane that is *deliberately* queuing from a
    gateway that has gone slow: high ``queued`` / ``wait_p90_s_5m`` or ``saturated: true``
    with slots full is local back-pressure this process is applying on purpose; retries or
    timeouts while slots are NOT saturated point at the gateway itself.

    Returns:
        ``{"enabled": bool, "generated_at": iso, "lanes": [...]}``. ``enabled`` is false
        (and ``lanes`` empty) when the limiter is off (``model.max_inflight: 0``, the
        default). Each lane entry carries ``lane``, ``limit``, ``reserve``, ``inflight``,
        ``queued``, ``queued_by_priority`` (interactive/default/bulk), ``oldest_wait_s``,
        ``wait_p50_s_5m`` / ``wait_p90_s_5m``, ``queue_timeouts_5m`` and ``saturated``
        (``queued > 0`` held continuously for 60 s or more).
    """
    from graph import llm_limiter

    return llm_limiter.snapshot()


# ── knowledge graph (the plugin↔knowledge channel, ADR 0043 — "shared knowledge") ──
# The consumption SDK exposed run_subagent/complete but not the knowledge store, so a
# plugin couldn't ground its work in (or contribute to) what the agent knows. These
# thin accessors close that: the coding loop reads distilled lessons to inject into
# a coder's prompt; the loop-retro writes recurring failures back as searchable chunks.
# knowledge_purge + the epoch tag (#1634) are the LIFECYCLE half — a long-running
# plugin's knowledge can become actively wrong (spacetraders: weekly universe wipes),
# so it needs a way to retire a bucket (purge) or scope retrieval to the current era
# (epoch) without core knowing the plugin's reset semantics. All degrade to a no-op
# ([] / None / 0) when no store is configured, and run the (HTTP-embedding) store
# call off the event loop.


async def knowledge_search(
    query: str, *, k: int = 5, domain: str | None = None, epoch: str | None = None
) -> list[dict]:
    """Search the agent's knowledge graph (hybrid FTS5 + embeddings); return the top-``k``
    matching chunks (each a dict with ``preview``/``content``, ``domain``, ``score`` …),
    or ``[]`` when no store is configured. ``domain`` scopes to one bucket
    (e.g. ``"loop-lessons"``); ``epoch`` (#1634) scopes to chunks tagged with exactly
    that era via ``knowledge_add(..., epoch=...)`` — out-of-era and untagged chunks
    don't match (both search modes filter). ``None`` = unfiltered."""
    store = getattr(STATE, "knowledge_store", None)
    if store is None:
        return []
    if epoch is None:
        # Only pass epoch when set — an ADR 0031 plugin backend predating the epoch
        # kwarg keeps working untouched on the common unfiltered path.
        return await asyncio.to_thread(store.search, query, k=k, domain=domain)
    return await asyncio.to_thread(store.search, query, k=k, domain=domain, epoch=epoch)


async def knowledge_add(
    content: str,
    *,
    domain: str = "general",
    heading: str | None = None,
    epoch: str | None = None,
    memory_kind: str | None = None,
    delivery_policy: str | None = None,
    review_state: str | None = None,
    expires_at: str | None = None,
) -> int | None:
    """Add one chunk to the agent's knowledge graph; return its id, or ``None`` when no
    store is configured / it was a no-op. ``domain`` is the bucket, ``heading`` an
    optional title — e.g. ``knowledge_add(lesson, domain="loop-lessons", heading=cls)``.
    ``epoch`` (#1634) tags the chunk with the era it was learned in — an opaque string,
    typically a reset date (``epoch="2026-06-29"``). On the next wipe the plugin just
    searches with the NEW epoch: old lessons stay for post-mortems but stop matching.
    ``memory_kind`` / ``delivery_policy`` (ADR 0108 D4) are the typed-memory columns —
    what the chunk IS (``"fact"``, ``"note"``, ``"reference"``, …) and WHEN it enters the
    prompt (``"always"`` / ``"retrieved"`` / ``"on_demand"``). ``review_state`` /
    ``expires_at`` (ADR 0108 D7) are the write lifecycle: whether an operator has
    confirmed the row (``"confirmed"`` / ``"pending"`` / ``"rejected"``) and an optional
    ISO-8601 UTC timestamp after which it lapses. Omitted = the store's own stamping:
    kind inferred from the domain, retrieved, ``"pending"`` (a plugin write is not
    operator intent), no expiry."""
    if review_state is not None:
        # Boundary validation (like the tool-side delivery_policy check): a plugin
        # passing a verdict no filter would ever match is a bug worth a clear error,
        # not a silently-pending row.
        from knowledge.store import REVIEW_STATES

        review_state = str(review_state).strip().lower()
        if review_state not in REVIEW_STATES:
            raise ValueError(f"review_state must be one of {', '.join(sorted(REVIEW_STATES))} (got {review_state!r})")
    store = getattr(STATE, "knowledge_store", None)
    if store is None:
        return None
    # Only pass the optional columns a caller actually set — an ADR 0031 plugin backend
    # predating a kwarg keeps working untouched on the common path.
    extra: dict[str, str] = {}
    if epoch is not None:
        extra["epoch"] = epoch
    if memory_kind is not None:
        extra["memory_kind"] = memory_kind
    if delivery_policy is not None:
        extra["delivery_policy"] = delivery_policy
    if review_state is not None:
        extra["review_state"] = review_state
    if expires_at is not None:
        extra["expires_at"] = expires_at
    return await asyncio.to_thread(store.add_chunk, content, domain=domain, heading=heading, **extra)


async def knowledge_purge(domain: str, *, before: str | None = None) -> int:
    """HARD-delete every chunk in ``domain`` — optionally only those created strictly
    before ``before`` (an ISO-8601 timestamp) — and return how many were removed.

    The knowledge-lifecycle primitive (#1634): retire a bucket of now-wrong lessons
    (``knowledge_purge("st-routes")``) or expire just the stale tail
    (``knowledge_purge("st-routes", before="2026-06-01")``). Deletes consistently from
    every index (main rows, FTS, vectors); on a layered store only the PRIVATE tier is
    purged — the shared commons is curated, never bulk-deleted. Keep-for-audit
    retirement is the ``epoch`` tag instead (see :func:`knowledge_add`). Returns 0 when
    no store is configured (or the backend has no ``purge_domain``), when ``domain`` is
    empty, or when ``before`` is unparseable — it refuses rather than risk deleting the
    wrong rows."""
    store = getattr(STATE, "knowledge_store", None)
    purge = getattr(store, "purge_domain", None)
    if store is None or not callable(purge):
        return 0
    return await asyncio.to_thread(purge, domain, before=before)


# ── durable memory (ADR 0125) ──────────────────────────────────────────────────────────
# memory_search / memory_save tap the CORE MemoryStore (STATE.memory_store) — preferences,
# decisions, standing rules and facts the agent deliberately keeps — kept separate from the
# knowledge graph (knowledge_search/_add, over the KnowledgeStore chunks). Both degrade to a
# no-op ([] / None) when no memory store is configured, and run off the event loop.


async def memory_search(query: str, *, k: int = 5, kind: str | None = None) -> list[dict]:
    """Search the agent's durable MEMORY and return the top-``k`` matching entries as dicts
    (each the ``MemoryEntry`` fields: ``id``, ``kind``, ``subject``, ``content``, ``delivery``,
    ``review_state``, ``provenance`` …), or ``[]`` when no memory store is configured. ``kind``
    scopes to one of ``profile|standing|fact|decision``. Memory only — ingested documents are
    :func:`knowledge_search`, and prior-conversation history is the session-search path."""
    from dataclasses import asdict

    store = getattr(STATE, "memory_store", None)
    if store is None:
        return []
    entries = await asyncio.to_thread(store.search, query, k, kind=kind)
    return [asdict(e) for e in entries]


async def memory_save(
    content: str, *, kind: str = "fact", subject: str | None = None, heading: str | None = None
) -> int | None:
    """Save one durable memory and return its id, or ``None`` when no memory store is
    configured. A plugin write is ``provenance="agent"`` and starts ``review_state="pending"``
    (the store stamps it) until an operator confirms it. ``kind`` is ``profile|standing|fact|
    decision`` (default ``fact``); ``subject`` is the entity it is ABOUT, so a later fact on
    the same subject can supersede it; ``heading`` is an optional short label. For an ingested
    document use :func:`knowledge_add` instead."""
    store = getattr(STATE, "memory_store", None)
    if store is None:
        return None
    return await asyncio.to_thread(
        lambda: store.add(content, kind=kind, provenance="agent", subject=subject, heading=heading)
    )


# ── goal-driven recurring loop (the OODA pattern) ──────────────────────────────────────
# Composing a self-driving "run a tick every N toward a goal until its verifier passes" loop
# means stitching three primitives by hand: a WATCH ground-truthed by a plugin verifier
# (ADR 0067), the scheduler (a recurring prompt, ADR 0003/0053), and a watch hook for the
# teardown. run_in_session / create_watch / schedule_recurring are those primitives;
# start_goal_loop / stop_goal_loop (below) are the one-call sugar over them (#2060 — the
# monitor-goal originals were removed with ADR 0067; these are their watch-based return).


def run_in_session(
    session_id: str,
    prompt: str,
    *,
    delay_seconds: float = 0.0,
    job_id: str | None = None,
    enqueue_key: str | None = None,
    home_copy: bool = True,
) -> dict:
    """Enqueue ``prompt`` as a one-shot agent turn in ``session_id`` — non-blocking.

    This is the primitive behind "when a goal fires, prompt the agent." Call it from a
    goal ``on_achieved`` / ``on_failed`` hook (``registry.register_goal_hook(...)``) — or
    any plugin event handler — with a prompt built from the terminal ``GoalState`` (its
    ``condition`` / ``last_reason`` / ``last_evidence``), and the agent runs a follow-up
    turn (with that session's memory and full tool set) reacting to what just happened::

        async def on_achieved(goal):
            sdk.run_in_session(
                goal.session_id,
                f"The goal '{goal.condition}' just completed. Evidence: {goal.last_evidence}. "
                f"Write up a summary and open the follow-up PR.",
            )
        registry.register_goal_hook(on_achieved=on_achieved)

    Mechanics: it schedules a **one-shot** job (an ISO fire time, not a cron) into the
    session's context via the scheduler, so the turn runs on the normal fire path (the
    same loopback A2A call cron ticks use) and the caller returns immediately. It NEVER
    runs the turn inline, so it is safe to call from a goal hook / monitor tick without
    blocking it.

    Args:
        session_id: the A2A contextId to run the turn in (e.g. ``goal.session_id``).
            An explicit chat/goal/job session is a deliberate continuation and keeps
            its context; passing the Activity context requests an isolated background
            job session instead (ADR 0129) — the scheduler assigns the turn a durable
            ``job:`` execution owner of its own, never the shared Activity thread.
        prompt: the message the agent processes as a turn.
        delay_seconds: fire at now + this delay (default 0 → the next poll tick, ~1s).
        job_id: a stable id so a re-call REPLACES the pending one-shot (idempotent).
            Replacement is pending-only (ADR 0129): a fire already accepted or parked
            keeps its occurrence and execution owner, and the re-added turn queues
            behind it under the same owner instead of superseding it.
        enqueue_key: optional durable enqueue receipt key. Reusing it acknowledges
            the original enqueue, even after completion; it never replaces or replays it.
        home_copy: also post the turn's result to Home. Pass ``False`` when the reply in
            ``session_id`` is enough.

    Returns ``{"ok", "job_id", "fires_at", "message"}``; ``ok=False`` with a readable
    message when the scheduler is unavailable or the inputs are bad.
    """
    scheduler = STATE.scheduler
    if scheduler is None:
        return {"ok": False, "message": "scheduler unavailable — cannot enqueue a turn"}
    if not (session_id or "").strip():
        return {"ok": False, "message": "session_id is required"}
    if not (prompt or "").strip():
        return {"ok": False, "message": "prompt is required"}
    from datetime import UTC, datetime, timedelta

    fires_at = (datetime.now(UTC) + timedelta(seconds=max(0.0, delay_seconds))).isoformat()
    # Idempotent replace: add_job RAISES on a duplicate id (it never overwrites), so drop
    # any pending one-shot with this id first — a re-call re-arms rather than colliding.
    if job_id and enqueue_key is None:
        scheduler.cancel_job(job_id)
    try:
        options = {"enqueue_key": enqueue_key} if enqueue_key is not None else {}
        if not home_copy:
            # A turn that ran in its own origin chat is already delivered; one with no origin goes to Home.
            options["origin_session"] = session_id
        job = scheduler.add_job(prompt, fires_at, job_id=job_id, context_id=session_id, **options)
    except ValueError as e:
        return {"ok": False, "message": f"could not enqueue turn: {e}"}
    return {
        "ok": True,
        "job_id": job.id,
        "fires_at": job.next_fire if enqueue_key is not None else fires_at,
        "message": f"turn enqueued in session {session_id!r} (fires {'now' if delay_seconds <= 0 else f'+{delay_seconds:g}s'})",
    }


def create_watch(
    *,
    condition: str,
    verifier: str,
    verifier_args: dict | None = None,
    watch_id: str | None = None,
    interval_s: float | None = None,
    deadline: float | None = None,
    stall_after: int | None = None,
    run_prompt: str = "",
    run_session: str = "",
    trigger: str = "met",
    repeat: bool = False,
) -> dict:
    """Register a WATCH from a plugin (ADR 0067): poll ``condition`` — ground-truthed by the
    plugin verifier named ``verifier`` (``"<plugin-id>:<name>"``) — on a cadence, and when it
    trips run ``run_prompt`` as a follow-up turn in ``run_session`` (via :func:`run_in_session`)
    and fire ``on_met`` hooks. Plugin-verifier only (like a set_goal-tool goal); hold as MANY as
    ``trigger`` + ``repeat`` decide WHEN it fires and whether firing ends it:
    ``met``/``False`` is the default one-shot tripwire; ``met``/``True`` fires on every rising
    EDGE of the predicate (never per-tick while it stays true); ``change``/``True`` is a
    standing monitor — it fires whenever the verifier's evidence MOVES, whatever the predicate
    says, and calls ``on_changed`` rather than ``on_met``. A repeating watch only ends on its
    deadline or an explicit clear, so give it one if it shouldn't run forever.

    you like (unlike a monitor goal, which is one-per-session). Returns ``{"ok", "watch_id",
    "message"}`` — ok=False with a readable message if the subsystem is off or the verifier is
    rejected."""
    controller = STATE.watch_controller
    if controller is None:
        return {"ok": False, "watch_id": None, "message": "watch system unavailable (no watch_controller)"}
    ok, msg, watch = controller.create(
        condition=condition,
        verifier={"type": "plugin", "check": verifier, "args": verifier_args or {}},
        watch_id=watch_id,
        interval_s=interval_s,
        deadline=deadline,
        stall_after=stall_after,
        run_prompt=run_prompt,
        run_session=run_session,
        trigger=trigger,
        repeat=repeat,
        trusted=False,
    )
    return {"ok": ok, "watch_id": watch.id if watch else None, "message": msg}


def list_watches(prefix: str = "") -> list[dict]:
    """List the registered watches — each ``{"id", "condition", "status", "verifier"}`` —
    optionally filtered to ids starting with ``prefix``. This is the read half
    :func:`create_watch` was missing (#1638): a plugin that arms a watch *suite* under
    stable ids (``st-credits``, ``st-contract`` …) lists its own with
    ``list_watches("st-")`` to verify the suite or render it on a dashboard, and —
    paired with :func:`clear_watch` — reconciles on upgrade: clear the ids no longer in
    its spec set, then create/replace the rest (stable-id replace alone only heals specs
    that still exist; a renamed/dropped spec would keep polling forever). Returns ``[]``
    when the watch system is unavailable."""
    from copy import deepcopy

    controller = STATE.watch_controller
    if controller is None:
        return []
    return [
        # deepcopy: the verifier spec nests dicts (``args``) — hand the caller a snapshot,
        # not a mutable reference into the stored watch.
        {"id": w.id, "condition": w.condition, "status": w.status, "verifier": deepcopy(w.verifier)}
        for w in controller.list_watches()
        if w.id.startswith(prefix)
    ]


def clear_watch(watch_id: str) -> bool:
    """Remove the watch ``watch_id`` (it stops being polled; its state is deleted).
    Returns ``True`` if it existed, ``False`` when it didn't — or when the watch system
    is unavailable. The remove half of the :func:`list_watches` reconcile pattern."""
    controller = STATE.watch_controller
    if controller is None:
        return False
    return controller.clear(watch_id)


async def update_watch(watch_id: str, **fields) -> dict:
    """Edit a live watch in place — ``{"ok", "watch_id", "message"}``.

    Accepts any of ``condition`` / ``interval_s`` / ``deadline`` / ``stall_after`` /
    ``run_prompt`` / ``run_session``; an omitted field is untouched, and passing ``None``
    CLEARS one (``deadline=None`` drops the expiry). Async, unlike its sibling
    :func:`create_watch`, because the edit takes the controller's per-watch lock so it can't
    interleave with a tick that is mid-evaluation on the same watch.

    A plugin may only edit a watch whose verifier is ``plugin`` — the same trust boundary
    :func:`create_watch` enforces (ADR 0067 D4) — and cannot change the verifier at all.
    Terminal watches are immutable; create a new one.

    This completes the reconcile loop that :func:`list_watches` / :func:`clear_watch` began
    (#1638): a plugin whose spec changed a threshold no longer has to clear and recreate,
    which reset the watch's accumulated stall state every time it shipped a tweak."""
    controller = STATE.watch_controller
    if controller is None:
        return {"ok": False, "watch_id": watch_id, "message": "watch system unavailable (no watch_controller)"}
    ok, msg, watch = await controller.update(watch_id, trusted=False, **fields)
    return {"ok": ok, "watch_id": watch.id if watch else watch_id, "message": msg}


_DURATION = re.compile(r"^\s*(\d+)\s*([mhd])\s*$", re.IGNORECASE)
# The shared id segment tying a loop's two halves together: the tick job is
# ``plugin:<plugin_id>:goal-loop:<loop_id>`` (schedule_recurring's namespacing) and the watch
# is ``<plugin_id>:goal-loop:<loop_id>`` — both derived, so stop_goal_loop (and a watch
# ``on_met`` hook doing prefix matching) re-derives them from (plugin_id, loop_id) alone.
_GOAL_LOOP_SEG = "goal-loop"


def _to_cron(every: str) -> str:
    """A 5-field cron passes through; a duration shorthand (``"15m"`` / ``"2h"`` / ``"1d"``)
    is converted to cron. Raises ValueError on anything else."""
    from scheduler.interface import is_cron

    s = (every or "").strip()
    if is_cron(s):
        return s
    m = _DURATION.match(s)
    if not m:
        raise ValueError(f"{every!r} is not a 5-field cron or a duration like '15m'/'2h'/'1d'")
    n, unit = int(m.group(1)), m.group(2).lower()
    if n < 1:
        raise ValueError("duration must be >= 1")
    if unit == "m":
        if n > 59:
            raise ValueError("minutes must be 1–59 (use '1h' for 60)")
        return f"*/{n} * * * *"
    if unit == "h":
        if n > 23:
            raise ValueError("hours must be 1–23 (use '1d' for 24)")
        return f"0 */{n} * * *"
    if n > 31:
        raise ValueError("days must be 1–31")
    return f"0 0 */{n} * *"


def start_goal_loop(
    *,
    goal: str,
    verifier: str,
    every: str,
    prompt: str,
    plugin_id: str,
    loop_id: str,
    session_id: str = "",
    verifier_args: dict | None = None,
    done_prompt: str = "",
    timezone: str | None = None,
    interval_s: float | None = None,
    deadline: float | None = None,
    stall_after: int | None = None,
) -> dict:
    """Wire a goal-driven recurring loop in ONE call (the OODA / self-improving pattern):
    arm a WATCH on ``goal`` — ground-truthed by the plugin verifier ``verifier`` — and
    schedule the recurring ``prompt`` tick that drives it. Sugar over :func:`create_watch` +
    :func:`schedule_recurring` under a shared derived id (#2060); goals themselves stay
    drive-only (ADR 0067) — the "wait for the metric" half IS the watch.

    The tick keeps firing until torn down: call :func:`stop_goal_loop` from a watch
    ``on_met`` hook for a self-retiring cadence (or from a stop tool). Register the
    verifier — and that hook — in ``register()`` first; pass ``session_id`` from your
    tool's ``InjectedState`` so the tick (and the ``done_prompt`` reaction) run in the
    caller's session::

        from graph.sdk import start_goal_loop, stop_goal_loop

        start_goal_loop(goal="reach 1M credits", verifier="fleet:credits",
                        verifier_args={"min": 1_000_000}, every="30m",
                        prompt="Run the OODA tick and report.",
                        plugin_id=registry.plugin_id, loop_id="credits-1m",
                        session_id=sid)

        PREFIX = f"{PLUGIN_ID}:goal-loop:"
        async def on_met(watch):                       # self-retiring cadence
            if watch.id.startswith(PREFIX):
                stop_goal_loop(plugin_id=PLUGIN_ID, loop_id=watch.id.removeprefix(PREFIX))
        registry.register_watch_hook(on_met=on_met)

    Idempotent by (``plugin_id``, ``loop_id``): a re-call REPLACES both the pending tick and
    the watch, so a plugin re-arms in ``register()`` without colliding. If the tick can't be
    scheduled the watch is rolled back — never half a loop.

    Args:
        goal: the condition the watch verifies (e.g. ``"reach 1,000,000 credits"``).
        verifier: the registered plugin verifier name, ``"<plugin-id>:<name>"``.
        every: the tick cadence — a 5-field cron (``"0 */6 * * *"``) or a duration
            shorthand ``"15m"`` / ``"2h"`` / ``"1d"``.
        prompt: the recurring tick prompt (e.g. "Run the manage-the-fleet OODA tick …").
        plugin_id: the owning plugin's id (``registry.plugin_id``) — the tick job rides
            the plugin namespace, so disable/uninstall sweeps it. ``':'`` is rejected.
        loop_id: a stable plugin-local id for this loop (e.g. ``"credits-1m"``).
        session_id: the session the tick fires into; empty → the durable Activity thread.
        verifier_args: declarative args for the verifier (e.g. ``{"min": 1000000}``).
        done_prompt: optional follow-up turn to run (in ``session_id``) when the watch
            trips — the wrap-up/celebration half. Requires a non-empty ``session_id``.
        timezone: IANA tz the cron is evaluated in (None = UTC).
        interval_s, deadline, stall_after: watch knobs, passed through to
            :func:`create_watch` (poll floor / epoch-seconds deadline / stall hook).

    Returns ``{"ok", "goal", "loop_id", "watch_id", "job_id", "schedule", "message"}``;
    ``ok=False`` with a readable message when a subsystem is off or the inputs are bad.
    """
    plugin_id = (plugin_id or "").strip()
    loop_id = (loop_id or "").strip()
    if not plugin_id or ":" in plugin_id:
        return {"ok": False, "message": "plugin_id is required (and must not contain ':')"}
    if not loop_id:
        return {"ok": False, "message": "loop_id is required"}
    if done_prompt.strip() and not (session_id or "").strip():
        return {"ok": False, "message": "done_prompt needs a session_id to run the follow-up turn in"}
    try:
        schedule = _to_cron(every)
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    watch_id = f"{plugin_id}:{_GOAL_LOOP_SEG}:{loop_id}"
    watched = create_watch(
        condition=goal,
        verifier=verifier,
        verifier_args=verifier_args,
        watch_id=watch_id,
        interval_s=interval_s,
        deadline=deadline,
        stall_after=stall_after,
        run_prompt=done_prompt,
        run_session=(session_id or "").strip() if done_prompt.strip() else "",
    )
    if not watched.get("ok"):
        return {"ok": False, "message": f"goal watch not set: {watched.get('message')}"}
    scheduled = schedule_recurring(
        prompt,
        schedule,
        plugin_id=plugin_id,
        job_id=f"{_GOAL_LOOP_SEG}:{loop_id}",
        session=session_id,
        timezone=timezone,
    )
    if not scheduled.get("ok"):
        clear_watch(watch_id)  # roll back — a watch nothing drives would just sit there
        return {"ok": False, "message": f"tick not scheduled: {scheduled.get('message')}"}
    return {
        "ok": True,
        "goal": goal,
        "loop_id": loop_id,
        "watch_id": watch_id,
        "job_id": scheduled["job_id"],
        "schedule": schedule,
        "message": f"goal loop started — {goal} · tick {schedule} · watch {watch_id}",
    }


def stop_goal_loop(*, plugin_id: str, loop_id: str) -> dict:
    """Tear down the goal loop (``plugin_id``, ``loop_id``): cancel its recurring tick and
    clear its watch — both re-derived, so the caller only holds the two ids it started the
    loop with. Idempotent: stopping an absent loop is ``ok=True`` with both flags False.
    Call it from a watch ``on_met`` hook (the self-retiring pattern in
    :func:`start_goal_loop`'s example), a stop tool, or when winding down."""
    plugin_id = (plugin_id or "").strip()
    loop_id = (loop_id or "").strip()
    if not plugin_id or ":" in plugin_id or not loop_id:
        return {
            "ok": False,
            "job_cancelled": False,
            "watch_cleared": False,
            "message": "plugin_id (without ':') and loop_id are required",
        }
    cancelled = cancel_scheduled(f"{_GOAL_LOOP_SEG}:{loop_id}", plugin_id=plugin_id)
    cleared = clear_watch(f"{plugin_id}:{_GOAL_LOOP_SEG}:{loop_id}")
    return {
        "ok": True,
        "job_cancelled": cancelled,
        "watch_cleared": cleared,
        "message": f"goal loop {loop_id!r} stopped "
        f"(tick {'cancelled' if cancelled else 'absent'}, watch {'cleared' if cleared else 'absent'})",
    }


# ── background jobs (ADR 0050 spawn + ADR 0070 results pipeline) ───────────────────────
# Detached campaign work — "chart the frontier and report back" — is naturally a
# background subagent job, but the manager only had a tool-path consumer: a plugin had to
# reach into ``runtime.state.STATE.background_mgr`` and mirror what the ``task`` tool
# does. This thin pair closes that hole. A job spawned here rides the FULL ADR 0070
# results pipeline for free: push-resume nudge into ``origin_session`` at completion,
# KB-indexed report (``source_type="background_report"``), the console report card, and
# the ``GET /api/background/{id}`` route.


def in_background_slot() -> bool:
    """True when awaiting another background step could deadlock this coordinator.

    Covers work run by :func:`spawn_work` and tools inside a background agent turn.
    """
    mgr = STATE.background_mgr
    return mgr is not None and mgr.holds_slot()


async def run_background_step(work, *, timeout: float | None = None):
    """Await a zero-argument async callable under the instance background limit.

    For a coordinator that already owns the run, calls outside a background
    slot and needs the typed result directly. The timeout in seconds starts
    after admission. Cancellation propagates. No separate job, notification
    or retry is created. Raises RuntimeError if background work is disabled
    or the caller already holds a background slot.
    For an independently tracked report use :func:`spawn_background`.
    """
    mgr = STATE.background_mgr
    if mgr is None:
        raise RuntimeError("Background execution is unavailable")
    return await mgr.run_step(work, timeout=timeout)


async def spawn_background(
    prompt: str,
    *,
    subagent_type: str,
    origin_session: str,
    label: str | None = None,
) -> dict:
    """Spawn a detached background subagent job (ADR 0050) and return immediately.

    The job runs as its own detached A2A turn under the ``subagent_type`` role; when it
    finishes, the ADR 0070 pipeline delivers the report — a push-resume nudge into
    ``origin_session``, the notified-gated ``<task-notification>`` drain, knowledge-store
    indexing, and the console report card. Poll in between with
    :func:`background_status` (e.g. to render campaign progress on a plugin dashboard).

    Args:
        prompt: detailed instructions for the background worker.
        subagent_type: which subagent role runs the job — one of the registered roster
            (:func:`subagent_types`), plugin-contributed subagents included.
        origin_session: the chat session the report drains back into (and gets the
            completion nudge). Required — a job with no origin has nowhere to report.
        label: short human description for the job card / report heading. Defaults to
            the first line of ``prompt`` (clipped).

    Returns ``{"ok", "task_id", "message"}`` — ``task_id`` is the ``bg-…`` job id (the
    handle for :func:`background_status`, cancel, and the by-id API route); ``ok=False``
    with a readable message when the background subsystem is off or the inputs are bad.
    """
    mgr = STATE.background_mgr
    if mgr is None:
        return {"ok": False, "task_id": None, "message": "background subsystem unavailable (no background_mgr)"}
    if not (prompt or "").strip():
        return {"ok": False, "task_id": None, "message": "prompt is required"}
    if not (origin_session or "").strip():
        return {"ok": False, "task_id": None, "message": "origin_session is required"}
    from graph.subagents.config import SUBAGENT_REGISTRY

    if subagent_type not in SUBAGENT_REGISTRY:
        available = ", ".join(sorted(SUBAGENT_REGISTRY)) or "(none configured)"
        return {"ok": False, "task_id": None, "message": f"unknown subagent {subagent_type!r} — available: {available}"}
    description = (label or "").strip() or prompt.strip().splitlines()[0][:80]
    from graph.subagent_model import current_turn_model

    # A plugin tool spawning from inside a turn carries that turn's model override, like
    # ``task(run_in_background=True)`` does (#3955); the subagent's pin still wins. Only
    # passed when there is one — outside a turn the spawn call is exactly as before.
    turn_model = current_turn_model()
    from graph.subagents.config import BackgroundSpawnRefused

    try:
        task_id = await mgr.spawn(
            origin_session=origin_session,
            subagent_type=subagent_type,
            description=description,
            prompt=prompt,
            **({"turn_model": turn_model} if turn_model else {}),
        )
    except BackgroundSpawnRefused as e:  # its declared tools aren't bound (#4472)
        return {"ok": False, "task_id": None, "message": str(e)}
    return {
        "ok": True,
        "task_id": task_id,
        "message": (
            f"background job {task_id} spawned ({subagent_type}: {description}) — it runs detached; "
            f"the report is delivered to session {origin_session!r} on completion"
        ),
    }


def background_status(task_id: str) -> dict:
    """Look up a background job by its ``bg-…`` id — the status-query companion to
    :func:`spawn_background`, so a plugin can render campaign progress on its own
    surface instead of being blind between launch and the ADR 0070 completion nudge.

    Returns ``{"ok", "task_id", "status", "subagent_type", "description", "created_at",
    "completed_at", "message", "delivery", "peer_task_id", "amends"}`` plus — only once the
    job is terminal (completed/failed/canceled) — ``"report"`` with the full result text.
    ``delivery`` is ``in_flight`` / ``undelivered`` / ``delivered`` (whether the outcome has
    reached the origin session); ``peer_task_id`` is the task id a peer gave a delegated
    request, blank until the peer accepted it. An unknown id
    (or the subsystem being off) returns ``ok=False`` with ``status="unknown"`` and a
    readable message. Reads the durable jobs store directly (cheap local SQLite).
    """
    mgr = STATE.background_mgr
    if mgr is None:
        return {"ok": False, "status": "unknown", "message": "background subsystem unavailable (no background_mgr)"}
    job = mgr.store.get((task_id or "").strip())
    if job is None:
        return {"ok": False, "status": "unknown", "message": f"no background job {task_id!r}"}
    out = {
        "ok": True,
        "task_id": job.id,
        "status": job.status,
        "subagent_type": job.subagent_type,
        "description": job.description,
        "created_at": job.created_at,
        "completed_at": job.completed_at,
        "message": f"background job {job.id} is {job.status}",
        # Delivery state and peer identity (#5053): whether the outcome has reached the
        # origin session yet, and the task id a peer gave a delegated request.
        "delivery": job.delivery,
        "peer_task_id": job.peer_task_id,
        "amends": job.amends,
    }
    if job.status != "running":
        out["report"] = job.result
    return out


# ── reactive rules (ADR 0039 events → one-shot turns) ──────────────────────────────────
# The canonical reactive composition is ``registry.on(topic, handler)`` →
# :func:`run_in_session` — and every plugin that wants "when X happens, have the agent
# react" writes the same glue: guard for a missing host, build the prompt from the event
# payload, pick an idempotent job_id, debounce bursts so ten events don't enqueue ten
# turns. ``react_on`` is that glue, once (#1633). Pure composition of
# ``EventBus.subscribe_handler`` (via the plugin host seam) + ``run_in_session`` —
# no new persistent state.


def react_on(
    topic: str,
    *,
    prompt: Callable[[dict], str | None],
    job_id: str,
    session: str = ACTIVITY_CONTEXT,
    debounce_s: float = 0.0,
) -> Callable[[], None]:
    """When a bus event matching ``topic`` fires, enqueue a follow-up agent turn.

    ``prompt`` is called with the full event payload (``{"event", "data", "seq"}``)
    at delivery time; return the turn's prompt text, or ``None``/empty to **skip**
    that event (cheap filtering). The turn is enqueued via :func:`run_in_session`
    with ``job_id``, so a rule re-fires idempotently (a pending turn is REPLACED,
    never duplicated)::

        unsub = sdk.react_on(
            "spacetraders.opportunity",
            prompt=lambda ev: f"A {ev['data']['margin']}% route appeared. Evaluate it.",
            job_id="spacetraders-opportunity",
            debounce_s=30,
        )

    Args:
        topic: bus topic pattern (``*`` = one segment, ``#`` = tail — any namespace;
            subscribing is read-only, like ``registry.on``).
        prompt: ``(payload) -> str | None`` — the prompt builder / filter.
        job_id: stable id for the enqueued turn (``run_in_session``'s
            idempotent-replace key). Required — it's what keeps a chatty rule from
            stacking turns.
        session: the session the turn runs in. An explicit chat/goal session is a
            deliberate continuation; the default (``ACTIVITY_CONTEXT``) requests an
            isolated background job session (ADR 0129) — the enqueued turn gets a
            durable ``job:`` execution owner of its own and never executes on the
            shared Activity thread, which receives only the result summary on its feed.
        debounce_s: > 0 coalesces a burst into ONE turn — trailing-edge: the timer
            re-arms on every qualifying event, fires ``debounce_s`` after the LAST
            one, and that last event's prompt text wins. Skipped events (``prompt``
            returned ``None``/empty) neither fire nor extend the window. Note a
            sustained stream arriving faster than ``debounce_s`` keeps deferring
            the turn (classic debounce). Thread-safe — the bus may deliver from
            worker threads.

    Returns an **unsubscribe** callable (mirroring ``registry.on``'s seam): it stops
    delivery and cancels any pending debounce timer. When no host bus is wired
    (tests, headless), logs a warning and returns a no-op unsubscribe.
    """
    import threading

    from graph.plugins.host import HOST

    if not callable(prompt):
        raise TypeError("react_on: prompt must be a callable (event payload) -> str | None")
    if not (job_id or "").strip():
        raise ValueError("react_on: a stable job_id is required (the idempotent-replace key)")
    subscribe = HOST.on
    if subscribe is None:
        log.warning("[sdk] react_on(%r) dropped — no event bus wired (non-server context)", topic)
        return lambda: None

    # Debounce state — guarded by a lock because the bus publish path is threadsafe
    # (handlers may be delivered from worker threads, e.g. a sync middleware hook).
    lock = threading.Lock()
    pending: dict[str, Any] = {"timer": None, "text": None}

    def _enqueue(text: str) -> None:
        res = run_in_session(session, text, job_id=job_id)
        if not res.get("ok"):
            log.warning("[sdk] react_on(%r): could not enqueue turn — %s", topic, res.get("message"))

    def _fire() -> None:  # timer thread — never let an exception die silently there
        with lock:
            text = pending["text"]
            pending["timer"] = None
            pending["text"] = None
        if not text:
            return
        try:
            _enqueue(text)
        except Exception:  # noqa: BLE001
            log.exception("[sdk] react_on(%r): debounced enqueue failed", topic)

    def _handler(payload: dict) -> None:
        text = prompt(payload)
        if not (text or "").strip():
            return  # filtered — a skipped event doesn't extend the debounce window
        if debounce_s <= 0:
            _enqueue(text)
            return
        with lock:
            pending["text"] = text  # last event in the burst wins
            timer = pending["timer"]
            if timer is not None:
                timer.cancel()
            timer = threading.Timer(debounce_s, _fire)
            timer.daemon = True
            pending["timer"] = timer
            timer.start()

    unsubscribe = subscribe(topic, _handler)

    def _unsubscribe() -> None:
        if callable(unsubscribe):
            unsubscribe()
        with lock:
            timer = pending["timer"]
            pending["timer"] = None
            pending["text"] = None
        if timer is not None:
            timer.cancel()

    return _unsubscribe


# ── plugin-owned recurring jobs (#1642) ─────────────────────────────────────────────
# run_in_session covers one-shot turns; a RECURRING cadence (spacetraders' daily
# strategist tick) had no plugin-owned path — the operator wired a cron job manually, and
# nothing tied it to the plugin, so uninstall/disable left an orphan job firing prompts
# about a plugin that's gone. These helpers namespace the job id `plugin:<plugin_id>:<job_id>`
# so the lifecycle hooks (loader disable sweep + installer uninstall) can cancel exactly the
# plugin's jobs. The ADR 0004 `agent_name` scoping is untouched — the scheduler still
# namespaces per instance underneath; this adds a *plugin* ownership dimension on the id.

_PLUGIN_JOB_PREFIX = "plugin:"


def plugin_job_prefix(plugin_id: str) -> str:
    """The id prefix every scheduler job owned by ``plugin_id`` carries."""
    return f"{_PLUGIN_JOB_PREFIX}{plugin_id}:"


def schedule_recurring(
    prompt: str,
    cron: str,
    *,
    plugin_id: str,
    job_id: str,
    session: str = "",
    timezone: str | None = None,
) -> dict:
    """Schedule ``prompt`` as a RECURRING agent turn on a ``cron`` cadence, owned by
    ``plugin_id``.

    Thin over ``STATE.scheduler.add_job`` with the id namespaced
    ``plugin:<plugin_id>:<job_id>`` — that ownership tag is what lets the host cancel
    the plugin's jobs on disable/uninstall (and :func:`cancel_scheduled` /
    :func:`cancel_plugin_jobs` find them). Idempotent by id: re-calling with the same
    ``job_id`` REPLACES the pending job, so a plugin re-arms its cadence in
    ``register()`` (or when a cadence knob changes) without colliding.

    There is no ambient plugin identity in the SDK (functions are plain imports, not
    registry-bound), so ``plugin_id`` is an explicit required kwarg — pass
    ``registry.plugin_id``. Note: a *disable* cancels the plugin's jobs; re-enabling
    relies on the plugin re-arming in ``register()``, which runs after the scheduler
    is wired on both boot and hot-reload.

    Args:
        prompt: the message the agent processes each fire.
        cron: a 5-field cron expression (e.g. ``"0 9 * * *"``). One-shot turns belong
            to :func:`run_in_session`, so an ISO datetime is rejected here.
        plugin_id: the owning plugin's id (``registry.plugin_id``).
        job_id: a stable plugin-local id for this cadence (e.g. ``"strategist-tick"``).
        session: the A2A contextId to fire into; empty → an isolated background job
            session of its own (ADR 0129; the Activity feed carries each fire's
            result summary).
        timezone: IANA name the cron is evaluated in (None = UTC).

    Returns ``{"ok", "job_id", "next_fire", "message"}`` — ``job_id`` is the full
    namespaced id; ``ok=False`` with a readable message when the scheduler is
    unavailable or the inputs are bad.
    """
    from scheduler.interface import is_cron

    scheduler = STATE.scheduler
    if scheduler is None:
        return {"ok": False, "job_id": None, "message": "scheduler unavailable — cannot schedule a recurring job"}
    plugin_id = (plugin_id or "").strip()
    if not plugin_id or ":" in plugin_id:
        return {"ok": False, "job_id": None, "message": "plugin_id is required (and must not contain ':')"}
    if not (job_id or "").strip():
        return {"ok": False, "job_id": None, "message": "job_id is required"}
    if not (prompt or "").strip():
        return {"ok": False, "job_id": None, "message": "prompt is required"}
    cron = (cron or "").strip()
    if not is_cron(cron):
        return {
            "ok": False,
            "job_id": None,
            "message": f"schedule {cron!r} is not a 5-field cron expression — for a one-shot turn use run_in_session",
        }
    full_id = f"{plugin_job_prefix(plugin_id)}{job_id.strip()}"
    # Idempotent replace: add_job RAISES on a duplicate id, so drop any pending job
    # with this id first — a re-arm (register() re-run, cadence knob change) updates
    # rather than collides (mirrors run_in_session).
    scheduler.cancel_job(full_id)
    try:
        job = scheduler.add_job(
            prompt, cron, job_id=full_id, timezone=timezone, context_id=(session or "").strip() or None
        )
    except ValueError as e:
        return {"ok": False, "job_id": full_id, "message": f"could not schedule: {e}"}
    return {
        "ok": True,
        "job_id": job.id,
        "next_fire": getattr(job, "next_fire", None),
        "message": f"recurring job {job.id!r} scheduled ({cron!r})",
    }


def cancel_scheduled(job_id: str, *, plugin_id: str) -> bool:
    """Cancel the plugin-owned recurring job ``job_id`` (the same plugin-local id passed
    to :func:`schedule_recurring` — namespacing is applied here, never by the caller).
    Returns ``True`` if a job was removed; ``False`` when there was none — or when the
    scheduler is unavailable."""
    scheduler = STATE.scheduler
    if scheduler is None:
        return False
    plugin_id = (plugin_id or "").strip()
    # Same ':' guard as schedule_recurring — plugin "a:b" must not reach into "a"'s namespace.
    if not plugin_id or ":" in plugin_id or not (job_id or "").strip():
        return False
    return bool(scheduler.cancel_job(f"{plugin_job_prefix(plugin_id)}{job_id.strip()}"))


def cancel_plugin_jobs(plugin_id: str) -> int:
    """Cancel EVERY scheduler job owned by ``plugin_id`` (ids ``plugin:<plugin_id>:*``).
    Returns how many were cancelled (0 when the scheduler is unavailable).

    This is the lifecycle hygiene hook (#1642): the loader sweeps a disabled plugin's
    jobs on (re)load and the installer sweeps on uninstall, so an orphan cadence can't
    keep firing prompts about a plugin that's gone. Only jobs under this instance's
    ``agent_name`` are visible (``list_jobs`` filters), so the ADR 0004 scoping holds.
    Also useful to a plugin that wants to tear down its whole cadence at once."""
    scheduler = STATE.scheduler
    plugin_id = (plugin_id or "").strip()
    if scheduler is None or not plugin_id:
        return 0
    prefix = plugin_job_prefix(plugin_id)
    cancelled = 0
    for job in scheduler.list_jobs():
        jid = getattr(job, "id", "") or ""
        if jid.startswith(prefix) and scheduler.cancel_job(jid):
            cancelled += 1
    return cancelled


# ── plugin state (own the file, never core's) ───────────────────────────────────────────
# Plugins that need persistence were each hand-rolling path resolution, and they had
# diverged badly: one hardcodes an absolute sandbox path with a module-global sqlite
# connection, one still imports `infra.paths.scope_leaf` (removed in the ADR 0065 two-tier
# cutover — its feature has been silently dead ever since), one hardcodes `~/.protoagent`
# and re-implements instance scoping by hand, and one gets it right. Four attempts at four
# lines of code, with no seam to copy. This is the seam.


def deleted_chat_sessions(session_ids) -> set[str] | None:
    """Which of these console chat session ids the operator has DELETED.

    A deleted chat leaves a durable tombstone (ADR 0104; never count-evicted), so a session id
    in the returned set is gone for good: no transcript of it survives to point at anything a
    plugin keeps for it. Use it to retire per-session state only once its chat is gone — e.g.
    the artifact store keeps an inline answer while any chat that shows it still exists (#4138).

    Returns ``None`` when it can't tell (no task store at this instance, or it can't be read).
    Treat ``None`` as "every one may still exist" — never delete on a guess. Synchronous and
    cheap (one indexed read); safe from sync code in any runtime process."""
    try:
        from a2a_impl.stores import tombstoned_chat_sessions

        return tombstoned_chat_sessions(session_ids)
    except Exception as exc:  # noqa: BLE001 — unknown, never a guess
        log.warning("[sdk] deleted_chat_sessions unavailable: %s", exc)
        return None


def plugin_store(subdir: str = "", *, plugin_id: str) -> Path:
    """This plugin's own writable directory, scoped to the running instance.

    Use it for state the plugin owns — a SQLite file, a cache, exports, generated assets.
    The directory is created if absent, and it lives under the instance root (ADR 0004 /
    ADR 0065), so the dev sandbox and every fleet member get their own copy without the
    plugin doing anything: the isolation that used to be each plugin's job to remember.

    **Do not open core's databases** (``checkpoints.db``, ``knowledge.db``, the telemetry
    or tasks stores). They carry no compatibility promise for outside readers and core
    migrates them freely; reach core data through this SDK instead
    (:func:`knowledge_search`, :func:`metric_history`, …).

    Prefer an existing seam where one fits — small numeric series belong in
    :func:`record_metric`, retrievable facts in :func:`knowledge_add`, and an index you can
    rebuild at load belongs in memory. Reach for a file when you have durable, structured,
    plugin-shaped state.

    Args:
        subdir: optional path *under* the plugin's directory (``"exports"``,
            ``"cache/thumbs"``). Must be relative and must not escape upward; a
            traversing or absolute value is rejected.
        plugin_id: the owning plugin's id (``registry.plugin_id``) — explicit, like
            :func:`record_metric`, since the SDK has no ambient plugin identity.

    Returns the created directory as a :class:`~pathlib.Path`.

    Raises:
        ValueError: on an empty/unsafe ``plugin_id`` or an escaping ``subdir`` — a bad
            path is raised rather than silently redirected, because writing an operator's
            data somewhere unexpected is worse than failing loudly.

    ```python
    from graph import sdk

    db = sdk.plugin_store(plugin_id=registry.plugin_id) / "state.db"
    ```
    """
    from infra.paths import instance_paths

    pid = (plugin_id or "").strip()
    if not pid or ":" in pid or "/" in pid or "\\" in pid or pid in (".", ".."):
        raise ValueError(f"plugin_id must be a bare plugin id, got {plugin_id!r}")

    base = instance_paths().store(pid)
    target = base
    if subdir:
        candidate = Path(subdir)
        if candidate.is_absolute():
            raise ValueError(f"subdir must be relative, got {subdir!r}")
        target = (base / candidate).resolve()
        # `..` in a subdir would hand a plugin the whole instance root (or the disk).
        if not target.is_relative_to(base.resolve()):
            raise ValueError(f"subdir must stay inside the plugin's store, got {subdir!r}")

    target.mkdir(parents=True, exist_ok=True)
    return target


# ── plugin metric timeseries (#1632) ────────────────────────────────────────────────
# History-dependent watch verifiers (ADR 0067: drawdown-vs-high-water, flatline
# detection) and dashboard sparklines need PRIOR values — but a verifier only sees live
# state and sdk.telemetry() is a point-in-time envelope, so every plugin with a
# background engine hand-rolled its own persistence (a knobs JSON here, a private
# sqlite there). These three calls are that store, once: small named numeric series,
# namespaced `<plugin_id>:<name>`, SQLite-backed in the instance dir
# (observability/metrics_store.py), retention-capped per series (90d / 10k points).


def _metric_series(name: str, plugin_id: str) -> str | None:
    """The namespaced metric series key ``<plugin_id>:<name>``, or ``None`` on bad
    input. Same ``':'`` guard as :func:`schedule_recurring` — plugin ``a:b`` must not
    be able to reach into plugin ``a``'s namespace. (The SDK has no ambient plugin
    identity — functions are plain imports, not registry-bound — so ``plugin_id`` is an
    explicit required kwarg on every metric call; pass ``registry.plugin_id``.)"""
    plugin_id = (plugin_id or "").strip()
    name = (name or "").strip()
    if not plugin_id or ":" in plugin_id or not name:
        return None
    return f"{plugin_id}:{name}"


def record_metric(name: str, value: float, *, ts: float | None = None, plugin_id: str) -> dict:
    """Append one sample to the plugin metric timeseries ``name`` (#1632).

    Small named numeric series — treasury, net worth, fleet size — are what
    history-dependent watch verifiers (ADR 0067 drawdown-vs-high-water, flatline
    detection) and dashboard sparklines need, and a verifier can only see *live* state
    (``sdk.telemetry()`` is point-in-time). Series are namespaced
    ``<plugin_id>:<name>``, SQLite-backed in the instance dir
    (``observability/metrics_store.py``), and retention-capped per series (90 days /
    10k points, trimmed on write) — record freely from an engine tick.

    Args:
        name: the plugin-local series name (e.g. ``"credits"``). Namespacing is
            applied here, never by the caller.
        value: the sample — any real number (NaN/inf are rejected; they poison
            drawdown math downstream).
        ts: Unix epoch seconds for the sample; ``None`` → now. Useful for backfill
            and deterministic tests.
        plugin_id: the owning plugin's id (``registry.plugin_id``) — explicit, like
            :func:`schedule_recurring`; ``':'`` is rejected.

    Returns ``{"ok", "series", "message"}`` — ``ok=False`` with a readable message
    when the store is unavailable (non-server context) or the inputs are bad; a write
    failure never raises into an engine loop.
    """
    import math

    store = getattr(STATE, "metrics_store", None)
    if store is None:
        return {"ok": False, "series": None, "message": "metrics store unavailable (non-server context)"}
    series = _metric_series(name, plugin_id)
    if series is None:
        return {
            "ok": False,
            "series": None,
            "message": "name and plugin_id are required (and plugin_id must not contain ':')",
        }
    try:
        value = float(value)
    except (TypeError, ValueError):
        return {"ok": False, "series": series, "message": f"value must be numeric, got {value!r}"}
    if not math.isfinite(value):
        return {"ok": False, "series": series, "message": f"value must be finite, got {value!r}"}
    if ts is not None:
        try:
            ts = float(ts)
        except (TypeError, ValueError):
            return {"ok": False, "series": series, "message": f"ts must be Unix epoch seconds, got {ts!r}"}
        if not math.isfinite(ts):
            return {"ok": False, "series": series, "message": f"ts must be finite, got {ts!r}"}
    try:
        store.record(series, value, ts=ts)
    except Exception as e:  # noqa: BLE001 — best-effort: a disk hiccup must not kill an engine tick
        log.exception("[sdk] record_metric(%r) failed", series)
        return {"ok": False, "series": series, "message": f"could not record: {e}"}
    return {"ok": True, "series": series, "message": f"recorded {series}={value:g}"}


def metric_history(
    name: str, *, since: float | None = None, limit: int = 500, plugin_id: str
) -> list[tuple[float, float]]:
    """The newest ``limit`` samples of the plugin metric series ``name`` — at/after
    ``since`` (Unix epoch seconds) when given — returned **oldest→newest** as
    ``(ts, value)`` tuples: chronological order, ready for verifier math
    (``high_water = max(v for _, v in points)``) or a sparkline. Returns ``[]`` when
    the store is unavailable, ``name``/``plugin_id`` are invalid, or the series has no
    samples. Same namespacing + ``plugin_id`` contract as :func:`record_metric`."""
    store = getattr(STATE, "metrics_store", None)
    series = _metric_series(name, plugin_id)
    if store is None or series is None:
        return []
    return store.history(series, since=since, limit=limit)


def metric_last(name: str, *, plugin_id: str) -> tuple[float, float] | None:
    """The most recent ``(ts, value)`` of the plugin metric series ``name``, or
    ``None`` when there is no sample (never recorded / fully aged out / store
    unavailable). The cheap read for "what did I last see?" checks — e.g. a verifier
    comparing the live reading against the last recorded one. Same namespacing +
    ``plugin_id`` contract as :func:`record_metric`."""
    store = getattr(STATE, "metrics_store", None)
    series = _metric_series(name, plugin_id)
    if store is None or series is None:
        return None
    return store.last(series)


# ── run tracing (one Langfuse trace per multi-step plugin run) ─────────────────────────


class TracedRun:
    """Handle yielded by ``trace_run`` — records the run's outcome on its observation."""

    def __init__(self, span: Any) -> None:
        self._span = span

    def output(self, value: Any, *, failed: bool = False, metadata: dict | None = None) -> None:
        if self._span is None:  # tracing off (or setup failed): nothing to record, nothing to serialize
            return
        from observability import tracing

        fields: dict[str, Any] = {"level": "ERROR" if failed else "DEFAULT"}
        if tracing.io_allowed():  # incognito: the outcome's level and metadata, never its content
            fields["output"] = _trace_io(value)
        if metadata:
            fields["metadata"] = metadata
        tracing.update_span(self._span, **fields)


def _no_bytes(value: Any, _depth: int = 0) -> Any:
    """Bytes are recorded by SIZE, never content: ``redact`` only reads text, and
    ``json.dumps(default=str)`` would write their contents out verbatim."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(value)} bytes>"
    if _depth > 8:
        return value
    if isinstance(value, dict):
        return {k: _no_bytes(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_no_bytes(v, _depth + 1) for v in value]
    return value


def _trace_io(value: Any) -> Any:
    """Redacted, and capped like every other trace payload (``tracing.MAX_IO_CHARS``)."""
    from graph.middleware.redaction import redact
    from observability.tracing import MAX_IO_CHARS

    value = redact(_no_bytes(value))
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):  # e.g. a dict with tuple keys — trace the repr instead
            value = text = str(value)
    if len(text) <= MAX_IO_CHARS:
        return value
    return f"{text[:MAX_IO_CHARS]}… [{len(text) - MAX_IO_CHARS} more chars]"


# Per-value cap on a run input stamped into span metadata. Metadata is for joining and
# filtering (repo, pr, head_sha, review_round) — the whole redacted input already rides
# the run's own observation, capped at ``MAX_IO_CHARS``.
_INPUT_META_CHARS = 200


def _input_metadata(inputs: Any) -> dict[str, Any]:
    """The run's SCALAR inputs as ``input_<name>`` metadata — redacted, each capped.

    Structured values (lists, dicts, bytes) are skipped: they are content, not join
    keys, and would not survive Langfuse's trace-level metadata limits anyway."""
    if not isinstance(inputs, dict):
        return {}
    from graph.middleware.redaction import redact

    out: dict[str, Any] = {}
    # The whole dict, not value by value: redaction also blanks sensitive KEYS (api_key).
    for key, value in redact(inputs).items():
        if isinstance(value, (bool, int, float)):
            out[f"input_{key}"] = value
        elif isinstance(value, str):
            text = value
            if len(text) > _INPUT_META_CHARS:
                text = f"{text[:_INPUT_META_CHARS]}…"
            out[f"input_{key}"] = text
    return out


@contextlib.contextmanager
def trace_attributes(metadata: dict | None = None, *, tags: list[str] | None = None):
    """Stamp ``metadata`` on every observation traced inside the block, ``tags`` on its trace.

    Every ``subagent:<type>`` span a ``run_subagent`` call opens in the block — however
    deep — and every tool call and generation under it carries ``metadata`` in its own
    metadata. The keys stay on the OBSERVATIONS, not the trace: a trace holds a whole
    run, and trace metadata has one value per key, so a per-step key there would read
    as whichever step started last. ``tags`` are a set and do go on the trace. Scopes
    nest and merge; the innermost key wins. Use it around one step of a multi-step run,
    inside :func:`trace_run`::

        with sdk.trace_attributes({"step_id": sid}, tags=[f"step:{sid}"]):
            out = await sdk.run_subagent(subagent, prompt, description=...)

    Pass ids and labels — never raw content: nothing here is redacted for you. A no-op
    (beyond the contextvar) when tracing is disabled; the block always runs.
    """
    from observability import tracing

    with tracing.trace_attributes(metadata, tags=tags, trace_level=False):
        yield


@contextlib.asynccontextmanager
async def trace_run(
    name: str,
    *,
    run_id: str = "",
    input: Any = None,
    metadata: dict | None = None,
    inputs: dict | None = None,
    tags: list[str] | None = None,
):
    """Group a plugin's multi-step run into ONE Langfuse observation.

    Every ``run_subagent`` call opens a ``subagent:<type>`` span in the CURRENT trace.
    One trace per execution SEGMENT: a run that parks (a human gate) and later
    resumes is two traces, grouped in Langfuse's Sessions view by the shared
    ``run_id``. The OTel context isn't persisted across a pause of unbounded length.

    Called from a turn (the ``run_workflow`` tool), that nests; called with no turn
    around it (a REST route, a detached Studio run, a scheduled fire), each step became
    its own sessionless ROOT trace — a 9-step review panel was 9 unrelated traces, and
    a busy reviewer buried every agent's turns under them.

    Inside a traced turn this opens a nested span, in the turn's trace and session;
    otherwise it opens the run's own root trace, whose session is the caller's session
    when there is one and ``run_id`` when there isn't. Input/output are redacted and
    capped, and dropped entirely in an incognito turn. A block that raises marks the
    observation ``ERROR`` and re-raises unchanged. A no-op when tracing is disabled —
    the block always runs::

        async with sdk.trace_run(f"workflow:{name}", run_id=run_id, input=inputs) as run:
            result = await execute(...)
            run.output(result["output"], failed=bool(result["failed"]))

    **Join keys (#3565).** Every observation in the run — each step's ``subagent:``
    span included — carries ``run_id``, ``metadata``, the caller's session as
    ``parent_session_id``, and the run's scalar ``inputs`` (default: ``input`` when it
    is a dict) as redacted, capped ``input_<name>`` keys; the trace is tagged with
    ``name``, ``run:<run_id>`` and ``tags``. Incognito keeps the ids and drops the
    inputs. Add per-step keys with :func:`trace_attributes`.
    """
    from observability import tracing

    if not tracing.is_enabled():
        # Nothing to trace, and a disabled ``trace_session`` still sets the session
        # contextvar — which would re-attribute a run inside a chat turn to its run_id.
        yield TracedRun(None)
        return
    io_ok = tracing.io_allowed()
    parent_session = tracing.current_session_id()
    meta = dict(metadata or {})
    if run_id:
        meta.setdefault("run_id", run_id)
    if parent_session:
        meta.setdefault("parent_session_id", parent_session)
    if io_ok:
        meta.update(_input_metadata(inputs if inputs is not None else input))
    run_tags = [name, *([f"run:{run_id}"] if run_id else []), *(tags or [])]
    safe_input = _trace_io(input) if input is not None and io_ok else None
    # Our own session contextvar, NOT ``current_trace_context()``: that also reports a
    # foreign OTel span (the a2a-sdk's), and nesting under one orphans the run.
    if tracing.current_trace_id():
        with tracing.trace_span(name, metadata=meta, as_type="chain") as span:
            if safe_input is not None:
                tracing.update_span(span, input=safe_input)
            with tracing.trace_attributes(meta, tags=run_tags), _failed_on_raise(span):
                yield TracedRun(span)
    else:
        session = parent_session or run_id or name
        async with tracing.trace_session(session, name=name, metadata=meta, input=safe_input) as span:
            with tracing.trace_attributes(meta, tags=run_tags), _failed_on_raise(span):
                yield TracedRun(span)


@contextlib.contextmanager
def _failed_on_raise(span: Any):
    """Mark the run's observation ERROR when its block raises or is cancelled — otherwise
    the run store says ``failed`` while the trace closes looking fine — then re-raise."""
    try:
        yield
    except asyncio.CancelledError:
        # A BaseException, so the branch below never saw it: a run cancelled by its caller
        # (a reviewer's attempt timeout, a stop) closed looking healthy, with no level, no
        # status and no output, and read as a silent success.
        from observability import tracing

        tracing.update_span(
            span,
            level="ERROR",
            status_message="cancelled before it finished (caller timeout or stop)",
            output="[cancelled] the run was cancelled before it finished",
        )
        raise
    except Exception as exc:
        from observability import tracing

        # Record the ERROR LEVEL (content-free structure) always, but the exception TEXT
        # only when io_allowed() — a failing run on a conversation's private partition, or
        # an incognito turn, records no error content (ADR 0131 §5, amended by bd-jo3v6 —
        # P1g.1), exactly as TracedRun.output and trace_tool_call gate their content.
        fields: dict[str, Any] = {"level": "ERROR"}
        if tracing.io_allowed():
            from graph.middleware.redaction import redact

            fields["status_message"] = redact(f"{type(exc).__name__}: {exc}")[:500]
        tracing.update_span(span, **fields)
        raise


# ── delegation ledger (who handed what work to whom) ────────────────────────────


def record_delegation(
    *,
    to_kind: str,
    to_name: str,
    to_instance: str = "",
    what: str = "",
    session_id: str = "",
    parent_task_id: str = "",
    task_id: str = "",
    outcome: str = "ok",
    error: str = "",
    duration_ms: int = 0,
    cost_usd: float | None = None,
    origin: str = "",
) -> int | None:
    """Record one delegation edge in the instance ledger — who handed what work to whom.

    The seam a plugin uses to put its own dispatches on the org's record. A plugin that
    hands work to an agent or a coder outside the built-in funnels (a bespoke scheduler,
    a board loop of its own) is otherwise invisible: turn telemetry has no actor column
    and no edge, so its work would show up as spend with no explanation of who asked for
    it.

    ``cost_usd=None`` means UNKNOWN, not free — pass a number only where one is actually
    measured. A confident zero makes an unmeasured delegate look free and silently
    understates every rollup built on the column.

    Best-effort and never raises: a ledger failure must not break a dispatch.

    Returns the new ``edge_id``, or None when no store is wired or the write failed.
    """
    from graph import ledger

    return ledger.record_delegation(
        to_kind=to_kind,
        to_name=to_name,
        to_instance=to_instance,
        what=what,
        session_id=session_id,
        parent_task_id=parent_task_id,
        task_id=task_id,
        outcome=outcome,
        error=error,
        duration_ms=duration_ms,
        cost_usd=cost_usd,
        origin=origin,
    )


@contextlib.contextmanager
def delegation(
    *,
    to_kind: str,
    to_name: str,
    to_instance: str = "",
    what: str = "",
    session_id: str = "",
    origin: str = "",
    task_id: str = "",
):
    """Wrap a plugin's own dispatch so it is on the record WHILE it runs, not just after.

    :func:`record_delegation` writes a finished edge; this is the funnel ``delegate_to``
    itself uses. The edge is live for the whole block — ``GET /api/ledger/live`` and the
    ``delegation.*`` bus frames carry it, so the org chart lights the delegate up as it
    works — and one row is written on every exit: ``ok``, ``failed`` (the block raised,
    re-raised unchanged) or ``cancelled``. Use it around any dispatch outside the built-in
    funnels, such as a board loop's coder run::

        with sdk.delegation(to_kind="acp", to_name=coder.name, what=card_title, origin="project_board") as edge:
            reply = await adapter.dispatch(coder, prompt)
            edge.cost_usd = measured_cost  # optional; leave None when unmeasured

    The yielded handle takes ``cost_usd``, ``task_id`` and ``to_instance`` for what the
    caller only learns during the dispatch. A ledger failure never breaks the block.
    """
    from graph import ledger

    with ledger.dispatch(
        to_kind=to_kind,
        to_name=to_name,
        to_instance=to_instance,
        what=what,
        session_id=session_id,
        origin=origin,
        task_id=task_id,
    ) as edge:
        yield edge


@contextlib.contextmanager
def run_scope(*, run_id: str = "", session_id: str = ""):
    """Group a plugin's work outside any turn into one run in the delegation ledger (#4726).

    Every edge opened inside the block records ``run_id`` as its run (and ``session_id``
    when given), so separate dispatches that belong together (a board card's coder run and
    its review) read back as one tree instead of unrelated roots. Inside a turn, prefer
    nothing: the turn already scopes its work. Empty arguments inherit the enclosing scope.
    """
    from graph import ledger

    with ledger.run_scope(run_id=run_id, session_id=session_id):
        yield


def current_run_id() -> str:
    """The delegation-ledger run the calling code belongs to, or "" outside any (#4726)."""
    from graph import ledger

    return ledger.current_run_id()


# ── subscription usage (the plugin↔quota channel, ADR 0122 D6/D7/D8) ────────────────────
# The board (and any plugin router) reads subscription headroom ONLY through here — never by
# importing the fetchers or the store, which would cross the layering line. The read is
# on-demand and tolerant: it polls the store no harder than the ≤1/60 s rule already allows,
# and an account that can't be resolved, is stale, or is unknown reads as None — an unknown
# route behaves exactly as today (D4).


def provider_usage(account: str | None = None, *, delegate: Any = None, model: str | None = None) -> dict | None:
    """This OAuth-subscription account's remaining headroom, or ``None`` when it can't be read.

    The plugin read path for subscription usage (ADR 0122 D6/D8): a router that wants to avoid
    an account near its limit asks here, rather than reaching into core's usage store or
    fetchers. The account is resolved from ``account`` (a provider id, e.g.
    ``"anthropic-oauth"``) or, failing that, from ``delegate`` via
    :func:`~graph.providers.usage.accounts.account_for_delegate` (the ACP coder → login
    mapping, D7) — ``delegate`` is a delegate name or its config entry.

    The store is read **without forcing a poll**, so the on-demand ≤1/60 s contract holds: two
    calls inside a minute cause at most one network fetch. Returns ``None`` — never raises —
    when the account can't be resolved, the store holds no (or a stale/unknown) snapshot for
    it, any window has a missing or invalid usage percentage, or anything throws; the caller
    then behaves exactly as it does today (D4).

    With a fresh snapshot, returns:

    - ``usable``: :func:`~graph.providers.usage.usable_for` for ``model`` — ``False`` only when
      a window that applies to ``model`` is ``blocked``. A window scoped to another model is
      ignored, so a Fable-scoped block never makes Opus unusable (and ``model=None`` counts
      only unscoped windows).
    - ``headroom_pct``: ``0`` when the binding window is blocked; otherwise ``100`` minus its
      ``used_pct`` (``100`` when none apply).
    - ``binding_window``: the id of the applicable blocked window with the latest reset,
      since every blocking window must reset before the account becomes usable. If none
      are blocked, the applicable window with the highest ``used_pct`` (``None`` when none
      apply).
    - ``resets_at``: that window's reset time as an ISO-8601 UTC string (``None`` when none
      apply).

    Guard the lookup with ``getattr(sdk, "provider_usage", None)`` on cores older than this
    seam.
    """
    try:
        provider_id = _resolve_usage_account(account, delegate)
        if not provider_id:
            return None
        from observability.usage_store import default_store

        # get() (not force) → the store's own ≤1/60 s poll gate decides whether to fetch.
        data = default_store().get(provider_id)
        if not isinstance(data, dict) or data.get("stale") or data.get("status") != "ok":
            return None
        acct = _usage_account_from_dict(data)
        if acct is None or acct.status != "ok":
            return None
        from datetime import UTC

        from graph.providers.usage import usable_for

        # Share usable_for's scope predicate so usability and headroom count the same windows.
        applicable = [w for w in acct.windows if w.applies_to(model)]
        blocking = [w for w in applicable if w.status == "blocked"]
        binding = (
            max(blocking, key=lambda w: w.resets_at)
            if blocking
            else max(applicable, key=lambda w: w.used_pct)
            if applicable
            else None
        )
        return {
            "usable": usable_for(acct, model),
            "headroom_pct": 0.0 if blocking else 100.0 - binding.used_pct if binding is not None else 100.0,
            "binding_window": binding.id if binding is not None else None,
            "resets_at": binding.resets_at.astimezone(UTC).isoformat() if binding is not None else None,
        }
    except Exception:  # noqa: BLE001 — an unresolved/odd read is None, never a raise (D4)
        log.debug("[sdk] provider_usage failed", exc_info=True)
        return None


def _resolve_usage_account(account: str | None, delegate: Any) -> str | None:
    """A provider id from an explicit ``account`` or, failing that, a ``delegate`` mapping."""
    if isinstance(account, str) and account.strip():
        return account.strip()
    if delegate is not None:
        from graph.providers.usage.accounts import account_for_delegate

        return account_for_delegate(delegate)
    return None


def _usage_account_from_dict(data: dict) -> Any:
    """Rebuild the ``Account``/``Window`` objects ``usable_for`` needs from the store's dict
    (``Account.to_dict()`` + a ``stale`` flag). Tolerant — a malformed row raises and the
    caller degrades to None."""
    from datetime import datetime

    from graph.providers.usage import Account, Window, _number

    windows = []
    for w in data.get("windows") or []:
        if not isinstance(w, dict):
            continue
        windows.append(
            Window(
                id=w["id"],
                kind=w.get("kind", "other"),
                window_seconds=w.get("window_seconds"),
                used_pct=_number(w["used_pct"]),
                resets_at=datetime.fromisoformat(str(w["resets_at"])),
                status=w.get("status", "ok"),
                scope=w.get("scope"),
                binding=bool(w.get("binding", False)),
            )
        )
    return Account(
        provider_id=data.get("provider_id", ""),
        provider_type=data.get("provider_type", data.get("provider_id", "")),
        account_key=data.get("account_key"),
        plan=data.get("plan"),
        status=data.get("status", "unknown"),
        windows=windows,
    )


# ── managed Python runtime (ADR 0094 — the provisioned child interpreter) ─────────────
# A plugin that spawns Python of its own (a helper script, a Playwright install) needs the
# SAME interpreter `execute_code` spawns: on the packaged desktop app `sys.executable` is
# the frozen server binary, not a Python. Plugins were importing `infra.python_runtime`
# for it — an internal with no compatibility promise. This is the seam.


def managed_python_exe() -> Path | None:
    """The managed Python runtime's interpreter, or None when it isn't provisioned.

    This is the interpreter ``execute_code`` spawns on the packaged desktop app, where
    ``sys.executable`` is the frozen server binary and cannot run a script. It is a
    pinned CPython the host downloads on demand into the box-shared data dir
    (``runtime.python_install``), shared by every instance on the machine.

    Returns the interpreter's :class:`~pathlib.Path` only when a *working* install is
    present — the executable actually exists — so a half-extracted, wiped or
    never-provisioned runtime reads as None rather than as a path that fails to spawn.
    On None, a source run can fall back to ``sys.executable`` (what ``execute_code``
    itself does); a frozen one should tell the operator to provision the managed Python
    runtime rather than guess at a system Python of arbitrary version.

    Cheap (one ``stat``), never spawns, never raises.

    ```python
    import sys
    from graph import sdk

    exe = sdk.managed_python_exe()
    if exe is None and not getattr(sys, "frozen", False):
        exe = Path(sys.executable)  # source run: this process's own interpreter
    ```
    """
    try:
        from infra.python_runtime import managed_python_exe as _exe

        return _exe()
    except Exception:  # noqa: BLE001 — a lookup failure reads as "not provisioned"
        log.debug("[sdk] managed_python_exe lookup failed", exc_info=True)
        return None


# ── Node.js runtime (ADR 0085, amended 2026-10-15 — one resolver for every Node consumer) ──
# A plugin that ships a vendored JS bundle runs it as `<absolute node> bundle.mjs`. Which
# `node` that is — the user's own, a version-manager install a service PATH can't see, or
# the managed runtime — is the host's question to answer, not each plugin's private shim.


def node_executable(min_version: str | None = None) -> Path | None:
    """An ABSOLUTE path to a ``node`` executable at least ``min_version``, or None.

    ``min_version`` is a version floor — ``"20"``, ``"20.6"``, ``"22.11.0"`` (a leading
    ``>=`` is tolerated, so a manifest's ``requires_runtimes`` value can be passed straight
    through); None accepts any version. The host checks, in order: the ``node`` on the
    process PATH, the nvm / fnm / Volta / asdf / nodenv / Homebrew installs it can discover
    off PATH (newest first), then the managed runtime (``protoagent runtime install-node``,
    or the console's Install Node runtime button). Each candidate is version-checked by
    running it (cached per binary), and the first that satisfies the floor wins.

    Spawn the returned path directly — ``[str(node), str(bundle), …]`` — rather than a
    bare ``"node"``: it is exactly the binary that was checked, so a stale Node earlier on
    PATH can't sneak in at spawn time. Ship a vendored single-file bundle and run it this
    way; never ``npx`` a package at runtime or run ``npm install`` from plugin code.

    None means nothing satisfies the floor: degrade with an actionable message. Declaring
    ``requires_runtimes: {node: ">=20"}`` in the manifest makes the host raise the setup
    banner (with a one-click managed install) for you. Never raises — a malformed
    ``min_version`` is logged and reads as None.

    ```python
    from graph import sdk

    node = sdk.node_executable("20")
    if node is None:
        return "Needs Node.js 20+: install it from the setup banner, or run `protoagent runtime install-node`."
    subprocess.run([str(node), str(BUNDLE), "--json"], check=True)
    ```
    """
    try:
        from infra.node_runtime import resolve_node

        hit = resolve_node(min_version)
    except ValueError:
        log.warning("[sdk] node_executable: invalid min_version %r", min_version)
        return None
    except Exception:  # noqa: BLE001 — a lookup failure reads as "no usable node"
        log.debug("[sdk] node_executable lookup failed", exc_info=True)
        return None
    return hit.path if hit else None


# ── per-plugin Python venv + worker (ADR 0085 amendment 2026-11-08, #4807 part 2) ─────────
# A plugin with heavy, host-incompatible Python deps (build123d, torch, …) can't load them
# into the frozen host process. Part 1 (#4954) added `requires_runtimes: {python: {version,
# requirements}}`, provisioned `<plugin_store>/.venv` with uv on the operator's Install, and
# the runtime-missing setup banner. This is the call seam: resolve that venv's interpreter and
# run a short JSON-line worker in it — so a plugin stops hand-rolling its own venv + gap + a
# JSON-over-stdout subprocess (cadview's `CadView.worker`/`problem()` are the template #4807
# retires). Blocking by nature, so `aworker` offers the off-the-event-loop form, matching how
# `knowledge_search`/`knowledge_add` thread their blocking work.

#: How much of a failed worker's stderr the error dict carries — enough for a traceback's tail,
#: bounded so a chatty child can't balloon the message.
_WORKER_STDERR_TAIL = 2000


def plugin_python(plugin_id: str) -> Path | None:
    """The interpreter of this plugin's provisioned Python venv, or None.

    A plugin that declares ``requires_runtimes: {python: {version, requirements}}`` gets its
    OWN ``<plugin_store>/.venv`` (provisioned with ``uv`` on the operator's Install click,
    ADR 0085 amendment) — separate from the box-shared managed runtime
    (:func:`managed_python_exe`), so its heavy deps never load into the host process. This
    returns that venv's ``python`` only when it is actually on disk; None means it is not
    provisioned (never installed, half-built, or wiped), so the caller degrades with an
    actionable message rather than spawning a path that fails. Honours the
    ``PROTOAGENT_PLUGIN_PYTHON_<ID>`` override (tests / CI point it at a fixture venv via
    ``graph.plugins.testkit.use_fixture_python`` so contract tests run without uv).

    Cheap (one ``stat``), never spawns, never raises — a bad id or a lookup failure reads as
    None. Most callers want :func:`worker` / :func:`aworker` instead of spawning by hand.

    ```python
    from graph import sdk

    exe = sdk.plugin_python(registry.plugin_id)
    if exe is None:
        return "This plugin's Python runtime isn't provisioned — hit Provision Python runtime in Settings."
    ```
    """
    try:
        from infra.python_runtime import plugin_venv_python

        return plugin_venv_python(plugin_id)
    except Exception:  # noqa: BLE001 — a bad id / lookup failure reads as "not provisioned"
        log.debug("[sdk] plugin_python lookup failed for %r", plugin_id, exc_info=True)
        return None


def _worker_argv(argv_or_script) -> list[str]:
    """Normalize the second ``worker`` argument into the argv to append after the interpreter.

    A single ``str``/``Path`` is one script path (``["cad_worker.py"]``); a list/tuple is a
    full argv (``["-m", "cad.worker", "--fast"]``), so a plugin can run a module or pass
    flags. Raises ``ValueError`` on an empty spec (``worker`` turns that into an error dict)."""
    if isinstance(argv_or_script, (str, Path)):
        argv = [str(argv_or_script)]
    elif isinstance(argv_or_script, (list, tuple)):
        argv = [str(a) for a in argv_or_script]
    else:
        raise ValueError(f"argv_or_script must be a path or an argv list, got {type(argv_or_script).__name__}")
    if not argv or not argv[0]:
        raise ValueError("argv_or_script must name a script or module to run")
    return argv


def _worker_no_runtime_error(plugin_id: str) -> dict:
    """The structured error a worker returns when the plugin's venv isn't provisioned — the
    same remedy the runtime-missing setup banner offers, so an agent reading it knows what to
    do next instead of seeing a bare spawn failure."""
    return {
        "ok": False,
        "error": (
            f"no provisioned Python runtime for plugin {plugin_id!r} — declare "
            "requires_runtimes.python in the plugin manifest and provision its venv from the "
            'setup banner ("Provision Python runtime"), or run uv yourself and reload the plugin.'
        ),
    }


def worker(plugin_id: str, argv_or_script, payload, *, timeout: float = 60) -> dict:
    """Run a short JSON-line worker in this plugin's venv and return its one-line result.

    The protocol is deliberately tiny: the child is spawned under :func:`plugin_python`,
    ``payload`` is written to its stdin as ONE ``json`` line, and its result is read as the
    LAST non-empty line of stdout (so the child may log to stderr freely, and its result is
    simply the final line it prints). The child must emit a JSON **object**; that parsed dict
    is returned verbatim on success. This is the seam a heavy-dependency plugin uses instead
    of loading its deps into the host — the compute lives in the venv, the host just hands it
    a payload and takes back a dict.

    Structured, never-raising errors (``{"ok": False, "error": …}``) on:
      * no runtime — the venv isn't provisioned (carries the setup-banner remedy);
      * timeout — the child is killed and reaped, then an error is returned (``returncode``
        omitted);
      * non-zero exit — ``error`` carries the stderr tail, with ``returncode`` and ``stderr``;
      * non-JSON output — the child printed nothing parseable as a final JSON object.
    A success dict carrying the child's own ``ok`` field is passed through untouched, so a
    worker that reports its own failure is distinguishable from these host-level ones.

    Args:
        plugin_id: the owning plugin's id (``registry.plugin_id``).
        argv_or_script: a single script path, or a full argv (``["-m", "pkg.worker"]``),
            appended after the interpreter.
        payload: a JSON-serializable value, written to the child's stdin as one line.
        timeout: seconds before the child is killed (default 60).

    Blocking — call it from a thread / background surface, or use :func:`aworker` on the event
    loop.

    ```python
    from graph import sdk

    out = sdk.worker(registry.plugin_id, "cad_worker.py", {"op": "mesh", "stl": path}, timeout=120)
    if not out.get("ok", True):
        return f"CAD worker failed: {out['error']}"
    return out["summary"]
    ```
    """
    import subprocess

    exe = plugin_python(plugin_id)
    if exe is None:
        return _worker_no_runtime_error(plugin_id)
    try:
        argv = _worker_argv(argv_or_script)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    try:
        stdin_line = json.dumps(payload) + "\n"
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": f"payload is not JSON-serializable: {exc}"}

    cmd = [str(exe), *argv]
    # Popen (not subprocess.run) so a timeout reliably kills AND reaps the child and we still
    # recover its partial stderr — run()'s TimeoutExpired carries no stderr on POSIX.
    try:
        proc = subprocess.Popen(  # noqa: S603 — fixed argv, no shell, interpreter is ours
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
    except OSError as exc:
        return {"ok": False, "error": f"could not start worker for plugin {plugin_id!r}: {exc}"}
    try:
        out, err = proc.communicate(input=stdin_line, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        _, err = proc.communicate()  # drain + reap the killed child (no second timeout needed)
        return {
            "ok": False,
            "error": _worker_detail(f"worker for plugin {plugin_id!r} timed out after {timeout}s", err),
            "stderr": _tail(err),
        }
    except Exception as exc:  # noqa: BLE001 — never raise into a plugin engine
        with contextlib.suppress(Exception):
            proc.kill()
        return {"ok": False, "error": f"worker for plugin {plugin_id!r} failed to run: {exc}"}

    if proc.returncode != 0:
        return {
            "ok": False,
            "error": _worker_detail(f"worker for plugin {plugin_id!r} exited {proc.returncode}", err),
            "returncode": proc.returncode,
            "stderr": _tail(err),
        }
    result = _parse_worker_result(out)
    if result is None:
        return {
            "ok": False,
            "error": _worker_detail(
                f"worker for plugin {plugin_id!r} produced no JSON object on stdout (got {_tail(out, 300)!r})", err
            ),
            "stderr": _tail(err),
        }
    return result


async def aworker(plugin_id: str, argv_or_script, payload, *, timeout: float = 60) -> dict:
    """Awaitable :func:`worker` — runs the blocking spawn in a thread so it never blocks the
    event loop (same shape as :func:`knowledge_search`'s ``asyncio.to_thread``). Use this from
    async plugin code (a tool coroutine, a surface tick); the return value and error contract
    are identical to :func:`worker`."""
    return await asyncio.to_thread(worker, plugin_id, argv_or_script, payload, timeout=timeout)


def _tail(text: str | None, limit: int = _WORKER_STDERR_TAIL) -> str:
    """The last ``limit`` chars of ``text``, stripped — the bounded diagnostic tail an error
    dict carries (mirrors ``infra.python_runtime._uv_tail``)."""
    return (text or "").strip()[-limit:]


def _worker_detail(message: str, stderr: str | None) -> str:
    """``message``, plus the stderr tail when the child wrote any — so a single ``error`` field
    carries the traceback a failed worker printed."""
    tail = _tail(stderr)
    return f"{message}: {tail}" if tail else message


def _parse_worker_result(stdout: str | None) -> dict | None:
    """The worker's result: the LAST non-empty line of stdout parsed as a JSON object, or None
    when there is no such line or it isn't a JSON object. Taking the last line lets the child
    print progress lines before its result without breaking the round trip."""
    for line in reversed((stdout or "").splitlines()):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except (ValueError, TypeError):
            return None
        return value if isinstance(value, dict) else None
    return None
