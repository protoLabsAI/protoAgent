"""Chat backend — the LangGraph turn loop behind every entry point.

Extracted from ``server/__init__.py`` (ADR 0023, phase 2). This module owns the
non-streaming ``chat`` (the console + OpenAI-compat) and streaming
``_chat_langgraph_stream`` (the A2A handler) turn drivers, tool-preview/interrupt
shaping, and slash-command parsing + execution for workflows and subagents.

The out-of-turn session gestures (``/compact``, export, publish, ``/btw``, rewind,
fork) live in ``server/chat_session_ops.py`` and the non-streaming usage/telemetry
helpers in ``server/turn_telemetry.py`` (#3810); the ACP runtime registry + turn
driving live in ``server/chat_acp.py`` (#3828) — the ``pre.acp`` switch is set by
``_pre_turn_dispatch``; the @-delegate room exchange lives in ``server/chat_rooms.py``
(#3838) — its call site (under the per-thread lock) is in ``_pre_turn_dispatch``;
turn control (thread locks + the thread-id resolver, origin classification, session
attendance, the server-turn control plane, the HITL hold and the idle beacon) lives in
``server/turn_control.py`` (#3847); the shared pre-turn dispatch chain
(``_PreTurn`` / ``_pre_turn_dispatch`` / ``_short_circuit_reply``) lives in
``server/chat_dispatch.py`` (#3861); the shared ``_run_turn_stream`` event loop lives in
``server/turn_stream.py`` (#3874); the non-streaming driver (``_chat_langgraph_impl``)
lives in ``server/turn_sync.py`` (#3917) — ``_chat_langgraph`` (its telemetry +
idle-beacon wrapper) stays here. All eight are re-exported below.

It depends only on neutral modules (``runtime.state``, ``graph.output_format``)
plus function-local imports — nothing from ``server/__init__``, so there is no
import cycle. ``server/__init__.py`` re-exports every public name so
``server.<symbol>`` keeps resolving for the OpenAI-compat / A2A wiring in
``_main`` and for the test suite.
"""

import asyncio
import contextlib
import json
import logging
import re
import time
from typing import Any

from graph import upstream_errors as _upstream_errors
from graph.fence_scope import fence_scope, private_segment_scope
from graph.image_limits import fit_data_uri
from graph.middleware.redaction import redact as _redact
from graph.middleware.wait_yield import schedule_turn_reply, wait_turn_reply
from graph.output_format import extract_output
from observability.error_text import safe_error_text
from runtime import turn_activity as _turn_activity
from runtime.state import STATE
from runtime import local_turns
from server import hitl_display as _hitl_display
from server import turn_telemetry as _turn_telemetry

# The ACP runtime registry + turn driving moved to server/chat_acp.py (#3828). The
# drivers below call it through the module (``_chat_acp.<name>``) so a patch there
# intercepts; these re-exports are COPIES of the bindings — patch/mutate
# server.chat_acp, never these names (tests/test_chat_acp_seam.py guards it).
from server import chat_acp as _chat_acp
from server.chat_acp import (  # noqa: F401 — re-export
    _ACP_BUSY,
    _ACP_IDLE_TTL_S,
    _ACP_LOCK,
    _ACP_MAX_RUNTIMES,
    _ACP_RUNTIME_ACCESS,
    _ACP_RUNTIMES,
    _acp_acquire,
    _acp_drive_turn,
    _acp_release,
    _acp_turn_collected,
    _evict_acp_runtimes,
    _get_acp_runtime,
    _get_acp_runtime_locked,
    acp_sessions_snapshot,
)

# The @-delegate room exchange moved to server/chat_rooms.py (#3838).
# ``_pre_turn_dispatch`` (server/chat_dispatch.py, #3861) calls it through the module
# (``_chat_rooms.<name>``) so a patch there intercepts; these re-exports are COPIES of the
# bindings — patch server.chat_rooms, never these names (tests/test_chat_rooms_seam.py
# guards it).
from server.chat_rooms import (  # noqa: F401 — re-export
    _all_mentions_are_startable_unreachable,
    _at_delegate_exchange,
    _at_delegate_reply,
    _covered_by_a_bubble,
    _delegate_unavailable_msg,
    _parse_at_delegate,
    _parse_at_delegates,
    _room_note,
    _with_room_notes,
)

# The shared pre-turn dispatch chain (``_PreTurn`` / ``_pre_turn_dispatch`` /
# ``_short_circuit_reply`` + the dispatch-only helpers) moved to server/chat_dispatch.py
# (#3861). Both drivers below call it through the module (``_chat_dispatch.<name>``) so a
# patch there intercepts; these re-exports are COPIES of the bindings — patch
# server.chat_dispatch, never these names (tests/test_chat_dispatch_seam.py guards it).
from server import chat_dispatch as _chat_dispatch
from server.chat_dispatch import (  # noqa: F401 — re-export
    _FENCED_ACP_REFUSAL,
    _SLASH_TOKEN_RE,
    _lifecycle_command_reply,
    _pre_turn_dispatch,
    _PreTurn,
    _short_circuit_reply,
    _unknown_slash_command_reply,
)

# Turn control (thread locks, the thread-id resolver, origin classification, attendance,
# the server-turn control plane, the HITL hold and the idle beacon) moved to
# server/turn_control.py (#3847). The drivers below reach every turn-control name they
# use (the locks / resolver / HITL hold, the autonomy classifier + auto-answer cap and
# sentinel, the idle beacon, the priority scope, the HITL-resume marker) through the
# module (``_turn_control.<name>``, #3856) so a patch there intercepts; these re-exports
# are kept for external importers but are COPIES of the bindings — patch/mutate
# server.turn_control, never these names. The rebound idle-beacon ints (``_ACTIVE_TURNS`` /
# ``_LAST_TURN_MONOTONIC``) are deliberately NOT re-exported: a copy of a rebound int is
# stale (tests/test_turn_control_seam.py guards all of it).
from server import turn_control as _turn_control
from server.turn_control import (  # noqa: F401 — re-export
    _ATTENDANCE_CONDITIONAL_ORIGINS,
    _ATTENDED_SESSIONS,
    _ATTENDED_SESSIONS_MAX,
    _AUTONOMOUS_HITL_SENTINEL,
    _AUTONOMOUS_ORIGINS,
    _CONTROL_ORIGINS,
    _HITL_RESUME,
    _INTERACTIVE_ORIGINS,
    _LIVE_SERVER_TURNS,
    _MAX_UNATTENDED_REFUSALS,
    _THREAD_LOCKS,
    _background_resume_attended,
    _control_origin,
    _hold_if_hitl_pending,
    _interactive_turn_priority,
    _is_autonomous,
    _is_hitl_resume,
    _LiveServerTurn,
    _resolve_thread_id,
    _server_turn_key,
    _thread_lock,
    _truthy,
    _turn_ended,
    _turn_started,
    active_turns,
    attendance_stream,
    finish_live_server_turn,
    is_autonomous_origin,
    is_interactive_origin,
    is_session_attended,
    live_server_turn_control,
    mark_session_attended,
    register_live_server_turn,
    release_session_attended,
    seconds_since_last_turn,
    server_turn_control_payload,
    submit_server_turn_interjection,
)

# Server-held session state (ADR 0130 S2). Re-exported because operator_api.chat_routes
# reaches server code only over its grandfathered ``-> server.chat`` import edge —
# operator_api must not import server.* directly, and lint-imports' ignore list must
# never grow. COPIES of the bindings: patch server.session_state, never these names.
from server.session_state import (  # noqa: F401 — re-export
    live_state_fields,
    note_session_deleted,
)

# Server-held session LIST state (ADR 0130 S6). Same grandfathered re-export edge: the
# registry writes/reads the durable chat-session list (created_at/title/open-closed) and
# publishes the session.created/renamed/closed/reopened/deleted events. COPIES of the
# bindings — patch server.session_registry, never these names.
from server.session_registry import (  # noqa: F401 — re-export
    close_session as close_chat_session_list,
    delete_session as delete_chat_session_list,
    migrate_sessions as migrate_chat_session_list,
    read_session_list as read_chat_session_list,
    register_session as register_chat_session_list,
    rename_session as rename_chat_session_list,
    reopen_session as reopen_chat_session_list,
)

# Session ops (/compact, export, /btw, rewind, fork) moved to
# server/chat_session_ops.py and the non-streaming usage/telemetry helpers to
# server/turn_telemetry.py (#3810). Re-exported so ``from server.chat import …`` and
# operator_api.chat_routes keep resolving. These are COPIES of the bindings: patch the
# defining module, never these names (tests/test_chat_session_ops_seam.py guards it).
from server.chat_session_ops import (  # noqa: F401 — re-export
    _compaction_message,
    _export_message,
    _fork_message,
    _rewind_message,
    aside_session,
    compact_session,
    export_session,
    forget_delegate_conversations,
    forget_delegate_conversations_for_session,
    fork_session,
    rewind_session,
)

# The streaming turn event loop (``_run_turn_stream``) and the helpers only it uses moved to
# server/turn_stream.py (#3874). ``_run_native_turn`` below calls it through the module
# (``_turn_stream._run_turn_stream``) so a patch there intercepts; these re-exports are
# COPIES of the bindings — patch server.turn_stream, never these names
# (tests/test_turn_stream_seam.py guards it).
from server import turn_stream as _turn_stream
from server.turn_stream import (  # noqa: F401 — re-export
    _BG_DISPATCH_REFUSED,
    _BG_JOB_ID,
    _TOOL_NODE,
    _delegation_summary,
    _lc_internal_call_marker,
    _paragraph_break,
    _run_turn_stream,
    _speaks_for_the_lead,
)

# The non-streaming turn driver (``_chat_langgraph_impl``, its lifted ``_native_turn``) and
# ``_trace_reply_output`` moved to server/turn_sync.py (#3917). ``_chat_langgraph`` below
# calls it through the module (``_turn_sync._chat_langgraph_impl``) so a patch there
# intercepts; these re-exports are COPIES of the bindings — patch server.turn_sync, never
# these names (tests/test_turn_sync_seam.py guards it).
from server import turn_sync as _turn_sync
from server.turn_sync import (  # noqa: F401 — re-export
    _chat_langgraph_impl,
    _trace_reply_output,
)

# The goal drive loop and the autonomous HITL auto-answer — ONE copy both turn drivers
# use (#3884). Not re-exported: reach it as ``_goal_loop.<name>`` (tests/test_goal_loop_seam.py).
from server import goal_loop as _goal_loop
from server.turn_telemetry import (  # noqa: F401 — re-export under the historical private names
    make_usage_callback as _make_usage_callback,
    record_local_turn as _record_local_turn,
    sum_usage as _sum_usage,
    telemetry_usage as _telemetry_usage,
)

log = logging.getLogger("protoagent.server")


def private_steering_enabled() -> bool:
    """Read the private-steering opt-in; absent config keeps it disabled."""
    return bool(getattr(STATE.graph_config, "private_steering_enabled", False))


# Chars of a background *report* injected into the spawning turn. Shrunk 6000 → 3000
# (ADR 0070 D2): a substantial report is now ALSO indexed into the knowledge store at
# completion, so the notification carries a summary-sized excerpt plus a pointer to
# the searchable full text instead of a third of the context window.
#
# This applies to ``spawn`` jobs only — an LLM subagent turn whose result is a REPORT an
# autonomous worker wrote. A ``spawn_work`` job (``deterministic``; ``delegate_to``,
# ``knowledge_ingest``) is a different thing: its result is the DELIVERABLE the caller
# dispatched and is waiting on, and truncating that destroys the work product rather than
# summarizing it (#2363, from #2352 — a delegate's reply arriving chopped at 3000 chars,
# with the operator hand-copying the rest out of the console). Those are delivered whole.
#
# Foreground ``delegate_to`` was never capped, so capping the background path made the
# SAME reply arrive differently depending on whether the orchestrator held its turn open —
# background vs foreground is a transport choice, not a content policy.
_BG_RESULT_CAP = 3000


def _drain_background(session_id: str) -> tuple[list, list[dict]]:
    """Pull completed background jobs for this session (ADR 0050) and render model
    messages to prepend to the turn's input.

    Drains exactly-once (the store flips ``notified`` atomically), so a completion is
    announced to the model on the spawning session's next turn and never again. Returns
    ``(messages, room_replies)``; both are empty on a normal turn. A background
    delegate contributes one authored room frame in honest completion order (#3051).

    Two delivery shapes, keyed on what the result IS (#2363):

    * a ``spawn`` job's result is a **report** an autonomous subagent wrote — excerpt it at
      ``_BG_RESULT_CAP`` and point at the history-store copy (ADR 0070 D2);
    * a ``spawn_work`` job's result (``deterministic``) is the **deliverable** the caller
      dispatched — deliver it whole.
    * a background delegate with ``result_author`` is that participant's own reply —
      persist a ``<room-message>`` and emit its matching live authorship frame (#3051).

    The excerpt path's ``recall_session`` pointer names the origin session for jobs
    eligible for indexing: ``_spawn_report_index`` runs from the A2A terminal hook, i.e. for
    ``spawn`` jobs, which are exactly the ones that reach the truncation branch. Keep those
    two in step — a pointer at an index that never ran sends the model to an empty search
    (#2362), which is worse than the truncation it is trying to soften.
    """
    mgr = getattr(STATE, "background_mgr", None)
    if mgr is None or not session_id:
        return [], []
    try:
        jobs = mgr.store.drain_pending(session_id)
    except Exception:  # noqa: BLE001 — never break a turn over the drain
        log.exception("[background] drain failed for session %s", session_id)
        return [], []
    if not jobs:
        return [], []
    from langchain_core.messages import HumanMessage

    msgs = []
    room_replies: list[dict] = []
    for j in jobs:
        result = j.result or ""
        # Why a non-completed job ended (#3945) — surfaced wherever the job is briefed.
        _err = "" if j.status == "completed" else str(getattr(j, "error", "") or "")
        author = str(getattr(j, "result_author", "") or "")
        if author:
            # Persist the same envelope as foreground/direct addressing so the lead,
            # history reload, later participant catch-up, and live console all agree
            # that these are the delegate's own words. The lead turn continues after
            # these frames and still provides its synthesis.
            from graph.mention_op import _envelope

            ok = j.status == "completed"
            # The peer's task id (#5053): a failure the peer accepted is a KNOWN failed
            # request, never to be mistaken for a message that silently went missing.
            _peer = str(getattr(j, "peer_task_id", "") or "")
            _why = "; ".join(x for x in (_err, f"{author} task {_peer}" if _peer and not ok else "") if x)
            _note = f"({j.status}: {_why})" if _why else f"({j.status})"
            if ok:
                text = result.strip() or "(replied with nothing)"
            else:
                # A failed delegate's partial reply still gets the status + cause appended,
                # so neither the lead nor the console mistakes it for a finished answer.
                text = f"{result.strip()}\n\n{_note}" if result.strip() else _note
            msgs.append(
                HumanMessage(
                    content=_envelope(author, text),
                    additional_kwargs={
                        "lc_source": "room",
                        "room": {"from": author, **({} if ok else {"failed": True})},
                    },
                )
            )
            room_replies.append({"id": j.id, "author": author, "from": "assistant", "text": text, "ok": ok})
            continue
        # A deterministic work job's result is the deliverable — deliver it whole (#2363).
        if not getattr(j, "deterministic", False) and len(result) > _BG_RESULT_CAP:
            # Completed, non-incognito reports this size are eligible for indexing at completion
            # (ADR 0070 D2) — say so; incognito/failed/chained (background-origin)
            # ones only live in the jobs DB.
            searchable = (
                f" — look for the full report with recall_session(session_id={j.origin_session!r})"
                if (
                    j.status == "completed"
                    and not getattr(j, "origin_incognito", False)
                    and not (j.origin_session or "").startswith("background:")
                )
                else ""
            )
            result = result[:_BG_RESULT_CAP] + (
                f"\n\n…[truncated to {_BG_RESULT_CAP} chars{searchable}; the operator can open "
                f"the full text from the console background report card (job id {j.id})]"
            )
        body = (
            "<task-notification>\n"
            "A background agent finished a task you delegated earlier:\n"
            f"<job-id>{j.id}</job-id>\n"
            f"<subagent>{j.subagent_type}</subagent>\n"
            f"<description>{j.description}</description>\n"
            f"<status>{j.status}</status>\n" + (f"<error>{_err}</error>\n" if _err else "") + "<result>\n"
            # Why it failed (#3945), so the agent reports the real cause to the operator
            # instead of guessing from an empty result.
            f"{result}\n"
            "</result>\n"
            "</task-notification>"
        )
        msgs.append(HumanMessage(content=body))
    log.info("[background] drained %d completion(s) into session %s", len(msgs), session_id)
    return msgs, room_replies


def _drain_background_messages(session_id: str) -> list:
    """Compatibility view of :func:`_drain_background` for model-facing callers/tests."""
    return _drain_background(session_id)[0]


def _goal_continuation_config(config: dict, goal_state) -> dict:
    """The LangGraph config for one goal *continuation* turn.

    Same-session goals reuse ``config`` (the checkpointer keeps the transcript so the model
    sees prior iterations). Fresh-context goals (Ralph loop) get a scoped, per-iteration
    ``thread_id`` so the checkpointer starts clean each turn — derived from the CURRENT
    ``config`` thread_id so the streaming and non-streaming drive loops (both ``a2a:…``
    since ADR 0069 unified the prefix) build it identically instead of each hand-rolling
    it. (They had drifted: the two paths re-derived the base thread_id differently and
    only the streaming one set ``recursion_limit`` — this unifies both.) Durable state
    lives in the goal's plan artifact on disk, not the thread.

    Known gap (#3931, rare): a goal-driven turn is autonomous and never parks, but a
    fresh-context goal the operator SETS mid-turn leaves that turn attended — so if one of
    its continuations asks (``ask_human`` / a form / an approval), both drivers park it on
    THIS scoped ``…:goal-iter-N`` thread. The operator's answer, though, is routed by the
    session's BASE thread id (the HITL hold / resume read the base thread's pending
    interrupt), so it doesn't resume the parked continuation: it runs as a fresh turn on the
    base thread, and the ``…:goal-iter-N`` interrupt is left stranded (the next iteration
    gets ``…:goal-iter-N+1``). Durable goal state is the plan artifact, so nothing is lost
    beyond that one ask; routing the answer here would need the parked thread id persisted
    per session.
    """
    if not (goal_state and getattr(goal_state, "fresh_context", False)):
        return config
    base_tid = (config.get("configurable") or {}).get("thread_id") or "goal"
    return {
        "configurable": {"thread_id": f"{base_tid}:goal-iter-{goal_state.iteration}"},
        "recursion_limit": getattr(STATE.graph_config, "max_iterations", 200),
    }


def _setup_required_message() -> list[dict[str, Any]]:
    """Returned by chat endpoints when there is no compiled graph.

    The console hides the chat pane until setup completes, but the
    HTTP /api/chat, OpenAI-compat, and A2A endpoints don't know the
    UI state — so they emit a plain-text message instead of 500ing on
    ``STATE.graph is None``. Three graphless states, three messages: the
    wizard hasn't run; a native OAuth provider is signed out (#2458)
    and needs an in-console reconnect; or setup finished with no model
    connected ("Explore without a model", #4566). Telling either of the
    latter two to "finish setup" points them at a wizard that IS
    complete — so they get the reconnect / connect-a-model prompt instead.
    """
    auth_err = getattr(STATE, "graph_auth_error", None)
    if auth_err:
        return [
            {
                "role": "assistant",
                "content": (
                    f"**Signed out.** {auth_err.get('message') or 'The model provider is disconnected.'} "
                    "Chat is disabled until the provider is reconnected from the console."
                ),
            }
        ]
    from graph.config_io import is_setup_complete

    if is_setup_complete():
        # Explore mode (#4566): setup is done but no model is connected, so the graph is
        # intentionally uncompiled (and there's no OAuth sign-out). Point the operator at
        # Settings ▸ Model rather than at a wizard that's already complete.
        return [
            {
                "role": "assistant",
                "content": (
                    "**No model connected.** Setup is complete, but no model is configured yet. "
                    "Connect one in Settings ▸ Model to enable chat."
                ),
            }
        ]
    return [
        {
            "role": "assistant",
            "content": (
                "**Setup required.** The setup wizard has not been completed. "
                "Open the UI and finish the wizard, or POST the completed config "
                "to `/api/config/setup` before calling chat endpoints."
            ),
        }
    ]


# ---------------------------------------------------------------------------
# Chat backend — called by the A2A handler + OpenAI-compat endpoint
# ---------------------------------------------------------------------------


async def chat(
    message: str,
    session_id: str,
    *,
    interpret: bool = False,
    model: str | None = None,
    incognito: bool = False,
    hitl_resume: bool = False,
    images: list[tuple[str, str]] | None = None,
    tool_fence: list[str] | None = None,
    origin: str = "local",
) -> list[dict[str, Any]]:
    """Route a user message through LangGraph and return the final assistant
    response as a list of ``{"role": "assistant", "content": ...}`` dicts.

    This is the non-streaming entry point used by the console + the OpenAI-compat
    endpoint. The A2A handler uses ``_chat_langgraph_stream`` instead to
    capture tool events and emit the cost-v1 DataPart on the terminal
    artifact. ``model`` overrides the lead model for this turn (per-tab / per
    OpenAI request); unset → the configured default. ``incognito`` (ADR 0069
    D3b) marks the turn as leaving no memory trail: no session-summary
    persistence, no memory injection. ``hitl_resume`` marks the message as the
    operator's answer to a pending HITL interrupt (#1560 — the desktop /api/chat
    fallback's analogue of the streaming path's ``hitl_resume`` metadata).
    ``images`` (#1943) carries inbound vision parts as ``[(media_type, uri)]``,
    same shape and gating as the streaming path's — forwarded to the model only
    when it's vision-capable. ``tool_fence`` (#2972) is a per-turn tool allowlist
    for a turn that originated with an untrusted party (a plugin surface relaying
    another operator's agent, say): it rides the state as ``subagent_fence`` — the
    same channel a detached background subagent run uses (#1639) — so
    ``SubagentFenceMiddleware`` blocks any tool call outside it. Unset → no fence.
    ``origin`` (#3000) names the surface this turn came from — ``v1``, ``api-chat``,
    ``plugin`` — and prefixes the telemetry row's key, since these turns have no A2A
    task to name them. Without it a row from the OpenAI-compat endpoint is
    indistinguishable from one the console produced, and "which surface is spending
    this" is the question those rows exist to answer. It also decides autonomy (#3891
    F2): a server-fired origin (``server.turn_control._AUTONOMOUS_ORIGINS``) auto-answers
    a HITL pause instead of echoing it, as the streaming driver does for that origin.
    ``interpret`` selects a read-only, schema-validated Work proposal before
    command dispatch, goal continuation, or extraction can mutate state. Its
    reply and transcript entry are tagged as system work.
    """
    if interpret and STATE.graph is not None:
        from server.work_interpret import interpret_turn

        return await interpret_turn(message, session_id, model=model, tool_fence=tool_fence, origin=origin)
    if STATE.graph is None:
        return _setup_required_message()
    return await _chat_langgraph(
        message,
        session_id,
        model=model,
        incognito=incognito,
        hitl_resume=hitl_resume,
        images=images,
        tool_fence=tool_fence,
        origin=origin,
    )


# Cap tool input/output previews so a single frame stays small on the wire.
_TOOL_PREVIEW_CHARS = 800


def _coerce_tool_value(value) -> str:
    """Render a tool input/output for a tool-call card.

    Structured values (dict/list) become compact JSON with double quotes so
    the console can pretty-print them — Python's ``str()`` would emit a repr
    with single quotes that no JSON parser accepts. Everything else is
    stringified. Always truncated to keep the SSE frame small.
    """
    if value is None or value == "":
        return ""
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False, default=str)[:_TOOL_PREVIEW_CHARS]
        except (TypeError, ValueError):
            pass
    return str(value)[:_TOOL_PREVIEW_CHARS]


def _tool_payload(value):
    """The payload of a tool result, whatever shape the tool returned.

    A tool may return a plain value, a ``ToolMessage``, or — since #3102 — a
    ``Command(update={"messages": [...]})`` that writes conversation state and carries
    its own terminating ``ToolMessage``. A ``Command`` has no ``.content``, so the old
    ``getattr(value, "content", value)`` fell straight through to ``str()`` and rendered
    the whole `Command(update={...})` repr — envelopes, tool_call_ids and all — into the
    chat as the delegate's reply.

    The terminator is what the tool actually returned to the model, so that is the
    payload: take the LAST ToolMessage in the update, which is where ToolNode requires it.
    """
    update = getattr(value, "update", None)
    if isinstance(update, dict):
        messages = update.get("messages")
        if isinstance(messages, list):
            for msg in reversed(messages):
                if getattr(msg, "type", "") == "tool" or type(msg).__name__ == "ToolMessage":
                    return getattr(msg, "content", msg)
            # A Command that updates state without a terminator has no payload to show;
            # its repr is never the right answer.
            return ""
    return getattr(value, "content", value)


def _coerce_tool_output(value) -> str:
    """Unwrap a tool result to its payload.

    ``on_tool_end`` hands back the LangChain ``ToolMessage``, whose ``str()``
    leaks ``name=``/``tool_call_id=`` noise — the card wants the actual
    ``.content``. Falls back to the raw value for plain returns.
    """
    return _coerce_tool_value(_tool_payload(value))


# The background-delegation receipt parsing (``_BG_JOB_ID`` / ``_BG_DISPATCH_REFUSED`` /
# ``_delegation_summary``) moved to server/turn_stream.py (#3874).


def _coerce_room_text(value) -> str:
    """A delegate's reply/query as a chat MESSAGE — full text, never preview-capped.

    ``_coerce_tool_output`` truncates at ``_TOOL_PREVIEW_CHARS`` (800) because a tool CARD
    is a preview. A room bubble is the participant's actual message, so it must carry the
    whole thing — the same as the operator-`@` path, which returns the delegate's reply
    uncapped. Unwraps the ToolMessage and renders structured content as JSON, minus the
    cap. (#3042 truncation: a long review came through cut at ~800 chars.)
    """
    v = _tool_payload(value)
    if v is None or v == "":
        return ""
    if isinstance(v, (dict, list)):
        import json as _json

        try:
            return _json.dumps(v, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            pass
    return str(v)


def _tool_output_chars(value) -> int:
    """True size of a tool result BEFORE the preview truncation (#2775).

    The SSE frame's ``output`` is capped at ``_TOOL_PREVIEW_CHARS`` (800 ≈ 200
    tokens), which is below the console cost chip's own 250-token display floor
    — estimating from the preview made the #2282 chip mathematically dead. Same
    coercion as the preview (ToolMessage unwrap, dict/list → JSON), minus the cap.
    """
    v = _tool_payload(value)
    if v is None or v == "":
        return 0
    if isinstance(v, (dict, list)):
        try:
            return len(json.dumps(v, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            pass
    return len(str(v))


def _interrupt_payload(val) -> dict:
    """Shape a LangGraph interrupt value into the ``input-required`` payload the
    A2A layer parks and the console renders. Richer HITL shapes pass through:
    ``ask_human`` → ``{"question": …}``; ``request_user_input`` → ``{"kind":"form",
    "title", "description", "steps":[…]}``; ``run_command`` approval →
    ``{"kind":"approval", "title", "detail", …}``. Anything else degrades to a
    question with the stringified value. The console renders by shape (prompt vs
    JSON-schema form vs Approve/Deny); the resume value is a string for a
    question, a dict for a form, and a decision for an approval.

    An unrecognised dict still reads as prose: its ``prompt``/``message``/``text`` becomes
    the question and its ``title`` the card's heading. Only a dict with no text at all
    shows as JSON. It used to be ``str(dict)``, a Python repr with escaped newlines.

    A dict interrupt may also carry an optional ``display`` — inert render data beside the
    prompt (ADR 0118), the only supported shape being a bounded ``table``. It's validated
    host-side (``server/hitl_display.py``) and carried through on every dict path; an
    invalid/unsupported/oversized one is dropped WITHOUT touching the pause's prose, options
    or resume value. The caller's payload is copied, never mutated."""
    if isinstance(val, dict) and (val.get("question") or val.get("kind") in ("form", "approval")):
        return _carry_display(val)
    if isinstance(val, dict):
        text = next(
            (val[k] for k in ("prompt", "message", "text") if isinstance(val.get(k), str) and val[k].strip()), ""
        )
        if not text:
            # Inert `display` data is never part of the unknown-client prose fallback — it
            # rides only in the vetted slot below, so it's excluded from this JSON dump.
            text = json.dumps(
                {k: v for k, v in val.items() if k != "display"}, indent=2, ensure_ascii=False, default=str
            )
        out = {"question": text}
        if isinstance(val.get("title"), str) and val["title"].strip():
            out["title"] = val["title"]
        display = _hitl_display.validate_display(val.get("display"))
        if display is not None:
            out["display"] = display
        return out
    return {"question": (str(val) if val is not None else "Input required.")}


def _carry_display(val: dict) -> dict:
    """Return a recognised interrupt payload (question/form/approval) with its optional
    ``display`` validated, without mutating the input.

    A legacy payload (no ``display`` key) is returned VERBATIM — same object, same shape —
    so its pre-change identity and decision contract are untouched. When a ``display`` is
    present, the payload is shallow-copied and the validated bounded table (or nothing, if
    it fails :func:`server.hitl_display.validate_display`) takes its place. Every other
    field — ``question``/``kind``/``title``/``description``/``detail``/``steps``/``options``
    and the resume shape — rides through unchanged."""
    if "display" not in val:
        return val
    out = {k: v for k, v in val.items() if k != "display"}
    display = _hitl_display.validate_display(val["display"])
    if display is not None:
        out["display"] = display
    return out


async def _pending_interrupt(config: dict):
    """The FIRST pending LangGraph interrupt for this thread as ``(interrupt_id, value)``,
    or ``None``. Both chat paths read the same snapshot to detect a turn that paused for
    human input instead of producing a final answer.

    A turn can pend SEVERAL interrupts at once: the tool node runs an assistant turn's
    tool calls concurrently, so two approval-gated tools called in one turn both hit
    ``interrupt()`` before either resolves. They drain one at a time — the first is
    surfaced, the operator's answer resumes exactly that one BY ID (a bare resume with
    more than one pending is a hard LangGraph error), and the graph re-pauses on the
    next still-unanswered interrupt, which surfaces on the following pass."""
    try:
        snapshot = await STATE.graph.aget_state(config)
    except Exception:
        return None
    # Task-level first, SKIPPING completed tasks: a super-step doesn't commit until all
    # its parallel tasks finish, so an already-ANSWERED interrupt stays in the snapshot
    # (its task carries a ``result``) alongside the still-unanswered ones. Surfacing it
    # again would loop the operator on a question they already answered.
    pending = []
    for t in getattr(snapshot, "tasks", ()) or ():
        if getattr(t, "result", None) is not None:
            continue
        pending.extend(getattr(t, "interrupts", ()) or ())
    if not pending:
        # Fallback for snapshot shapes without task-level interrupts.
        pending = list(getattr(snapshot, "interrupts", None) or [])
    if not pending:
        return None
    if len(pending) > 1:
        log.info(
            "[hitl] %d interrupts pending at once (parallel gated tool calls) — surfacing "
            "one at a time; each resume targets its interrupt id.",
            len(pending),
        )
    first = pending[0]
    return (getattr(first, "id", None), getattr(first, "value", first))


async def _pending_interrupt_value(config: dict):
    """Just the pending interrupt's value (the payload the console renders), or ``None``."""
    found = await _pending_interrupt(config)
    return None if found is None else found[1]


async def _resume_payload(config: dict, resume_value):
    """What ``Command(resume=…)`` should carry: the id-keyed form ``{interrupt_id: value}``
    answering exactly the surfaced (first-pending) interrupt. The bare value is only a
    fallback for an unreadable snapshot / an id-less interrupt — safe there, since with a
    single pending interrupt both forms are equivalent, and multi-pending implies modern
    LangGraph whose interrupts always carry ids."""
    found = await _pending_interrupt(config)
    iid = found[0] if found else None
    if found:
        # An ask-tier decision (ADR 0124 D5) stands in for the tool's own approval card, so
        # the operator's answer is translated into the approve / deny that card expects.
        from graph.unattended_policy import resume_value as _policy_resume_value

        resume_value = _policy_resume_value(found[1], resume_value)
    return {iid: resume_value} if iid else resume_value


async def _clear_pending_interrupt(config: dict) -> None:
    """Discard a pending (un-resumed) LangGraph interrupt so the thread is left in a clean,
    non-interrupted state. Used when an autonomous turn gives up on a HITL pause it can't
    answer (below): ``aupdate_state(config, None)`` advances the checkpoint past the interrupt
    WITHOUT running the model — verified to clear ``snapshot.interrupts`` and let the next
    fresh-input turn run clean. Best-effort: a failure here must never break the turn, and the
    next fresh turn supersedes a stray interrupt anyway."""
    try:
        await STATE.graph.aupdate_state(config, None)
    except Exception:  # noqa: BLE001 — clearing is defensive; never break the turn
        log.debug("[hitl] could not clear pending interrupt on autonomous give-up", exc_info=True)


def this_turn_messages(result) -> list:
    """The messages THIS turn produced — everything after the last ``HumanMessage``.

    ``graph.ainvoke`` returns the whole accumulated conversation from the
    checkpointer, not just the turn's additions. Scanning all of it for "the last
    assistant message" is only correct while every turn actually produces one:
    a turn whose model call dies mid-stream appends its HumanMessage and nothing
    else, so an unbounded reverse scan walks straight past it and returns the
    PREVIOUS turn's answer — a complete, coherent, plausible reply to the wrong
    question, with no error to give it away (#2300).

    The last HumanMessage is the boundary: the turn's own input. A ``hitl_resume``
    turn adds no new HumanMessage (it resumes via ``Command``), so the slice
    correctly still covers the interrupted turn's work, which is this turn's too.
    """
    messages = (result or {}).get("messages", []) or []
    from langchain_core.messages import HumanMessage

    for i in range(len(messages) - 1, -1, -1):
        if isinstance(messages[i], HumanMessage):
            return list(messages[i + 1 :])
    return list(messages)


_ASKED_PREFIX = "Asked, waiting for the operator's answer (decision "
_ASKED_RE = re.compile(r"^Asked, waiting for the operator's answer \(decision [^)]*\): (?P<q>.*?) Their answer arrives", re.S)


def _operator_tool_reply(name: str | None, text: str) -> str:
    """Keep a successful no-pause ask's model instructions out of the chat reply.

    Only the fallback for a turn whose model wrote no text after asking: the model
    normally replies itself. Names the question so it never reads as one fixed line."""
    if name == "request_decision" and text.startswith(_ASKED_PREFIX):
        m = _ASKED_RE.match(text)
        question = m.group("q").strip() if m else ""
        return f"I've asked you: {question}" if question else "I've asked you a question; answer whenever you're ready."
    return text


def _last_tool_text(result) -> str:
    """The last tool result's text in THIS turn — the fallback when a turn produced
    no assistant text (e.g. a ``wait`` yield, whose 'Wait scheduled…' confirmation
    is a ToolMessage, not an AIMessage). Bounded to the current turn for the same
    reason as ``this_turn_messages`` (#2300): an unbounded scan would answer with a
    prior turn's tool output."""
    from langchain_core.messages import ToolMessage

    for msg in reversed(this_turn_messages(result)):
        if isinstance(msg, ToolMessage) and msg.content:
            return _operator_tool_reply(msg.name, msg.content if isinstance(msg.content, str) else str(msg.content))
    return ""


# Byte-matches the protobanana plugin's middleware marker: the plugin skips any
# message whose text already carries it, so core bridging and the plugin's
# (pre-min-host-version) middleware never double-save an attachment.
_ATTACHMENT_REFS_MARKER = "[attached-image refs]"


def _bridge_attachment_ids(images: list[tuple[str, str]] | None, session_id: str | None = None) -> str:
    """Persist ``data:`` image attachments to the media store; return the id note.

    The tools side of native vision (#1969): the model can SEE an attachment but
    cannot echo megabytes of base64 out of its vision context into a tool
    argument — so each image is saved once at turn entry (before the vision
    gate, so text-only models get the refs too) and named by media id in a text
    note any media-ref-taking tool can act on.

    Remote http(s) image URLs are left alone — no server-side fetch (SSRF).
    A failed save degrades to today's behavior (no note); it never breaks the turn.
    """
    import base64

    from infra.media import save_media

    ids: list[str] = []
    for mime, uri in images or []:
        if not uri.startswith("data:image/") or "," not in uri:
            continue
        try:
            _header, b64 = uri.split(",", 1)
            meta = {"source": "user_attachment"}
            if session_id:
                meta["session_id"] = session_id
            ref = save_media(base64.b64decode(b64), mime or "image/png", meta)
            ids.append(ref.id)
        except Exception:  # noqa: BLE001 — one bad part must not kill the turn
            log.warning("[media] failed to persist an attached image", exc_info=True)
    if not ids:
        return ""
    listing = ", ".join(f"image {i} = `{mid}`" for i, mid in enumerate(ids, start=1))
    return (
        f"{_ATTACHMENT_REFS_MARKER} the user's attached image(s) are saved and can be "
        f"passed to image tools by media id: {listing}"
    )


def _vision_human_message(
    message: str,
    images: list[tuple[str, str]] | None = None,
    *,
    session_id: str | None = None,
    incognito: bool = False,
):
    """The turn's user message, with native vision (ADR 0021): when the model is
    vision-capable and the turn carried image parts, a multimodal content list
    (text + image_url blocks) the model sees directly — not piped through
    extraction. Non-vision models get plain text (image blocks dropped), the
    same gating on both the streaming and non-streaming (#1943) paths.

    Attachments are also bridged into the media store (#1969) so tools can
    reference them by id — on vision AND non-vision models — except on
    incognito turns (ADR 0069: no persistence)."""
    from langchain_core.messages import HumanMessage

    # When it was sent — the verbatim operator block a compaction carries forward quotes it
    # with its time (ADR 0127 D3). Providers never see ``additional_kwargs``.
    from graph.compaction_engine import sent_at_kwargs

    # A privately-steered turn's input says so (empty for an ordinary turn): the compaction
    # archive drops the whole private turn by it (graph.private_sessions.public_part).
    from graph.private_sessions import private_kwargs

    stamps = {**sent_at_kwargs(), **private_kwargs()}
    if images and message:
        # Rewind matches what the client submitted, before media IDs or omission notes.
        from graph.rewind_op import SUBMITTED_TEXT_LENGTH

        stamps[SUBMITTED_TEXT_LENGTH] = len(message.strip())
    note = "" if incognito else _bridge_attachment_ids(images, session_id)
    if images and getattr(STATE.graph_config, "model_vision", False):
        blocks: list[dict] = [{"type": "text", "text": message}] if message else []
        # Fit each inline image before it enters the checkpointed history: an oversized
        # attachment would otherwise poison every later turn once the provider's
        # many-image limit applies (graph/image_limits.py). http URLs pass through.
        # An image that can't be made safe (decode-cap canvas, unshrinkable) is dropped
        # with a note rather than stored.
        fitted = [fit_data_uri(uri) for _mt, uri in images]
        blocks += [{"type": "image_url", "image_url": {"url": uri}} for uri in fitted if uri is not None]
        if any(uri is None for uri in fitted):
            blocks.append({"type": "text", "text": "[an attached image was omitted: too large to send to the model]"})
        if note:
            blocks.append({"type": "text", "text": note})
        return HumanMessage(content=blocks, additional_kwargs=stamps)
    return HumanMessage(content=f"{message}\n\n{note}".strip() if note else message, additional_kwargs=stamps)


# ── loopback human-operator delegation (ADR 0131 P1a.2; dormant) ─────────────────
# The loopback self-POST runs as an ordinary operator turn (_start_steer_turn below) and keeps
# doing so unchanged for every non-private steer. A PRIVATE steer (later, P1b) cannot ride the
# shared operator bearer alone — that credential is operator TIER but a self-invocation, not a
# human (auth.self_invocation_headers), so it never confers human-operator status by itself.
# Instead the console-authenticated sender mints a single-operation delegation bound to an
# opaque operation reference and the task id; the loopback intake redeems it idempotently (a
# transport retry re-presents the SAME token and gets the SAME grant, never a replay refusal).
# P1b.2 binds the operation reference to the persisted private-input id; here it is an opaque
# string. Both helpers are dormant — only the P1a.2 proof tests exercise them today.
_LOOPBACK_AUDIENCE = "loopback-self"


def _mint_loopback_delegation(*, context: str, operation: str, task_id: str = "") -> str:
    """Mint the single-operation loopback delegation a private self-POST carries (dormant)."""
    from graph.fleet.delegation import ISSUER_LOOPBACK, mint_delegation

    return mint_delegation(
        audience=_LOOPBACK_AUDIENCE,
        method="SendMessage",
        context=context,
        operation=operation,
        task_id=task_id,
        issuer=ISSUER_LOOPBACK,
    )


def _redeem_loopback_delegation(headers, *, context: str, operation: str, task_id: str = "", revocation_check=None):
    """Idempotently redeem a loopback delegation from ``headers``; the verified grant or None.

    Only a loopback-issued delegation bound to this context/operation/task is honored, and it is
    redeemed idempotently so a retried self-POST does not trip replay rejection. A missing header
    or any verification failure — forged, wrong target, expired, revoked, or an unreadable
    revocation service — returns None (fails CLOSED). Localhost and ``self_invocation_headers``
    confer nothing here; the delegation is the only thing that does.

    Goes through ``auth.resolve_human_operator`` (the one fail-closed verify-and-redeem wrapper)
    rather than copying it, pinning ``allowed_issuers`` to the loopback issuer so a proxy-issued
    token is never honored by a loopback owner."""
    from types import SimpleNamespace

    from a2a_impl.auth import resolve_human_operator
    from graph.fleet.delegation import ISSUER_LOOPBACK

    return resolve_human_operator(
        SimpleNamespace(headers=headers or {}),
        audience=_LOOPBACK_AUDIENCE,
        method="SendMessage",
        context=context,
        operation=operation,
        task_id=task_id,
        idempotent=True,
        allowed_issuers=frozenset({ISSUER_LOOPBACK}),
        revocation_check=revocation_check,
    )


# ── private-steer intake carriage (ADR 0131 P1b.2; dormant) ──────────────────────
# A private steer is recorded into the P1b.1 partition BEFORE any turn starts (see
# steer_or_start_turn below); the loopback then carries only this opaque reference plus the
# single-use delegation (above), never the private text, never images. The reference is
# resolved back to the text ONLY here, inside the trusted runner, before the graph runs —
# fail-closed, with no SendMessage fallback. Live only via the steer route (P1h.3, flag on).
# The one wire constant is imported from the partition module so the two can never drift.
from a2a_impl.private_intake import PRIVATE_INPUT_PREFIX as _PRIVATE_INPUT_PREFIX  # noqa: E402

_PRIVATE_UNAVAILABLE = "This turn could not continue: its private input is unavailable."


def _private_partition_store():
    """The P1b.1 partition task store over this instance's A2A engine, or None when there is
    no A2A stack (a headless test app). A fresh wrapper is cheap — it is stateless over the
    shared engine, and ``save_private``/``get_record`` carry their own transactions."""
    engine = getattr(STATE, "a2a_task_engine", None)
    if engine is None:
        return None
    from a2a_impl.stores import ReasoningCoalescingTaskStore, resolve_task_owner

    return ReasoningCoalescingTaskStore(engine, owner_resolver=resolve_task_owner)


@contextlib.asynccontextmanager
async def _private_segment_tool_scope(private: bool):
    """Run a privately-steered turn's graph under the private segment tool fence.

    The live seam for ``graph.tool_access.private_segment_fence``: every model call and tool
    call of the turn (they run in tasks that copy this context) sees a private segment, so
    ``SubagentFenceMiddleware`` permits only local read tools. An ordinary turn binds nothing
    and keeps exactly its own fence. Not gated on any flag — a resolved private reference IS
    the private segment."""
    if not private:
        yield
        return
    with private_segment_scope(lambda: True):
        yield


async def _resolve_private_turn_input(message: str, session_id: str, request_metadata: dict | None):
    """Redeem the delegation and resolve an opaque private-input reference to its text.

    Returns ``(True, text, store, context)`` on success and ``(False, "", None, None)`` on any
    fail-closed outcome — no partition store, a missing/forged/wrong-target/expired/revoked/
    unbound delegation, or a missing/unknown-version record. The caller MUST refuse the turn on
    ``False`` rather than run the reference as a literal message; on success it reuses the
    returned store + operator context to fold the turn's reply back into the same record."""
    from a2a_impl import private_intake
    from graph.fleet.delegation import DELEGATION_HEADER

    store = _private_partition_store()
    if store is None:
        return False, "", None, None
    token = str((request_metadata or {}).get(DELEGATION_HEADER) or "")
    if not token:
        return False, "", None, None
    # The delegation is bound to this context + reference (operation); idempotent so a
    # transport retry of the self-POST redeems the SAME grant rather than tripping replay.
    delegation = _redeem_loopback_delegation({DELEGATION_HEADER: token}, context=session_id, operation=message)
    if delegation is None:
        return False, "", None, None
    from a2a.server.context import ServerCallContext

    context = ServerCallContext(state={"principal_kind": delegation.principal_kind})
    text = await private_intake.resolve_private_input(store, message, delegation=delegation, context=context)
    return (True, text, store, context) if text is not None else (False, "", None, None)


# ── in-process order of one session's private executions (ADR 0131 P1c; #5504) ───
# The thread lock is released between a failed pass and its retry, and before the durable
# segment is settled on exit, so it cannot by itself keep a second private turn from finding
# the segment still ``running``. This registry does: per session, ONE private execution is
# ``active`` from before its claim until after its settlement, and the others enter in
# acceptance (``seq``) order. ``expected`` holds turns the route accepted whose loopback has
# not reached the runner yet (seq → the monotonic time to stop waiting for it); ``arrived``
# holds the runners waiting or running (seq → reference). Process-local by design: a
# restart empties it and the durable queue is recovered instead.
_PRIVATE_ARRIVAL_WAIT = 35.0  # a little past the loopback send's own 30s timeout
_PRIVATE_RUNS: dict[str, dict] = {}


def _private_runs(session_id: str) -> dict:
    return _PRIVATE_RUNS.setdefault(session_id, {"active": None, "arrived": {}, "expected": {}})


def _expect_private_run(session_id: str, seq: int) -> None:
    """The route accepted ``seq`` and is about to send it: later turns wait for it to arrive."""
    order = _private_runs(session_id)
    if seq not in order["arrived"]:
        order["expected"][seq] = time.monotonic() + _PRIVATE_ARRIVAL_WAIT


def _forget_private_run(session_id: str, seq: int | None, *, runner: bool = False) -> None:
    """Drop ``seq``'s expectation (a send that failed, a turn that ended before the gate) and,
    for its ``runner``, its place in the order. Lapsed expectations are swept on the way."""
    order = _PRIVATE_RUNS.get(session_id)
    if order is None:
        return
    now = time.monotonic()
    order["expected"] = {s: due for s, due in order["expected"].items() if s != seq and due > now}
    if runner:
        order["arrived"].pop(seq, None)
        if order["active"] == seq:
            order["active"] = None
    if order["active"] is None and not order["arrived"] and not order["expected"]:
        _PRIVATE_RUNS.pop(session_id, None)


def _private_run_is_live(session_id: str, seq: int) -> bool:
    """True while a runner in THIS process owns ``seq``: arrived, or still expected to."""
    order = _PRIVATE_RUNS.get(session_id) or {"arrived": {}, "expected": {}}
    return seq in order["arrived"] or order["expected"].get(seq, 0) > time.monotonic()


async def _enter_private_run(session_id: str, ref: str, store, context) -> int | None:
    """Wait for this private turn's place in the session's queue order; return its ``seq``.

    Called BEFORE the thread lock. Returns once no other private execution of the session is
    active (so the previous one has settled its durable segment, on every exit path) and no
    older accepted private turn is still to run:

    - an older turn whose runner has arrived goes first, however long it takes;
    - an older turn the route accepted but whose loopback is still in flight is waited for,
      bounded by ``_PRIVATE_ARRIVAL_WAIT``;
    - an older QUEUED turn with no runner in this process (its send was refused, or an earlier
      claim was) is dispatched through the private path first, exactly as restart recovery
      would, so a later steer never runs ahead of it and it is not stranded until a restart.

    A turn the recovery dispatched already owns the durable segment, so it waits only for the
    active execution. ``None`` (no gating) for a legacy input with no pending turn. The caller
    MUST pair a non-None result with ``_forget_private_run(..., runner=True)``."""
    from a2a_impl import segment_schedule as ss

    turns = await ss.pending_turns(store, session_id, context)
    turn = next((t for t in turns if t.get("input_ref") == ref), None)
    if turn is None:
        return None
    seq = int(turn["seq"])
    order = _private_runs(session_id)
    order["expected"].pop(seq, None)
    order["arrived"][seq] = ref
    deadline = time.monotonic() + _PRIVATE_ARRIVAL_WAIT
    drained = False
    try:
        while True:
            now = time.monotonic()
            recovered = ref in _RECOVERED_PRIVATE_TURNS
            blocked = order["active"] is not None
            if not blocked and not recovered:
                blocked = (
                    any(s < seq for s in order["arrived"])
                    or any(s < seq and due > now for s, due in order["expected"].items())
                    # A turn the recovery (or the drain below) dispatched holds the segment.
                    or any(sid == session_id and (r in order["arrived"].values() or now < deadline)
                           for r, sid in _RECOVERED_PRIVATE_TURNS.items())
                )
            if blocked:
                drained = False
                await asyncio.sleep(0.05)
                continue
            if drained or recovered:
                order["active"] = seq  # no await since the checks above
                return seq
            drained = True  # re-check the in-memory order once more after the awaits below
            head = await ss.next_dispatch(store, session_id, context)
            if head and int(head["seq"]) < seq:
                try:
                    if await _dispatch_recovered_private_turn(session_id, store, context):
                        deadline = time.monotonic() + _PRIVATE_ARRIVAL_WAIT
                except Exception:  # noqa: BLE001 — ambiguous delivery: reserved; the claim decides
                    log.warning("[private] an older queued private turn for %s could not be started first",
                                session_id, exc_info=True)
    except BaseException:
        _forget_private_run(session_id, seq, runner=True)
        raise


async def _close_consumed_private_turn(session_id: str, ref: str, store, context) -> None:
    """Close a private turn that ended WITHOUT claiming the runner (a pre-turn command or the
    ACP runtime answered it, or its binding was refused): it must not stay queued and be
    dispatched a second time after a restart or by a later steer."""
    from a2a_impl import segment_schedule as ss

    if ref in _RECOVERED_PRIVATE_TURNS:  # recovery claimed it before sending: release that claim
        await _settle_recovered_private_turn(ref, store, context)
        return
    for turn in await ss.pending_turns(store, session_id, context, states=(ss.STATE_QUEUED,)):
        if turn.get("input_ref") == ref:
            await ss.set_turn_state(store, session_id, turn["seq"], ss.STATE_TERMINAL, context)
            _forget_private_run(session_id, int(turn["seq"]))


async def _claim_private_pending_turn(session_id, ref, store, context) -> bool:
    """Claim durable acceptance only after acquiring the original thread's runner lock.

    Queue order and one-at-a-time execution are settled before this by ``_enter_private_run``."""
    from a2a_impl import segment_schedule as ss

    turns = await ss.pending_turns(store, session_id, context)
    turn = next((t for t in turns if t.get("input_ref") == ref), None)
    if turn is None:  # legacy private inputs predate the live queue writer
        return True
    seg = await ss.read_segment(store, session_id, context)
    if ref in _RECOVERED_PRIVATE_TURNS and seg.get("seq") == turn["seq"]:
        return True  # recovery already claimed this execution before sending
    if seg["state"] == ss.STATE_PARKED:
        generation = await ss.resume_segment(
            store, session_id, generation=seg["generation"],
            interrupt_id=turn.get("interrupt_id", ""), context=context,
        )
        if generation is None:
            return False
        return await ss.try_fold(store, session_id, generation=generation,
                                 audience=ss.AUDIENCE_PRIVATE, seq=turn["seq"], context=context) is not None
    return await ss.claim_segment(store, session_id, audience=ss.AUDIENCE_PRIVATE,
                                  seq=turn["seq"], context=context) is not None


async def _finish_private_pending_turn(ref, store, context, *, parked=False):
    """Persist the live runner's completion or interrupt before publishing its frame."""
    from a2a_impl import private_intake
    from a2a_impl import segment_schedule as ss

    record = await store.get_record(private_intake.ref_task_id(ref), context)
    if record is None:
        return
    sid = record.task.context_id
    turns = await ss.pending_turns(store, sid, context)
    turn = next((t for t in turns if t.get("input_ref") == ref), None)
    seg = await ss.read_segment(store, sid, context)
    if turn is None or turn.get("segment_seq", turn["seq"]) != seg.get("seq"):
        return
    if parked:
        interrupt = await _pending_interrupt({"configurable": {"thread_id": turn["checkpoint"]}})
        await ss.park_segment(store, sid, generation=seg["generation"],
                              interrupt_id=str(interrupt[0] or "") if interrupt else "", context=context)
    elif seg["state"] == ss.STATE_RUNNING and ref not in _RECOVERED_PRIVATE_TURNS:
        await ss.complete_segment(store, sid, generation=seg["generation"], context=context)


async def _fold_private_reply_frames(frames, ref: str, store, context):
    """Stream a private turn's ``frames`` through, folding its reply into the partition record.

    When the turn ends with a ``done`` frame (ADR 0131 P1b.2), re-save the private record with
    that reply filled in (``private_intake.record_private_reply``): the console can then recover
    the reply, and the record's ``replied`` marker stops a retried steer — even one re-sent
    after a restart, once the in-memory start guard is gone — from starting a SECOND turn for
    the same input. A turn that re-parks (no ``done``) folds nothing, so its resume still runs.
    The fold runs BEFORE the ``done`` frame is handed on: the A2A executor finalizes the task
    and closes this generator at that frame, so nothing after the ``yield`` would ever run.
    Best-effort: a failed fold is logged and never breaks the turn; the inner stream is closed
    on this generator's own close so its cleanup never waits for GC (#3877)."""
    from a2a_impl import private_intake

    async with contextlib.aclosing(frames) as _frames:
        async for frame in _frames:
            if isinstance(frame, tuple) and len(frame) == 2 and frame[0] == "done":
                payload = frame[1]
                reply = payload if isinstance(payload, str) else str(getattr(payload, "text", "") or "")
                try:
                    await private_intake.record_private_reply(store, ref, reply, context)
                except Exception:  # noqa: BLE001 — recovery convenience, never breaks the turn it describes
                    log.warning("[private] could not fold a private turn's reply into its record", exc_info=True)
                # Recovery owns dispatch of its durable followers; live turns already
                # have loopback tasks waiting on the thread lock.
                await _settle_recovered_private_turn(ref, store, context)
            if private_steering_enabled() and isinstance(frame, tuple) and frame[0] in ("done", "input_required"):
                try:
                    await _finish_private_pending_turn(ref, store, context, parked=frame[0] == "input_required")
                except Exception:
                    log.warning("[private] could not settle durable private turn", exc_info=True)
            yield frame


async def _checkpoint_exists(thread_id: str) -> bool:
    """True when the checkpointer holds a checkpoint for ``thread_id``. Raises when unreadable."""
    snapshot = await STATE.graph.aget_state({"configurable": {"thread_id": thread_id}})
    return bool(getattr(snapshot, "created_at", None))


def _private_binding_failure(session_id: str, turn: dict, metadata: dict | None) -> str:
    """Why a durable private ``turn`` may NOT run on the thread the runtime resolves now, or "".

    The turn was bound to ``turn["checkpoint"]`` at acceptance. The thread is re-resolved from
    the persisted resolver inputs with the CURRENT resolver, strictly: a resolver that raises,
    or one that is gone or changed so the thread differs, is a failure — the ordinary resolver
    would silently answer the default ``a2a:<session>`` thread and the private text would run
    there. A turn with no recorded binding (a writer that predates it) has nothing to verify."""
    from graph import thread_ids as _thread_ids

    bound = str(turn.get("checkpoint") or "")
    if not bound:
        return ""
    try:
        now = _thread_ids.resolve_thread_id_strict(metadata or None, session_id)
    except Exception:  # noqa: BLE001 — a failing resolver must not fall back to the default thread
        return "its thread-id resolver raised"
    return "" if now == bound else "its thread no longer resolves to the bound checkpoint"


async def _private_stream_binding_failure(session_id: str, ref: str, tid: str, store, context) -> str:
    """The live runner's own check (defense in depth): "" when the private turn carrying
    ``ref`` may run on ``tid``, else the reason. No durable turn (a legacy input) passes."""
    from a2a_impl import segment_schedule as ss
    from graph import thread_ids as _thread_ids

    turn = next((t for t in await ss.pending_turns(store, session_id, context) if t.get("input_ref") == ref), None)
    if turn is None or not turn.get("checkpoint"):
        return ""
    reason = _private_binding_failure(session_id, turn, _thread_ids.resolver_metadata(session_id))
    return reason or ("" if tid == turn["checkpoint"] else "its thread no longer resolves to the bound checkpoint")


def _resolve_turn_thread_id(request_metadata: dict | None, session_id: str) -> str:
    """Resolve this turn's checkpointer ``thread_id`` and persist its resolver inputs (#571).

    A private steer / parked resume (ADR 0131 P1b.2) carries only its opaque reference plus the
    single-use delegation — NOT the original turn's resolver inputs — so it resolves the SAME
    thread the original turn used from the PERSISTED inputs, and leaves those inputs untouched:
    re-deriving the thread from, or overwriting the inputs with, this carriage turn's metadata
    would make the idle check and this very resume miss the original pause under a custom
    resolver, running the private answer as a fresh message over the pending interrupt. Every
    ordinary turn resolves from its own metadata and persists it so the newest request wins.
    The template default (``a2a:<session>``) ignores metadata, so this is inert unless a fork
    registered a resolver."""
    from graph import thread_ids as _thread_ids

    if (request_metadata or {}).get("private_input"):
        return _turn_control._resolve_thread_id(_thread_ids.resolver_metadata(session_id) or None, session_id)
    tid = _turn_control._resolve_thread_id(request_metadata, session_id)
    _thread_ids.remember_resolver_metadata(session_id, request_metadata)
    return tid


# ── steering a session with NO live turn (bd-0ad5v) ─────────────────────────────
# A console with a stale 'streaming' bubble steers a session whose turn is long over; the
# queued message then has nothing left to drain it and sits ``pending`` forever, with the
# operator unable to chat. Two closures below: the steer POST starts a FRESH turn when the
# session is idle (steer_or_start_turn), and a turn that ends terminally with undrained
# steers restarts them as one new turn (restart_undrained_steers, fired from the
# executor's ``turn_ended`` frame via server/a2a.py).


async def _start_steer_turn(
    session_id: str,
    text: str,
    msg_id: str | None,
    *,
    images: list[tuple[str, str]] | None = None,
    incognito: bool = False,
    settings: dict | None = None,
    private_ref: str | None = None,
    delegation: str | None = None,
    hitl_resume: bool = False,
    raise_transport: bool = False,
) -> str:
    """Run a steer as an ordinary operator turn; return its A2A task id ("" on failure).

    Goes over the loopback A2A endpoint — the SAME path a console send takes (so the
    turn is interactive, parks on HITL normally, and the console can attach to its task)
    — with ``returnImmediately`` so the task id comes back while the turn runs detached
    (the scheduler's fire pattern). ``msg_id`` rides as the A2A ``messageId``: the message
    ledger (#4975) then joins any concurrent duplicate to this task, and the task history
    carries the id the console's bubbles reconcile on. ``settings`` are the sender's
    per-message turn settings (``model`` / ``reasoning_effort`` / ``bypass_permissions``)
    — stamped onto the message metadata exactly where a console send puts them, so the
    fresh turn runs with the tab's chosen settings rather than the configured defaults.

    ``raise_transport`` re-raises a transport error instead of answering ``""``, for the one
    caller (the restart recovery's durable dispatch) that must tell a PROVEN refusal — an HTTP
    or JSON-RPC error, which still answers ``""`` — from an ambiguous delivery."""
    import uuid

    import httpx

    from a2a_impl.auth import self_invocation_headers
    from a2a_impl.wire import task_id_from_response

    port = getattr(STATE, "active_port", None)
    if not port:
        log.warning("[steer] no active port — cannot start a turn for session %s", session_id)
        return ""
    mid = str(msg_id or "").strip() or uuid.uuid4().hex
    if private_ref:
        # A private steer carries ONLY the opaque reference + the single-use delegation —
        # never the private text, never images (ADR 0131 P1b.2). The trusted runner redeems
        # the delegation and resolves the reference (server.chat._resolve_private_turn_input).
        parts: list[dict] = [{"text": private_ref}]
    else:
        parts = [{"text": text}] if text else []
        # Image attachments ride as parts exactly as a console send's do; the turn layer
        # bridges/gates them itself (_vision_human_message), so nothing is pre-bridged here.
        parts += [{"url": uri, "mediaType": mt} for mt, uri in images or []]
    message: dict[str, Any] = {
        "role": "ROLE_USER",
        "parts": parts,
        "messageId": mid,
        "contextId": session_id,
    }
    # The same per-message metadata keys a console send stamps (apps/web/src/lib/api/
    # chat.ts): server/chat.py reads model/reasoning_effort off the request metadata and
    # tools/fs_tools.py reads bypass_permissions. Only truthy values ride — a normal send
    # omits the keys it doesn't set too.
    meta: dict[str, Any] = {}
    for key in ("model", "reasoning_effort"):
        value = str((settings or {}).get(key) or "").strip()
        if value:
            meta[key] = value
    if (settings or {}).get("bypass_permissions"):
        meta["bypass_permissions"] = True
    if incognito:
        meta["incognito"] = True
    if private_ref and delegation:
        # The single-use delegation rides the message metadata (not an HTTP header) so the
        # trusted runner can redeem it; it carries no private content and is 30s-lived.
        from graph.fleet.delegation import DELEGATION_HEADER

        meta["private_input"] = True
        meta[DELEGATION_HEADER] = delegation
        if hitl_resume:
            # A parked session's private steer rides the guarded resume path: the parked-task
            # router points this at the original checkpoint, so it continues THAT task rather
            # than minting a fresh turn (ADR 0131 P1b.2; a2a_impl.hitl_routing).
            meta["hitl_resume"] = True
    if meta:
        message["metadata"] = meta
    body = {
        "jsonrpc": "2.0",
        "id": mid,
        "method": "SendMessage",
        "params": {"configuration": {"returnImmediately": True}, "message": message},
    }
    headers = {"Content-Type": "application/json", "A2A-Version": "1.0"}
    headers.update(self_invocation_headers())
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(f"http://127.0.0.1:{port}/a2a", headers=headers, json=body)
        if r.status_code >= 400:
            log.warning("[steer] turn start for %s failed: HTTP %d %s", session_id, r.status_code, r.text[:200])
            return ""
        payload = r.json()
        if payload.get("error"):
            log.warning("[steer] turn start for %s refused: %s", session_id, str(payload["error"])[:200])
            return ""
        return task_id_from_response(payload)
    except Exception:  # noqa: BLE001 — a transport error must not 500 the steer route
        log.exception("[steer] turn start POST failed for %s", session_id)
        if raise_transport:
            raise
        return ""


async def _session_turn_idle(session_id: str) -> bool:
    """True when nothing can fold a queued steer into a running turn for ``session_id``.

    Conservative by construction — any doubt reads as "not idle", so the message takes the
    long-standing queue path. Not idle when: a turn driver is live on the session (running
    OR queued on its thread lock — both bracket ``turn_activity``); there is no graph / no
    A2A stack to start a replacement turn on; or the thread is PARKED at a HITL interrupt
    (no live driver, but the held message folds in right after the operator's answer —
    ``_hold_if_hitl_pending``'s rule). The interrupt check runs under the thread lock so it
    can't race a turn that is just starting or parking.

    The pending-interrupt snapshot is read on the ORIGINAL turn's checkpointer thread: with a
    custom thread-id resolver (#571) keyed on request metadata, re-resolving from the idle
    call's empty metadata would pick a DIFFERENT thread and miss the live pause (ADR 0131
    P1b.2). So the resolver inputs persisted by the original turn (``graph.thread_ids``) are
    reused; the template default (``a2a:<session>``) ignores metadata, so this is inert unless
    a fork registered a resolver."""
    if _turn_activity.is_active(session_id):
        return False
    if STATE.graph is None or getattr(STATE, "a2a_task_engine", None) is None:
        return False
    from graph import thread_ids as _thread_ids

    tid = _turn_control._resolve_thread_id(_thread_ids.resolver_metadata(session_id) or None, session_id)
    config = {"configurable": {"thread_id": tid}}
    async with _turn_control._thread_lock(tid):
        if _turn_activity.is_active(session_id):
            return False  # a turn took the thread while this check queued on the lock
        try:
            return await _pending_interrupt_value(config) is None
        except Exception:  # noqa: BLE001 — unreadable checkpoint: keep the queue behavior
            log.warning("[steer] could not read session %s's pending interrupt", session_id, exc_info=True)
            return False


async def _await_started_task(session_id: str, msg_id: str) -> str:
    """Wait out an in-flight turn start for ``msg_id``; its task id, or "" if it failed.

    Bounded a little past the loopback send's own 30s timeout, so this resolves whenever
    the start itself does. A cleared mark (the start failed and the items were requeued)
    returns immediately — the caller decides afresh."""
    from graph import steering

    deadline = time.monotonic() + 35.0
    while time.monotonic() < deadline:
        task_id = steering.started_task(session_id, msg_id)
        if task_id:
            return task_id
        if not steering.starting(session_id, msg_id):
            return ""
        await asyncio.sleep(0.05)
    return ""


async def _private_steer_or_start(
    session_id: str, text: str, mid: str, *, store, context, settings: dict | None = None
) -> dict[str, Any]:
    """Private idle / parked-steer intake (ADR 0131 P1b.2; reached via the steer route, P1h.3).

    Records the steer and its dedupe key into the P1b.1 partition BEFORE any turn starts, then
    delivers it carrying ONLY the opaque reference bound to a single-use delegation, never the
    text:

    - an IDLE session starts a fresh operator turn;
    - a live or HITL-parked session rides the guarded resume path
      (``a2a_impl.hitl_routing``): a ``hitl_resume`` loopback the parked-task router points at
      the ORIGINAL checkpoint, so the private prompt never reaches a peer-readable part.
      A parked session without a human-owned private task is refused before recording.

    Idempotent: the dedupe key is consulted first (``find_private_steer``), so a retried msg_id
    — even after a restart, once the in-memory start guard is gone — reuses the one record
    rather than minting a second shell, and a steer whose turn already folded in its reply
    starts no second turn. The start is claimed SYNCHRONOUSLY (``note_starting``) before the
    partition reads/writes, so two concurrent steers of the same msg_id can't both miss the
    dedupe record and each mint a shell: the first claims it and the second joins that start
    (``starting`` / ``_await_started_task``). Fail-closed: with no partition store/context, or
    if the record cannot be read or written, nothing is sent and no ordinary SendMessage falls
    back. Private text is never queued in the in-memory steering queue."""
    from a2a.types import TaskState
    from a2a.types.a2a_pb2 import ListTasksRequest
    from fastapi import HTTPException

    from graph import steering, thread_ids

    from a2a_impl import private_intake
    from a2a_impl import segment_schedule as _ss

    if store is None or context is None:
        log.warning("[steer] private steer for %s has no partition store/context — refusing", session_id)
        return {"ok": False, "id": mid, "private": True, "pending": steering.pending(session_id)}
    started = steering.started_task(session_id, mid)
    if started:
        return {"ok": True, "id": mid, "started_turn": started, "private": True, "pending": steering.pending(session_id)}
    if steering.starting(session_id, mid):
        # A concurrent duplicate (two racing POSTs, or a retry racing the first) already claimed
        # this msg_id's start: join it rather than minting a SECOND private shell. Wait the
        # start out and answer with its task; a failed start clears the mark and decides afresh.
        joined = await _await_started_task(session_id, mid)
        if joined:
            return {"ok": True, "id": mid, "started_turn": joined, "private": True,
                    "pending": steering.pending(session_id)}
        if steering.starting(session_id, mid):
            # A slow intake can outlive the bounded join. It still owns this start.
            return {"ok": True, "id": mid, "private": True, "pending": steering.pending(session_id)}
    # Claim the start SYNCHRONOUSLY — no await since the ``starting`` check above — so a
    # concurrent duplicate observes ``starting`` and joins it, never racing the partition
    # read/write below to a second shell. Cleared on every refusal path so the mark never lingers.
    steering.note_starting(session_id, [mid])
    accepted_seq: int | None = None
    try:
        ref, replied = await private_intake.find_private_steer(
            store, session_id=session_id, msg_id=mid, context=context
        )
        if ref and not replied:
            record = await store.get_record(private_intake.ref_task_id(ref), context)
            previous = (record.private_payload or {}).get("started_task") if record else None
            if previous:
                steering.note_started(session_id, mid, previous)
                return {"ok": True, "id": mid, "started_turn": previous, "private_ref": ref,
                        "private": True, "pending": steering.pending(session_id)}
        # Restore a restarted conversation's original thread before the preflight,
        # just as record_private_steer does before storing a fresh input.
        if not replied and not thread_ids.resolver_metadata(session_id):
            await _ss.recover_undrained_segments(store, session_id, context)
        if not replied and not await _session_turn_idle(session_id) and not _turn_activity.is_active(session_id):
            # A parked checkpoint reserves this conversation. Only the human's private
            # partition can receive its private answer; ordinary operator-owned tasks
            # are also readable by fleet peers. Check BEFORE recording any private text.
            parked = await store.list_owner_scoped(
                ListTasksRequest(context_id=session_id, status=TaskState.TASK_STATE_INPUT_REQUIRED, page_size=1),
                context,
            )
            if not parked.tasks:
                raise HTTPException(
                    status_code=409,
                    detail="This conversation is waiting on a decision a private steer can't answer. Answer the decision first.",
                )
        if not ref:
            # Establish whether older unlabelled private turns exist BEFORE this
            # intake creates its own private task and scheduling records.
            from graph.private_sessions import mark as _mark_private_session

            await asyncio.to_thread(_mark_private_session, session_id)
            ref = await private_intake.record_private_steer(
                store, session_id=session_id, text=text, msg_id=mid, context=context
            )
        if not replied and private_steering_enabled():
            checkpoint = _turn_control._resolve_thread_id(thread_ids.resolver_metadata(session_id) or None, session_id)
            interrupt = await _pending_interrupt({"configurable": {"thread_id": checkpoint}})
            # Whether the bound thread has history yet: restart recovery refuses a turn whose
            # checkpoint has since vanished, but must still run a new conversation's first turn.
            try:
                existed: bool | None = await _checkpoint_exists(checkpoint)
            except Exception:  # noqa: BLE001 — unknown: recorded as nothing, which recovery reads as "existed"
                existed = None
            turn = await _ss.accept_pending_turn(
                store, session_id=session_id, audience=_ss.AUDIENCE_PRIVATE,
                principal=context.state.get("principal_kind", ""), dedupe=mid,
                checkpoint=checkpoint, interrupt_id=str(interrupt[0] or "") if interrupt else "",
                input_ref=ref, checkpoint_existed=existed, context=context,
            )
            if turn["state"] != _ss.STATE_QUEUED:
                steering.clear_starting(session_id, [mid])
                return {"ok": True, "id": mid, "private_ref": ref, "private": True,
                        "pending": steering.pending(session_id)}
            # Hold this turn's place in the queue order while its loopback is in flight.
            accepted_seq = int(turn["seq"])
            _expect_private_run(session_id, accepted_seq)
    except HTTPException:
        steering.clear_starting(session_id, [mid])
        raise
    except Exception:  # noqa: BLE001 — a failed read/write must never fall back to sending text
        steering.clear_starting(session_id, [mid])
        log.exception("[steer] could not record a private steer for %s — refusing (fail-closed)", session_id)
        return {"ok": False, "id": mid, "private": True, "pending": steering.pending(session_id)}
    if replied:
        # A retry of a steer whose turn already folded its reply into the record: the input and
        # the reply are the operator's to recover — start no second turn (durable idempotency).
        steering.clear_starting(session_id, [mid])
        return {"ok": True, "id": mid, "private_ref": ref, "private": True, "pending": steering.pending(session_id)}
    # IDLE → a fresh operator turn; non-idle (live / HITL-parked) → the guarded resume path.
    # Either way the loopback carries only the reference, so the input is delivered, never
    # silently dropped and never queued as peer-readable text.
    resume = not await _session_turn_idle(session_id)
    # Bind the delegation to the context + the opaque reference (operation). The reference
    # already names a single private record uniquely, and the runner redeems it without
    # knowing the loopback message id — so no task-id binding (which the runner couldn't match).
    token = _mint_loopback_delegation(context=session_id, operation=ref)
    task_id = await _start_steer_turn(
        session_id, "", mid, settings=settings, private_ref=ref, delegation=token, hitl_resume=resume
    )
    if task_id:
        steering.note_started(session_id, mid, task_id)
        # Keep transport retries idempotent after the process-local guard is lost.
        def remember_start(records):
            records[private_intake.ref_task_id(ref)]["started_task"] = task_id

        await store.update_scheduling_payloads(session_id, context, remember_start)
        return {"ok": True, "id": mid, "started_turn": task_id, "private_ref": ref, "private": True,
                "pending": steering.pending(session_id)}
    steering.clear_starting(session_id, [mid])
    # No runner is coming for it: later private turns must not wait on this one.
    _forget_private_run(session_id, accepted_seq)
    log.warning("[steer] a private turn could not be started for %s — refusing (fail-closed)", session_id)
    return {"ok": False, "id": mid, "private_ref": ref, "private": True, "pending": steering.pending(session_id)}


async def steer_or_start_turn(
    session_id: str,
    text: str,
    msg_id: str | None = None,
    *,
    images: list[tuple[str, str]] | None = None,
    incognito: bool = False,
    settings: dict | None = None,
    private: bool = False,
    private_store=None,
    private_context=None,
) -> dict[str, Any]:
    """The steer POST's body: queue into the running turn, or start one when idle.

    A session with a live (or HITL-parked) turn keeps the existing behavior — the message
    enters the steering queue and folds in at the next model call. With NO live turn the
    old behavior left it ``pending`` forever (nothing drains an idle session's queue, the
    bd-0ad5v stuck chat), so the message now runs as an ordinary operator turn instead and
    the reply carries ``started_turn: <task_id>`` for the console to attach to. A repeat of
    an already-started ``msg_id`` answers with the first task — one turn per message.

    ``private`` (ADR 0131 P1b.2) routes the steer through the P1b.1 partition intake
    (``_private_steer_or_start``): the text is recorded privately and the loopback carries
    only an opaque reference. Only the steer route's ``private: true`` branch sets it
    (P1h.3: flag on + a verified human operator), so the ordinary path below is unchanged."""
    import uuid

    from graph import steering

    mid = str(msg_id or "").strip() or uuid.uuid4().hex
    if private:
        return await _private_steer_or_start(
            session_id, text, mid, store=private_store, context=private_context, settings=settings
        )
    started = steering.started_task(session_id, mid)
    if started:
        return {"ok": True, "id": mid, "started_turn": started, "pending": steering.pending(session_id)}
    if steering.starting(session_id, mid):
        # A fresh turn for this very message is starting RIGHT NOW (this POST is a retry
        # racing the first, or a console re-send racing the turn-end restart). The idle
        # check below would see that new turn as busy and queue the text into it — the
        # agent reading its own turn's message a second time — so wait for the start to
        # name its task and answer with it instead.
        joined = await _await_started_task(session_id, mid)
        if joined:
            return {"ok": True, "id": mid, "started_turn": joined, "pending": steering.pending(session_id)}
        # The start failed (the items are back on the queue) — decide normally below.
    if await _session_turn_idle(session_id):
        # Marked BEFORE the loopback awaits, so a concurrent duplicate joins this start
        # (above) instead of racing it.
        steering.note_starting(session_id, [mid])
        task_id = await _start_steer_turn(
            session_id, text, mid, images=images, incognito=incognito, settings=settings
        )
        if task_id:
            steering.note_started(session_id, mid, task_id)
            return {"ok": True, "id": mid, "started_turn": task_id, "pending": steering.pending(session_id)}
        # Could not start a turn (loopback refused/unreachable): fall through to the queue
        # rather than drop operator input — the next turn folds it in, as before.
        steering.clear_starting(session_id, [mid])
        log.warning("[steer] session %s is idle but a turn could not be started — queueing", session_id)
    refs = "" if incognito else _bridge_attachment_ids(images, session_id)
    queued = steering.enqueue(
        session_id,
        text,
        msg_id=mid,
        images=images,
        refs=refs,
        vision=bool(getattr(STATE.graph_config, "model_vision", False)),
        incognito=incognito,
        settings=settings,
    )
    return {"ok": True, "id": queued, "pending": steering.pending(session_id)}


# Keeps the restart tasks alive (asyncio holds tasks weakly); each discards itself.
_STEER_RESTARTS: set[asyncio.Task] = set()


def restart_undrained_steers(session_id: str, state: str) -> "asyncio.Task | None":
    """Steers still queued when their turn ended terminally become ONE fresh turn.

    Fired from the executor's guaranteed ``turn_ended`` frame (server/a2a.py). Covers the
    race the steer POST can't: the message was accepted while the turn looked live, but the
    turn ended without another model call, so nothing will ever drain it. Only a
    ``completed``/``failed`` end restarts — ``input_required`` means the turn PARKED (held
    messages fold in after the operator's answer), and a ``canceled`` end is the operator's
    Stop, whose console flow takes its queued messages back itself (a surprise follow-up
    turn is the last thing a Stop should spawn).

    The pop and the STARTING mark happen synchronously, before any await, so a console
    reconciling at turn-end (its own stream just closed) can never catch the in-between:
    its ``GET …/steer`` read sees each popped id in the ``started`` map — ``""`` while the
    loopback send is in flight, the task id once it lands — and attaches its bubbles to
    the fresh turn instead of settling them as consumed by the turn that just ended (and
    instead of re-sending words this restart already carries)."""
    if state not in ("completed", "failed"):
        return None
    sid = str(session_id or "")
    if not sid or sid.startswith("background:"):
        return None
    from graph import steering

    if not steering.pending(sid):
        return None
    if _turn_activity.is_active(sid):
        return None  # another turn is already running/queued — it folds them in
    if STATE.graph is None or getattr(STATE, "a2a_task_engine", None) is None:
        return None
    items = steering.take_unfenced(sid)
    if not items:
        return None
    item_ids = [str(i.get("id") or "") for i in items if i.get("id")]
    steering.note_starting(sid, item_ids)  # same frame as the pop — see the docstring

    def _requeue() -> None:
        steering.clear_starting(sid, item_ids)
        # take_unfenced logged the ids as drained (the restart turn reads them like a
        # fold); with the items back on the queue that log would call each of them both
        # pending AND read, and a console settles the bubble while the message sits
        # queued. Un-say it: nothing has read them.
        steering.forget_drained(sid, item_ids)
        for i in items:
            steering.enqueue(
                sid,
                i.get("text", ""),
                msg_id=i.get("id"),
                fence=i.get("fence"),
                images=i.get("images"),
                refs=i.get("refs", ""),
                vision=bool(i.get("vision")),
                incognito=bool(i.get("incognito")),
                settings=i.get("settings"),
            )

    async def _restart() -> None:
        text = "\n\n".join(i.get("text", "") for i in items if i.get("text"))
        images = [img for i in items for img in (i.get("images") or [])] or None
        mid = str(items[0].get("id") or "") or None
        # One fresh turn carries every item, so it runs under ONE set of per-message
        # settings: merged in queue order, newest write per key wins — the sender's most
        # recent tab state at the time each message was steered (they are uniform in
        # practice: one tab, one turn window).
        settings: dict = {}
        for i in items:
            carried = i.get("settings")
            if isinstance(carried, dict):
                settings.update({k: v for k, v in carried.items() if v})
        task_id = await _start_steer_turn(
            sid,
            text,
            mid,
            images=images,
            incognito=any(i.get("incognito") for i in items),
            settings=settings or None,
        )
        if task_id:
            # EVERY restarted id maps to the turn, not just the lead one riding as the
            # A2A messageId: each id is a console bubble that must find its way there.
            for iid in item_ids:
                steering.note_started(sid, iid, task_id)
            log.info("[steer] restarted %d undrained steer(s) for session %s as turn %s", len(items), sid, task_id)
            return
        # Never lose operator input: back on the queue (original order) for the next turn.
        _requeue()
        log.warning("[steer] could not restart %d undrained steer(s) for session %s — left queued", len(items), sid)

    try:
        task = asyncio.get_running_loop().create_task(_restart())
    except RuntimeError:  # no loop (a sync caller outside the server): leave them queued
        _requeue()
        return None
    _STEER_RESTARTS.add(task)
    task.add_done_callback(_STEER_RESTARTS.discard)
    return task


async def recover_durable_steers(session_id: str, *, store=None, context=None) -> dict | None:
    """Reload the durable audience queue BEFORE a runner is claimed (ADR 0131 P1c, dormant).

    The in-memory ``restart_undrained_steers`` above only sees the queue of the process that
    is still alive; a real process restart loses it. The durable recovery reopens the partition
    (``a2a_impl.segment_schedule``) and reloads the queue, audience and acceptance order from the
    task records, classifying a crash-interrupted ``running`` turn as suspended (never
    re-dispatched — its tool effects cannot be replayed) and a parked segment as still reserved.
    A private turn keeps its opaque ``input_ref``, so it resumes through the private path and
    never falls back to a public input.

    Fail-closed: with no partition store/context there is nothing durable to recover, so it
    returns None rather than guessing — exactly as the private intake refuses without a store.
    Called at server start by ``recover_private_pending_turns`` (P1h.4, flag on)."""
    if not session_id or store is None or context is None:
        return None
    from a2a_impl import segment_schedule

    try:
        return await segment_schedule.recover_undrained_segments(store, session_id, context)
    except Exception:  # noqa: BLE001 — an unreadable partition leaves a recoverable private error
        log.warning("[steer] durable segment recovery for %s failed — left for reconciliation", session_id,
                    exc_info=True)
        return None


# ── restart recovery of private pending turns (ADR 0131 P1h.4) ───────────────────
# With ``private_steering.enabled`` on, server start reloads every session that still has a
# non-terminal pending turn in the private partition BEFORE the scheduler (or anything else)
# claims a runner, then sends the queued private ones through the private path. Flag off: no
# store is built and nothing is read. The principal kind the recovery reads the partition
# under: the instance's own operator credential (what ``auth.is_human_operator`` accepts).
# reference → session of each private turn this process's recovery dispatched: its ``done``
# fold releases the durable runner (``_settle_recovered_private_turn``).
_RECOVERED_PRIVATE_TURNS: dict[str, str] = {}


async def _settle_recovered_private_turn(ref: str, store, context) -> None:
    """Release the durable runner and dispatch its next queued private turn.

    Called on ``done`` and when a claimed execution exits, including failure or cancellation.
    Parked turns stay reserved. A hard process crash cannot run cleanup, so restart still
    reports that execution suspended. Best-effort: a failed release leaves it reserved too."""
    session_id = _RECOVERED_PRIVATE_TURNS.pop(ref, None)
    if session_id is None:
        return
    from a2a_impl import segment_schedule as _ss

    try:
        seg = await _ss.read_segment(store, session_id, context)
        running = await _ss.pending_turns(store, session_id, context, states=(_ss.STATE_RUNNING,))
        if any(t["seq"] == seg.get("seq") and t.get("input_ref") == ref for t in running):
            if await _ss.complete_segment(store, session_id, generation=int(seg["generation"]), context=context):
                # SendMessage returns immediately; the next execution waits for this
                # turn's stream to close through the existing session serialization.
                await _dispatch_recovered_private_turn(session_id, store, context)
    except Exception:  # noqa: BLE001 — never breaks the turn it describes
        log.warning("[steer] could not advance the recovered private segment for %s", session_id, exc_info=True)


async def _dispatch_recovered_private_turn(session_id: str, store, context) -> str | None:
    """Send ``session_id``'s head queued PRIVATE turn through the private path; its task id.

    The loopback carries only the turn's opaque ``input_ref`` bound to a fresh single-use
    delegation — exactly what the steer route sends — so the text is resolved inside the
    trusted runner and never becomes a public part. Nothing is sent, and the turn goes back
    to the queue untouched, when the head is not private, its record is gone, or the turn
    cannot be started (a PROVEN refusal). An ambiguous delivery raises and leaves the runner
    reserved for reconciliation, never retried. A turn whose record already holds a reply ran
    before the crash: it is closed without a second run, and the next queued turn is tried.

    A turn that can no longer run on the checkpoint it was bound to at acceptance FAILS CLOSED:
    its resolver is gone, changed or raising, or the checkpoint itself has been deleted (unless
    the turn was accepted on a thread that had none yet). It is never started — not on a fresh
    thread, not on the default one — it is closed terminal with its private record kept, the
    runner is released, and the next queued turn is tried."""
    import httpx

    from a2a_impl import private_intake
    from a2a_impl import segment_schedule as _ss
    from graph import thread_ids

    while True:
        replied: list[str] = []
        refused: list[int] = []

        async def send(turn: dict):
            ref = str(turn.get("input_ref") or "")
            if turn.get("audience") != _ss.AUDIENCE_PRIVATE or not private_intake.is_private_ref(ref):
                return None
            try:
                record = await store.get_record(private_intake.ref_task_id(ref), context)
                payload = getattr(record, "private_payload", None)
                if not isinstance(payload, dict) or "input" not in payload:
                    log.warning("[steer] recovered private turn for %s has no input record — left queued", session_id)
                    return None
                if payload.get("reply") is not None:
                    replied.append(ref)
                    return ""
                metadata = turn.get("resolver_metadata")
                reason = _private_binding_failure(
                    session_id, turn, metadata if isinstance(metadata, dict) else thread_ids.resolver_metadata(session_id)
                )
                # No ``checkpoint_existed`` (a legacy turn) reads as "existed": fail closed.
                if not reason and turn.get("checkpoint") and turn.get("checkpoint_existed", True) is not False:
                    if not await _checkpoint_exists(turn["checkpoint"]):
                        reason = "its bound checkpoint is gone"
                if reason:
                    # Names the session and the reason only — never the private text.
                    log.warning("[steer] recovered private turn for %s failed closed, not run: %s", session_id, reason)
                    refused.append(int(turn["seq"]))
                    return ""
                resume = not await _session_turn_idle(session_id)
                token = _mint_loopback_delegation(context=session_id, operation=ref)
            except Exception:  # noqa: BLE001 — nothing was sent: a proven refusal, back on the queue
                log.warning("[steer] could not prepare a recovered private turn for %s", session_id, exc_info=True)
                return None
            _RECOVERED_PRIVATE_TURNS[ref] = session_id
            try:
                task_id = await _start_steer_turn(
                    session_id, "", str(turn.get("dedupe") or "") or None,
                    private_ref=ref, delegation=token, hitl_resume=resume, raise_transport=True,
                )
            except httpx.ConnectError:  # never connected, so never delivered
                task_id = ""
            if not task_id:
                _RECOVERED_PRIVATE_TURNS.pop(ref, None)
                return None
            return task_id

        head = await _ss.next_dispatch(store, session_id, context)
        if not head or head.get("audience") != _ss.AUDIENCE_PRIVATE:
            return None
        if _private_run_is_live(session_id, int(head["seq"])):
            return None  # a runner in this process already carries it: never send it twice
        task_id = await _ss.dispatch_pending_turn(store, session_id, context, send)
        if not replied and not refused:
            return task_id or None
        for seq in refused:  # terminal first: whatever the release below does, it never runs
            await _ss.set_turn_state(store, session_id, seq, _ss.STATE_TERMINAL, context)
        seg = await _ss.read_segment(store, session_id, context)
        if not await _ss.complete_segment(store, session_id, generation=int(seg["generation"]), context=context):
            return None


async def recover_private_pending_turns() -> dict | None:
    """Server-start recovery of private pending turns (ADR 0131 P1h.4).

    Runs once, after the A2A task engine is ready and before the scheduler starts. With
    ``private_steering.enabled`` off it returns at once: no partition store is built, nothing
    is read or written, and startup is exactly what it was. With it on, every session holding
    a non-terminal pending turn is reloaded through ``recover_durable_steers``:

    - a turn the crash left ``running`` is reported suspended and never sent again;
    - a parked segment stays reserved for its matching guarded resume;
    - otherwise a queued private head is sent through the private path. That send is a
      loopback POST the server only answers once startup has finished, so it runs as a
      detached task, created here so it is issued ahead of the scheduler's own fires.

    Returns ``{"recovered": {session: view}, "dispatch": task | None}``, or None when there
    was nothing to do. Any failure is logged and leaves the records untouched; nothing here
    raises, so it can never block startup."""
    if not private_steering_enabled():
        return None
    from a2a.server.context import ServerCallContext

    from a2a_impl import segment_schedule as _ss
    from graph.fleet.delegation import DELEGATED_PRINCIPAL_KIND

    try:
        store = _private_partition_store()
        if store is None:
            return None
        context = ServerCallContext(state={"principal_kind": DELEGATED_PRINCIPAL_KIND})
        sessions = await _ss.sessions_with_pending_turns(store, context)
    except Exception:  # noqa: BLE001 — an unreadable partition must not stop the server starting
        log.warning("[steer] private pending-turn recovery could not read the partition — skipped", exc_info=True)
        return None
    recovered: dict[str, dict] = {}
    ready: list[str] = []
    for sid in sessions:
        view = await recover_durable_steers(sid, store=store, context=context)
        if view is None:
            continue
        recovered[sid] = view
        if view["reserved"] or view["suspended"] or view["parked"]:
            log.warning(
                "[steer] session %s after restart: %d suspended and %d parked turn(s) left reserved, not re-run",
                sid, len(view["suspended"]), len(view["parked"]),
            )
        elif view["queued"] and view["queued"][0].get("audience") == _ss.AUDIENCE_PRIVATE:
            ready.append(sid)
    if not recovered:
        return None

    async def _dispatch() -> None:
        for sid in ready:
            try:
                task_id = await _dispatch_recovered_private_turn(sid, store, context)
            except Exception:  # noqa: BLE001 — ambiguous delivery: left reserved, the next session still runs
                log.warning("[steer] recovered private turn for %s left reserved for reconciliation", sid,
                            exc_info=True)
                continue
            if task_id:
                log.info("[steer] restarted a queued private turn for session %s as turn %s", sid, task_id)

    task = None
    if ready:
        task = asyncio.get_running_loop().create_task(_dispatch())
        _STEER_RESTARTS.add(task)
        task.add_done_callback(_STEER_RESTARTS.discard)
    return {"recovered": recovered, "dispatch": task}


# The streaming event loop (``_run_turn_stream``) and its lead-speaker filter moved to
# server/turn_stream.py (#3874) and are re-exported at the top of this module.


# Slash-command parsing + execution moved to server/chat_commands.py — it was the one
# concern in this module that isn't the turn loop. Re-imported (not just referenced) so
# `server.<symbol>` keeps resolving through the ADR 0023 re-export block in
# server/__init__.py, which the test suite imports from (tests/test_skill_slash.py).
from server.chat_commands import (  # noqa: E402,F401 — re-export; see above
    _parse_skill_command,
    _parse_slash_command,
    _parse_subagent_command,
    _parse_workflow_command,
    _parse_workflow_inputs,
    _run_parsed_subagent,
    _run_parsed_workflow,
    _skill_directive,
)

# The lifecycle-command check and the plugin chat-command dispatch (this module's old uses
# of the shared ``graph.slash_commands`` resolver) moved with the pre-turn dispatch to
# server/chat_dispatch.py (#3861).
# ``_SLASH_TOKEN_RE`` / ``_unknown_slash_command_reply`` moved to server/chat_dispatch.py (#3861).


# The @-delegate room exchange (``_at_delegate_exchange`` and its parse/note helpers)
# moved to server/chat_rooms.py (#3838) and is re-exported at the top of this module.


# The per-thread lock registry (``_THREAD_LOCKS`` / ``_thread_lock``) moved to
# server/turn_control.py (#3847).


# Origin classification, session attendance and the server-turn control plane moved to
# server/turn_control.py (#3847).


def _awaiting_self_resume(session_id: str) -> bool:
    """Async handoff (ADR 0079): True when the agent has queued a trigger that will resume THIS
    session later — an active watch whose reaction fires here, or a pending scheduled/wait job
    targeting this context. The goal drive loop PAUSES (leaves the goal active, ends the turn)
    when one exists instead of spinning its continuation loop to the iteration cap; the trigger's
    eventual fire re-enters the session and — the goal still being active — resumes the drive.
    The one-shot that fired THIS turn is not a future resume (``_is_spent_firing_job``): it is
    deleted as soon as the turn returns, so pausing on it strands the goal.
    Best-effort: any read failure just means "not awaiting" (fall through to the normal loop)."""
    if not session_id:
        return False
    try:
        wc = STATE.watch_controller
        if wc is not None and any(
            getattr(w, "status", "") == "active" and getattr(w, "run_session", "") == session_id
            for w in wc.list_watches()
        ):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        sched = STATE.scheduler
        if sched is not None and any(
            getattr(j, "context_id", None) == session_id and not _is_spent_firing_job(j) for j in sched.list_jobs()
        ):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _is_spent_firing_job(job) -> bool:
    """Is ``job`` the one-shot that started the turn now running, and so about to be deleted?

    The scheduler deletes a fired one-shot only after the turn it started returns, so during
    that turn it is still listed. A goal session woken by its own ``wait:<session>`` or
    ``watch-<id>`` job used to read that row as a queued resume, pause the drive, and then
    lose the row: nothing ever resumed the goal. Matched on the turn's ``scheduler_job_id``
    (the same ``_is_firing_now`` check the ``<working_state>`` FIRING NOW tag uses), plus:

    - a cron job rolls forward when it is claimed, so it WILL fire here again: still pending;
    - a ``wait`` in this turn re-adds the SAME ``wait:<session>`` id with a future fire time
      (#2751). That row is a new resume, not the one being fired, so a ``next_fire`` still in
      the future counts as pending. An unreadable ``next_fire`` counts as pending too."""
    from datetime import UTC, datetime

    from graph.projection import _is_firing_now
    from scheduler.interface import is_cron, parse_iso_to_utc

    if not _is_firing_now(job) or is_cron(getattr(job, "schedule", "") or ""):
        return False
    try:
        return parse_iso_to_utc(job.next_fire) <= datetime.now(UTC)
    except (TypeError, ValueError):
        return False


# The HITL hold (``_hold_if_hitl_pending``) moved to server/turn_control.py (#3847).


def _metadata_fence(request_metadata: dict | None) -> list | None:
    """The per-turn tool fence a streaming request carries (``subagent_fence`` metadata —
    a detached background job, #1639, or a relayed peer turn, #2972), else ``None``."""
    fence = (request_metadata or {}).get("subagent_fence") or None
    if fence is not None and not isinstance(fence, (list, tuple)):
        return None
    return fence


async def _run_native_turn(
    message,
    session_id,
    config,
    *,
    request_metadata=None,
    resume=False,
    images=None,
    overflow_retry=False,
    fence=None,
    model_notice="",
):
    """One native LangGraph turn (the non-ACP path): run the graph, the dropped-turn
    kicker retry, and goal-mode continuations, then yield the terminal done frame. Extracted from _chat_langgraph_stream so the A2A handler can hold a per-thread
    lock around the whole turn without a deep in-line reindent. ``overflow_retry`` marks
    a recovery re-run (overflow or stream drop), whose prompt is never goal-kicked-off (#3891 F1).
    ``fence`` (the overflow retry's) replaces the request metadata's fence: the retry
    keeps the fence the failed pass narrowed to (``_turn_stream._carried_fence``)."""
    from graph.decisions import decision_turn_mark
    from graph.goals.goal_turn import goal_turn

    # Keep the original reminder boundary across retries and continuations (#5678 7b).
    _reminder_mark = decision_turn_mark()

    # Per-tab model + reasoning-effort override (the console puts the tab's chosen model +
    # the /effort level in the A2A request metadata). Threaded into every turn this stream
    # runs — initial, kicker, goal continuation. Unset → the configured default.
    _model = ((request_metadata or {}).get("model") or "").strip()
    _effort = ((request_metadata or {}).get("reasoning_effort") or "").strip() or None
    # Incognito thread (ADR 0069 D3b): the console/A2A caller sets metadata
    # `incognito: true` per message — no session persistence, no memory injection.
    _incognito = bool((request_metadata or {}).get("incognito"))
    # Detached background runs of a registry subagent carry the resolved tool
    # allowlist in the fire metadata (#1639) — stamped onto the turn's state below.
    _fence = _metadata_fence(request_metadata) if fence is None else fence
    # The fence every later pass of this turn runs under: the turn's own, narrowed by any
    # fenced message a pass folds in (steering, #2972) — refreshed from the checkpoint
    # before each goal continuation (``_carried_fence``), as the non-streaming driver does.
    # When a goal is already active, the whole turn is goal-driven (suppress cross-session
    # prior_sessions on the initial turn + kicker, matching the continuation turns).
    _goal_state = _goal_loop.active_goal(session_id)
    goal_active = _goal_state is not None
    # The metadata's model is already the turn's EFFECTIVE pick — the request's own, or
    # the goal's inherited one (``_goal_loop.resolve_turn_model``, run by the caller).
    _model = _model or None
    # A goal-driven turn also runs under the fence of the turn that SET the goal.
    _turn_fence = {"fence": _goal_loop.goal_fenced(_goal_state, _fence)}
    # Kickoff injection (#1910) — shared with the non-streaming driver (server/goal_loop.py).
    message = _goal_loop.kickoff_message(_goal_state, message, resume=resume, overflow_retry=overflow_retry)

    # An autonomous turn (no operator watching, or goal-driven — #1911) must never deadlock
    # on a HITL pause: the shared unattended policy (server/goal_loop.py, ADR 0124 D5) approves
    # an allow-tier action, and refuses any other pause with the no-operator notice and runs
    # another pass, up to a cap, then gives up. ONE policy (and budget) for the whole turn:
    # the initial pass and every goal continuation.
    _auto = _goal_loop.UnattendedPolicy(_goal_loop.is_autonomous_turn(request_metadata, goal_active=goal_active))

    async def _drive_passes(pass_message, pass_config, *, resume_value, pass_images, out: dict):
        """Run one graph turn on ``pass_config`` to completion — a pass, then another for
        each interrupt the policy auto-answers — yielding its live frames. Leaves in ``out``:
        ``raw`` (the turn's raw text), ``paused`` (it parked at an interrupt for a human)
        and ``last_tool_out``. The initial turn and each goal continuation both run here, so
        an interrupt inside a continuation gets the same handling as one in the initial
        turn (#3891 F4) — it used to leak a stray ``input_required`` frame mid-drive."""
        # Text streamed by passes that ended at an auto-answered (or given-up) interrupt:
        # those passes yield `input_required` instead of `__raw__`, so without this their
        # text reached the live stream but never the terminal `done` (#3873). Built from the
        # forwarded `text` frames, which are exactly the pass's accumulated raw text — so
        # `done` stays the SAME string the live stream carried.
        _carried = ""
        while True:
            _autoanswer_pending = False
            _answered_payload = None
            _autonomous_giveup = False
            _pass_text = ""
            # aclosing (#3877): a bare `async for` leaves the inner generator unclosed when
            # this one is closed early — its cleanup would run at GC, not before aclose() returns.
            # `_auto.scoped` marks the pass unattended for the approval policy's tool-call
            # middleware (ADR 0124 D5); it does nothing on an attended turn.
            async with contextlib.aclosing(
                _auto.scoped(_turn_stream._run_turn_stream(
                    pass_message,
                    session_id,
                    pass_config,
                    resume_value=resume_value,
                    images=pass_images,
                    model=_model,
                    reasoning_effort=_effort,
                    incognito=_incognito,
                    # Every pass stamps the turn's fence — a continuation too. A
                    # fresh-context goal runs on a new thread with no checkpointed state to
                    # inherit, so the fence is stamped on every pass explicitly, as the
                    # non-streaming driver stamps ``_state_extra`` on its own; ``[]`` on an
                    # unfenced turn, so no pass inherits a fence the thread held before.
                    subagent_fence=_turn_fence["fence"],
                    operator_chat_turn=_turn_control.operator_chat_turn((request_metadata or {}).get("origin", "")),
                ))
            ) as _turn_frames:
                async for kind, payload in _turn_frames:
                    if kind == "__raw__":
                        out["raw"] = (_carried + _pass_text) if _carried else payload
                    elif kind == "text" and _carried:
                        # A resumed pass's text opens a new paragraph after the carried text,
                        # as a new model call's text does within one pass (turn_stream) — on
                        # the live delta itself, so the stream and `done` stay one string.
                        if not _pass_text and _carried.strip():
                            payload = _turn_stream._paragraph_break(_carried, payload) + payload
                        _pass_text += payload
                        yield (kind, payload)
                    elif kind == "input_required" and _turn_control.is_decision_interrupt(payload):
                        # A decision pause (#4725): the unattended policy's ask tier — or a
                        # request_decision paused before #5678 slice 10 (the tool no longer
                        # pauses) — stops at a choice the agent may not make on its own. This
                        # parks even on an AUTONOMOUS turn — the one
                        # exception to the auto-answer below — and the server records it durably
                        # (the record outlives the input-required TTL and surfaces in the operator
                        # inbox; an attended turn parks the same way and writes the same record).
                        payload = await _turn_control.decision_pause_payload(session_id, payload, pass_config)
                        yield (kind, payload)
                        out["paused"] = True
                    elif kind == "input_required":
                        _verdict = _auto.on_interrupt(payload)
                        if _verdict == _goal_loop.PARK:
                            # Operator/a2a turn: surface it and park the turn; the A2A runner sets
                            # the task input-required and the caller resumes via message/send on the
                            # same taskId. (A human — local or at the remote a2a caller — can answer.)
                            yield (kind, payload)
                            out["paused"] = True
                        elif _verdict in (_goal_loop.ANSWER, _goal_loop.ALLOW):
                            # No human can answer. ALLOW: the unattended policy (ADR 0124 D5)
                            # put this action in the allow tier, so the resume approves it.
                            # ANSWER: a pause the policy does not allow is refused with the
                            # no-operator notice, so the turn completes rather than parking an
                            # (un-sweepable) input-required task. The graph is checkpointed at
                            # the interrupt; the resume below feeds the value to the paused tool.
                            _autoanswer_pending = True
                            _answered_payload = payload
                        else:
                            # Still asking after the auto-answer budget is spent: an autonomous turn
                            # must NEVER park, so give up on the pause and force the turn to a
                            # terminal state. The stray interrupt is cleared after the loop.
                            _autonomous_giveup = True
                    else:
                        if kind == "text":
                            _pass_text += payload
                        if kind == "tool_end" and isinstance(payload, dict) and payload.get("output"):
                            out["last_tool_out"] = _operator_tool_reply(payload.get("name"), str(payload["output"]))
                        yield (kind, payload)
            if _autoanswer_pending or _autonomous_giveup:
                # This pass ended at an interrupt, not `__raw__`: keep its text for `done`.
                _carried += _pass_text
            if _autonomous_giveup and _carried:
                out["raw"] = _carried
            if _autoanswer_pending:
                # Resume past the interrupt with the policy's answer (an approval for an
                # allow-tier action, else the no-operator notice) and run another pass;
                # images belong only to the first (fresh) pass, so drop them on resume. The
                # turn stream keys the resume by interrupt id (_resume_payload).
                resume_value = _auto.answer(_answered_payload)
                pass_images = None
                continue
            if _autonomous_giveup:
                # Discard the un-answered interrupt so the checkpoint isn't left dangling, then
                # fall through to the normal completion path (extract_output → done).
                await _auto.give_up(pass_config)
            break

    # One graph turn (model tokens accumulated silently; A2A consumers get progress from
    # tool_start/tool_end). Final text is extracted once via extract_output().
    turn: dict = {"raw": "", "paused": False, "last_tool_out": ""}
    with goal_turn(goal_active) as _goal_pass:
        async with contextlib.aclosing(
            _drive_passes(message, config, resume_value=(message if resume else None), pass_images=images, out=turn)
        ) as _frames:
            async for frame in _frames:
                yield frame

    # A paused turn produced no final answer — don't run the dropped-scratch kicker or
    # goal verification; the task is parked.
    if turn["paused"]:
        return

    final_text = extract_output(turn["raw"])

    # Never end the stream on a silent empty answer (a native-reasoning model that emitted
    # only reasoning, or an otherwise empty turn): surface the last tool result or a
    # placeholder, matching the non-streaming path's _last_tool_text-or-placeholder. Applied
    # BEFORE the goal drive, as the non-streaming driver does (#3891 F5): the verifier
    # judges the answer the caller gets — it used to see "" here — and the terminal goal
    # note is appended after evaluation, so an empty turn under a goal no longer ends as a
    # bare note with the fallback skipped (the note made the text non-empty).
    if not final_text:
        last_tool_out = turn["last_tool_out"]
        final_text = (
            wait_turn_reply(last_tool_out)
            or schedule_turn_reply(last_tool_out)
            or last_tool_out
            or "_(The agent ended the turn without a textual reply.)_"
        )

    # Goal mode (shared drive, server/goal_loop.py): verify the outcome after the agent
    # stops; while not met, run the continuation it asks for. The 🎯 `goal_status` frames
    # (a typed status line, never a tool_start — #4012) are this surface's; the terminal
    # note lands on final_text so the A2A terminal artifact carries it (the status frames
    # are transient and can coalesce).
    drive = _goal_loop.GoalDrive(session_id, config, final_text)
    drive.notice = model_notice  # the goal's model fell back to the default (#3957)
    drive.last_pass = _goal_pass  # a round-capped pass pauses the drive (#3957)
    _last_config = config
    async with contextlib.aclosing(drive.steps()) as _goal_steps:
        async for step in _goal_steps:
            if isinstance(step, _goal_loop.GoalNote):
                yield ("goal_status", {"text": f"🎯 {step.note}"})
                continue
            # Keep any narrowing the previous pass folded in (narrowest wins).
            # ...and a continuation always drives the (possibly just-set) goal: its fence too.
            _turn_fence["fence"] = _goal_loop.goal_fenced(
                _goal_loop.active_goal(session_id),
                await _turn_stream._carried_fence(_last_config, _turn_fence["fence"]),
            )
            _last_config = step.config
            cont: dict = {"raw": "", "paused": False, "last_tool_out": ""}
            with goal_turn() as step.goal_pass:
                async with contextlib.aclosing(
                    _drive_passes(step.message, step.config, resume_value=None, pass_images=None, out=cont)
                ) as _cont_frames:
                    async for frame in _cont_frames:
                        yield frame
            if cont["paused"]:
                # An attended turn's continuation asked the operator (#3891 F4): the drive
                # stops here and the turn parks on that ask — no further verify/continue,
                # no `done` — exactly as an ask in the initial turn parks it.
                return
            step.text = extract_output(cont["raw"])
    if _last_config is config and drive.text == final_text:  # no goal judged or continued this turn
        await _raise_if_cut_off(config)
    final_text = drive.text

    # The once-per-decision reminder (#5678 7b): a first operator turn that leaves an open
    # no-pause decision unanswered ends with one fixed line, streamed live and in `done`.
    _reminder = _turn_stream.decision_reminder(
        config, _reminder_mark, request_metadata=request_metadata,
        answering=bool(resume or overflow_retry), autonomous=_auto.autonomous,
    )
    if _reminder:
        yield ("text", "\n\n" + _reminder if final_text.strip() else _reminder)
        final_text = _turn_stream.with_decision_reminder(final_text, _reminder)

    yield ("done", final_text)


# The idle beacon (``_ACTIVE_TURNS`` / ``active_turns`` / ``seconds_since_last_turn``) moved to
# server/turn_control.py (#3847).


# ``_lifecycle_command_reply`` moved to server/chat_dispatch.py (#3861).


def _note_agent_active(session_id: str) -> None:
    """Emit the ``agent.active`` lifecycle event (ADR 0074) when the agent goes idle →
    active — the FIRST turn since boot, or the first turn after an idle gap (debounced by
    ``graph.lifecycle.should_emit_active`` so a busy session doesn't broadcast every turn).

    Fire-and-forget on the running loop; best-effort so it can never break a turn.
    ``STATE.last_activity_ts`` is updated every turn regardless of whether we emit."""
    from graph.lifecycle import fire, should_emit_active

    now = time.time()
    last = STATE.last_activity_ts
    STATE.last_activity_ts = now
    emit, idle_seconds, previous_state = should_emit_active(now, last)
    if not emit:
        return
    payload = {
        "ts": now,
        "session_id": session_id,
        "idle_seconds": idle_seconds,
        "previous_state": previous_state,
    }
    try:
        asyncio.create_task(fire("agent_active", payload))
    except Exception:  # noqa: BLE001 — a lifecycle emit must never break a turn
        log.debug("[lifecycle] agent.active emit failed", exc_info=True)


async def _chat_langgraph_stream(
    message: str,
    session_id: str,
    *,
    caller_trace: dict | None = None,
    resume: bool = False,
    request_metadata: dict | None = None,
    images: list[tuple[str, str]] | None = None,
):
    """Idle-beacon wrapper (#1720): mark a turn in flight for the whole generator
    lifetime — including early ``aclose()`` and errors — then delegate. Keeps the
    public name/signature so every caller (A2A executor, console) is unchanged."""
    if refusal := _turn_control.autonomous_admission_error((request_metadata or {}).get("origin"), session_id):
        # "refused", not "error": the executor ends the task CANCELED, so a scheduled
        # fire refused by the pause records no failure and never backs its job off.
        yield ("refused", refusal)
        return
    _turn_control.expire_redo_on_message(session_id, (request_metadata or {}).get("origin"), resume=resume)
    _turn_control._turn_started(session_id)
    # ADR 0074 — idle→active lifecycle event (debounced). Emitted inside the triggering
    # turn's fence scope: a configured prompt reaction is a turn the event enqueues, so it
    # records that fence (the reaction task copies this context) and a fenced turn can't
    # wake an unfenced one (graph/fence_scope).
    with fence_scope(_metadata_fence(request_metadata)):
        _note_agent_active(session_id)
    try:
        # aclosing (#3870): a bare `async for` does not close the impl when the consumer
        # closes THIS generator early, so the impl's `finally` (thread-lock release, trace
        # flush) would wait for the loop's async-generator finalizer (GC).
        async with contextlib.aclosing(
            _chat_langgraph_stream_impl(
                message,
                session_id,
                caller_trace=caller_trace,
                resume=resume,
                request_metadata=request_metadata,
                images=images,
            )
        ) as _impl:
            async for _ev in _impl:
                _trace_terminal_output(_ev)
                yield _ev
    finally:
        _turn_control._turn_ended(session_id)


def _trace_terminal_output(ev: tuple) -> None:
    """Write a terminal frame onto the turn's Langfuse trace as its output.

    The model middleware records the answer only from a final tool-call-free reply, and
    most ways a turn can end never produce one: an ``@delegate`` exchange or a slash
    command skips the graph entirely, a turn parked on ``ask_human`` or an approval ends
    on the tool call that asked, and an error ends it with no reply. Each left a trace
    with input and no output. The terminal frame is what the caller actually received,
    so it is the output on every path. This runs while the impl generator is suspended
    inside its ``trace_session`` scope (a generator runs in its consumer's context), so
    the session span is still current here.
    """
    try:
        kind, payload = ev[0], ev[1]
    except (TypeError, IndexError):
        return
    if kind == "done":
        text = payload if isinstance(payload, str) else str(getattr(payload, "text", "") or "")
        # The caller got nothing (a turn that parked on `wait`, or ended on a tool call):
        # say so, rather than leave the trace looking like its output was lost.
        text = text or "(the turn ended without reply text)"
    elif kind == "input_required" and isinstance(payload, dict):
        text = str(payload.get("question") or payload.get("title") or "")
        text = f"[input required] {text}".rstrip()
    elif kind == "error":
        text = f"[error] {payload}"
    else:
        return
    _set_trace_output(text)


def _set_trace_output(text: str) -> None:
    """Record ``text`` as the active turn's trace output: redacted, then capped."""
    if not text:
        return
    from observability import tracing

    try:
        # Redact the WHOLE text, then cap: a secret cut in half no longer matches its
        # pattern, and an exact-match secret (a manager-sourced PEM key, say) can be longer
        # than any fixed headroom. Once per turn, so the full pass is affordable.
        tracing.set_session_output(_redact(text)[: tracing.MAX_IO_CHARS])
    except Exception:  # noqa: BLE001 — tracing never alters the turn
        log.debug("[tracing] turn output not recorded", exc_info=True)


# ── Shared pre-turn dispatch + failure handling (#3805) ─────────────────────
# Both turn drivers — the streaming ``_chat_langgraph_stream_impl`` (A2A / console)
# and the non-streaming ``_chat_langgraph_impl`` (server/turn_sync.py; ``chat()``: OpenAI-compat /v1,
# /api/chat, plugin surfaces) — used to carry their own copy of this chain and of
# the error handling. The copies drifted: the non-streaming one never learned
# `/subagent` or the context-overflow compact-and-retry. ONE chain now, and one
# failure classifier; each driver only decides how to SHAPE what it yields.


# ``_PreTurn`` / ``_pre_turn_dispatch`` / ``_short_circuit_reply`` (and ``_FENCED_ACP_REFUSAL``)
# moved to server/chat_dispatch.py (#3861) and are re-exported at the top of this module.


# The retry prompt + status line for the context-overflow recovery (#2783, ADR 0101 D4).
_OVERFLOW_RETRY_PROMPT = (
    "(The previous request overflowed the context window and the earlier "
    "history was compacted to a summary. Continue exactly where you left off.)"
)
_OVERFLOW_NOTICE = (
    "🧹 The request overflowed the model's context window — older history was force-compacted; retrying once."
)
_STREAM_DROP_RETRY_PROMPT = (
    "(The previous model reply was cut off mid-stream. Your completed tool calls "
    "are saved in this thread. Continue exactly where you left off; do not repeat finished work.)"
)
_STREAM_DROP_NOTICE = "⚠️ The model stream dropped mid-reply; resuming from the last checkpoint (once)."
# A drained provider stream is reported by CAUSE, not guessed (#4959). The old single
# "possibly rate-limited" line was wrong on this path: a real 429 is already classified
# above by ``rate_limit_details``, so this branch never sees one. A silence/idle stall
# (``model.request_timeout`` lapsed) and a transport-level connection drop are different
# failures, and neither mentions rate limiting.
_STREAM_DROP_MSG = "The connection to the model provider dropped mid-reply. Please retry."


def _stall_msg(window: str) -> str:
    """The stall message, optionally naming the idle ``window`` (e.g. ``" for 120s"``)."""
    return (
        f"The model stopped sending output{window} and the request was stopped "
        "(model.request_timeout). Please retry."
    )


# The no-number stall message — the importable constant tests assert against; the numbered
# variant is built by :func:`_stream_stall_message` when the exception text carries the window.
_STREAM_STALL_MSG = _stall_msg("")

# ``StreamStallTimeout`` (graph.llm) reads "… produced no output for 120s while …"; pull the
# window out so the user-facing message can name it. A plain ``_STALL_ERRORS`` instance (the
# provider client's own stall guard) may not carry it, so the number is best-effort.
_STALL_SECONDS_RE = re.compile(r"produced no output for (\d+)s")


class ReplyCutOff(RuntimeError):
    """The turn's last reply hit the output limit before it said anything (#6134)."""


_CUT_OFF_MSG = (
    "The model reached its output limit before it gave an answer, so this turn did not finish. "
    "Ask for a smaller step, or raise the output limit in the model settings."
)


async def _raise_if_cut_off(config: dict) -> None:
    """Fail a turn whose last reply was cut at the output limit with no text and no tool call.

    Without this the turn ended as completed, with an earlier tool's raw output as its answer.
    A cut reply that did say something is left alone: a short answer under a small limit is
    still an answer.
    """
    from graph.middleware.completion_guard import CAP_FINISH_REASONS, finish_reason
    from langchain_core.messages import AIMessage

    try:
        messages = (await STATE.graph.aget_state(config)).values.get("messages") or []
    except Exception:  # noqa: BLE001 — no readable checkpoint: nothing to judge
        return
    last = messages[-1] if messages else None
    if not isinstance(last, AIMessage) or last.tool_calls or finish_reason(last) not in CAP_FINISH_REASONS:
        return
    if not extract_output(last.text).strip():
        raise ReplyCutOff(_CUT_OFF_MSG)


def _is_provider_stream_drop(exc: BaseException) -> bool:
    """The provider dropped the stream and the per-call reconnects
    (graph.llm._astream) were exhausted, or content had already streamed — a clean
    terminal outcome, not a code bug (#1728). The specific cause (idle stall vs
    connection drop) is decided by :func:`_is_stream_stall` (#4959)."""
    from graph.llm import RETRYABLE_STREAM_ERRORS

    return isinstance(exc, RETRYABLE_STREAM_ERRORS)


def _is_stream_stall(exc: BaseException) -> bool:
    """A provider-stream failure that is specifically an idle/silence stall — our
    :class:`graph.llm.StreamStallTimeout`, or the provider client's own stall guard
    (``graph.llm._STALL_ERRORS``) — rather than a transport-level connection drop
    (#4959). Mirrors the split in ``graph.llm._guarded_reconnecting_stream``."""
    from graph.llm import _STALL_ERRORS, StreamStallTimeout

    return isinstance(exc, StreamStallTimeout) or bool(_STALL_ERRORS and isinstance(exc, _STALL_ERRORS))


def _stream_stall_message(exc: BaseException) -> str:
    """The stall message for a :func:`_is_stream_stall` failure, naming the
    ``model.request_timeout`` window when the exception text carries it (#4959, #3699),
    otherwise :data:`_STREAM_STALL_MSG` (no number). Never mentions rate limiting."""
    m = _STALL_SECONDS_RE.search(str(exc))
    return _stall_msg(f" for {m.group(1)}s" if m else "")


async def _overflow_compacted(exc: BaseException, thread_id: str | None, session_id: str) -> bool:
    """True when ``exc`` is a context-window overflow from a NATIVE turn on
    ``thread_id`` and a forced compaction actually shrank that thread — i.e. the
    caller should retry the turn once (#2783, ADR 0101 D4).

    Before this, nothing caught the overflow class: the raw error surfaced,
    ModelFallback re-sent the same oversized prompt elsewhere, and the next turn hit
    the same wall. ``thread_id`` is None when the failure came from before the native
    turn (a pre-turn short-circuit, or the ACP runtime) — compacting there would
    rewrite a thread the failing request never used, so nothing is retried. The
    turn's lock has already unwound, so the compact and the retry re-acquire it.
    """
    if thread_id is None or _is_provider_stream_drop(exc):
        return False
    from graph.llm import is_context_overflow_error

    return bool(is_context_overflow_error(exc)) and await _force_compact_for_overflow(thread_id, session_id)


async def _force_compact_for_overflow(thread_id: str, session_id: str) -> bool:
    """Emergency thread shrink after a context-window overflow (#2783, ADR 0101 D4).

    Runs ``compact_thread`` in safety-valve mode (``force=True`` — archive
    best-effort, stub summary on summarizer failure; see compaction_op) under
    the per-thread lock. Returns whether the thread actually shrank — a refusal
    (e.g. the thread is already tiny, so overflow must have another cause)
    means retrying would hit the same wall, and the caller surfaces the
    original error instead.
    """
    if STATE.graph is None or STATE.checkpointer is None:
        return False
    try:
        from graph.compaction_op import compact_thread

        async with _turn_control._thread_lock(thread_id):
            result = await compact_thread(
                STATE.graph,
                STATE.checkpointer,
                STATE.knowledge_store,
                STATE.graph_config,
                thread_id,
                session_id,
                force=True,
                # Tighter than the configured keep: the window is ALREADY blown, so
                # the retry needs real headroom, not a gentle trim.
                keep_recent=min(10, int(getattr(STATE.graph_config, "compaction_keep_messages", 20) or 20)),
            )
        # `too_short` is a benign no-op (refused=False, removed=0) — but for THIS
        # caller a thread that didn't shrink means the retry hits the same wall,
        # so recovery requires actual removal, not merely non-refusal.
        ok = not result.get("refused") and int(result.get("removed") or 0) > 0
        if ok:
            log.warning(
                "[a2a-stream] overflow recovery compacted thread %s: removed %s message(s), archived=%s",
                thread_id,
                result.get("removed"),
                result.get("archived"),
            )
            try:
                from observability import metrics

                metrics.record_overflow_recovery()
            except Exception:  # noqa: BLE001 — telemetry must never break recovery
                pass
        else:
            log.warning(
                "[a2a-stream] overflow recovery could not shrink thread %s (%s) — surfacing the original error",
                thread_id,
                result.get("reason"),
            )
        return ok
    except Exception:  # noqa: BLE001 — recovery must never mask the original error
        log.exception("[a2a-stream] overflow recovery itself failed for thread %s", thread_id)
        return False


def _operator_caller() -> bool:
    """True when the request was authenticated at the OPERATOR tier (ADR 0066) — the
    console, ``/api/chat``. A federation-tier peer, and an unclassified (in-process)
    caller, are not."""
    try:
        from observability import tracing

        return tracing.current_trust_tier() == "operator"
    except Exception:  # noqa: BLE001
        return False


async def _fail_turn(exc: BaseException, session_id: str, *, tag: str, thread_id: str | None = None) -> str:
    """Log, record (#2593) and describe a failed turn — ONE classifier for both drivers,
    so the two surfaces leave the SAME transcript and the same log shape. Returns the
    user-facing message (the streaming driver's ``error`` payload; the non-streaming
    driver wraps it as ``**Error:** …``).

    ``thread_id`` is the thread the turn ran on, as the driver resolved it — the record
    must land THERE, not on a re-resolution without the turn's request metadata (#3871)."""
    pick_failure = _model_pick_failure(exc)
    if pick_failure is not None:
        # The turn's model pick could not be used (#3957; the middleware logged the cause).
        # Callers get the short message; the fix-it hint ("Run `codex login`", "Sign in
        # again") goes to the operator's transcript always, and to the live reply only for
        # an operator-tier caller (the console, /api/chat) — never a federation peer.
        msg = str(pick_failure)
        hint = getattr(pick_failure, "hint", "") or ""
        await record_failed_turn(session_id, f"**Error:** {msg} {hint}".rstrip(), thread_id=thread_id)
        return f"{msg} {hint}".rstrip() if hint and _operator_caller() else msg
    rate_limit = _upstream_errors.rate_limit_details(exc)
    if rate_limit:
        msg = rate_limit["message"]
    elif _is_provider_stream_drop(exc):
        # Name the real cause (#4959): an idle stall (model.request_timeout lapsed) vs a
        # transport connection drop. NOT a rate limit — a real 429 was classified above.
        stalled = _is_stream_stall(exc)
        msg = _stream_stall_message(exc) if stalled else _STREAM_DROP_MSG
        log.warning(
            "[%s] model stream %s for session=%s (%s: %s) — failing the turn cleanly",
            tag,
            "stalled" if stalled else "dropped",
            session_id,
            type(exc).__name__,
            exc,
        )
    elif isinstance(exc, ReplyCutOff):
        msg = str(exc)
        log.warning("[%s] the last reply hit the output limit with no answer (session=%s) — failing the turn", tag, session_id)
    else:
        log.error("[%s] unhandled exception for session=%s: %s", tag, session_id, exc, exc_info=exc)
        msg = str(exc)
        await record_failed_turn(session_id, f"**Error:** {msg}", thread_id=thread_id)
        # Raw exception text can carry a provider's error body or a keyed URL: the
        # operator sees it whole, any other caller (/v1, a federation peer) redacted.
        return msg if _operator_caller() else safe_error_text(msg)
    await record_failed_turn(session_id, f"**Error:** {msg}", thread_id=thread_id)
    return msg


async def _chat_langgraph_stream_impl(
    message: str,
    session_id: str,
    *,
    caller_trace: dict | None = None,
    resume: bool = False,
    request_metadata: dict | None = None,
    images: list[tuple[str, str]] | None = None,
):
    """Async generator — yields (event_type, payload) tuples from the
    LangGraph run. Consumed by ``executor.ProtoAgentExecutor`` to
    drive the SDK task lifecycle + SSE streaming.

    Event contract (matches what the A2A handler expects):

    - ``tool_start`` / ``tool_end`` — status frames w/ tool name + preview
    - ``usage`` — per-LLM-call token usage for the cost-v1 DataPart
    - ``done`` — terminal; payload is the final user-facing text
    - ``error`` — terminal; payload is the error string

    ``caller_trace`` is the ``a2a.trace`` metadata from the incoming
    A2A message. When present, Langfuse stamps ``caller_trace_id`` +
    ``caller_span_id`` so operators can cross-reference this trace to
    the dispatching agent's trace in the same project.

    ``request_metadata`` is the merged A2A request metadata; it's handed to
    the pluggable ``thread_id`` resolver (#571) so a fork can scope memory off
    it (e.g. per-project working memory) without editing this file.
    """
    from observability import tracing

    from graph.middleware.request_context import request_metadata_scope
    from graph.subagent_model import inherited_pick_scope, turn_model_scope

    from graph.config_io import soul_revision

    # Incognito (ADR 0069 D3b): the trace keeps its structure, usage and cost, but no
    # content — not the preview, the input, or any generation's messages.
    _trace_incognito = bool((request_metadata or {}).get("incognito"))
    trace_meta: dict = {"soul_rev": soul_revision()}
    if not _trace_incognito:
        trace_meta["message_preview"] = _redact(message[:100])
    if caller_trace:
        if caller_trace.get("traceId"):
            trace_meta["caller_trace_id"] = caller_trace["traceId"]
        if caller_trace.get("spanId"):
            trace_meta["caller_span_id"] = caller_trace["spanId"]

    if STATE.graph is None:
        auth_err = getattr(STATE, "graph_auth_error", None)
        if auth_err:
            # Signed-out (#2458), not setup-pending — say so instead of pointing at a
            # wizard the user already finished.
            yield ("error", auth_err.get("message") or "provider disconnected — reconnect from the console")
        else:
            from graph.config_io import is_setup_complete

            if is_setup_complete():
                # Explore mode (#4566): setup is done, just no model — point at Settings ▸
                # Model, not at a wizard the user already finished.
                yield ("error", "no model connected — connect one in Settings ▸ Model to enable chat")
            else:
                yield ("error", "setup required — finish the setup wizard before calling A2A endpoints")
        return

    # ADR 0131 P1b.2 (dormant): a private steer arrives MARKED (``private_input`` metadata) as
    # an opaque reference plus a single-use delegation in the request metadata. Resolve it to
    # the private text ONLY here, inside this trusted runner, before any turn work — fail-closed,
    # never running the reference as a literal message and never falling back to an ordinary
    # send. Gated on the marker so an ordinary turn whose text merely begins with the prefix is
    # untouched (no live route produces a private reference). The reference + the resolved
    # store/context are kept so the turn's reply folds back into the SAME record (below).
    _private_ref = ""
    _private_store = None
    _private_ctx = None
    if (request_metadata or {}).get("private_input") and message.startswith(_PRIVATE_INPUT_PREFIX):
        _ok, _resolved, _private_store, _private_ctx = await _resolve_private_turn_input(
            message, session_id, request_metadata
        )
        if not _ok:
            yield ("error", _PRIVATE_UNAVAILABLE)
            return
        _private_ref = message
        message = _resolved
        # From here this conversation's checkpoint holds private text: the shared derived
        # memory writers (session card, gist, harvest) skip it from now on, and a compaction
        # archive keeps only its ordinary turns.
        from graph.private_sessions import mark as _mark_private_session

        await asyncio.to_thread(_mark_private_session, session_id)

    # The turn's EFFECTIVE model pick (#3957): the request's own, else an active goal's —
    # test-built, falling back to the default with a notice when it can't be. Everything
    # below reads it from the metadata: the lead graph's stamp, the pre-turn chain's
    # `/<workflow>` / `/<subagent>` runs, and `turn_model_scope` (sdk.run_subagent).
    _req_model = str((request_metadata or {}).get("model") or "").strip()
    _eff_model, _model_notice = await _goal_loop.resolve_turn_model(session_id, _req_model)
    if _eff_model != _req_model:
        request_metadata = {**(request_metadata or {}), "model": _eff_model}
    async with (
        tracing.trace_session(
            session_id=session_id,
            name="a2a-stream",
            metadata=trace_meta,
            input=_redact(message),
            incognito=_trace_incognito,
        ),
        # Approval authority comes from the credential the auth middleware classified, not
        # from anything in the metadata: a federation caller can neither skip the
        # run_command gate (`bypass_permissions`) nor answer an approval card.
        request_metadata_scope(request_metadata, may_approve=_turn_control.turn_caller_may_approve()),
        # The turn's model override for the paths outside the lead graph's state — a
        # `/<workflow>` step, a plugin tool's `sdk.run_subagent` / `spawn_background` (#3955).
        turn_model_scope((request_metadata or {}).get("model")),
        # An INHERITED pick (the goal's, not this request's) falls back to the default if
        # its provider rejects it mid-turn, instead of failing every re-drive (#3957).
        inherited_pick_scope(_eff_model if _eff_model != _req_model else ""),
        # A privately-steered turn (fresh or a guarded resume) may only call local read
        # tools: its private values must not leave through a tool call.
        _private_segment_tool_scope(bool(_private_ref)),
    ):
        # Set only once the NATIVE turn is about to run: recovery in the handler below
        # retries that thread, and must not fire for a failure
        # from the pre-turn chain or the ACP runtime (which never used it).
        _tid: str | None = None
        _private_claimed = False
        _private_consumed = False  # answered before the runner (pre-turn command / ACP)
        _private_seq: int | None = None  # this turn's place in the in-process private order
        try:
            # The pre-turn dispatch chain (@-mention, /goal, /lifecycle, plugin command,
            # workflow, subagent, skill, unknown /command, ACP switch) is SHARED with
            # the non-streaming driver (#3805) — see _pre_turn_dispatch. Its frames
            # (work cards, room replies, the terminal `done`) stream straight through.
            # A FENCED turn skips every short-circuit and is refused on an ACP runtime,
            # as on the non-streaming driver (#3812). The one ACP exception is this
            # process's own detached background job (#1639), proven by the single-use
            # token its fire minted (background/fire_auth.py) — redeemed here for EVERY
            # turn that carries one, so a token is dead once its turn has started.
            _fence = _metadata_fence(request_metadata)
            from background import fire_auth

            _own_background_fire = fire_auth.redeem(request_metadata, session_id)
            pre = _chat_dispatch._PreTurn(
                message,
                fenced=bool(_fence),
                fence=list(_fence or []),
                acp_exempt=bool(_fence) and _own_background_fire,
            )
            async with contextlib.aclosing(
                _chat_dispatch._pre_turn_dispatch(pre, session_id, request_metadata)
            ) as _pre_frames:
                async for frame in _pre_frames:
                    # The executor closes this stream AT a terminal frame, so note it first.
                    _private_consumed = _private_consumed or (isinstance(frame, tuple) and frame[:1] == ("done",))
                    yield frame
            _private_consumed = bool(_private_consumed or pre.handled or pre.acp)
            if pre.handled:
                return
            message = pre.message

            if pre.acp:
                _acp_tid = _turn_control._resolve_thread_id(request_metadata, session_id)
                # Hold the runtime "in-flight" for the whole turn so a concurrent turn's
                # eviction can't close it mid-stream (a long ACP coding turn can outlast the
                # idle TTL); registry mutation is serialized by _ACP_LOCK. See _acp_acquire.
                rt = await _chat_acp._acp_acquire(_acp_tid)
                try:
                    # One prompt at a time per ACP session — AcpClient forbids concurrent
                    # prompts on an instance (a session is a single conversation), and the
                    # refcount above only guards eviction. Same per-thread lock the native
                    # turns hold, so compact/rewind on this thread are excluded too.
                    async with _turn_control._thread_lock(_acp_tid):
                        # aclosing: `async for` alone does not close the inner generator
                        # when THIS one is abandoned at its yield — it would be finalized
                        # later by GC, after the release below. Closing it here stops the
                        # turn first (#3837).
                        async with contextlib.aclosing(_chat_acp._acp_drive_turn(rt, message)) as _acp_frames:
                            async for frame in _acp_frames:
                                yield frame
                finally:
                    await _chat_acp._acp_release(_acp_tid)
                return

            # thread_id keys this session's history in the checkpointer (bound
            # at compile time in create_agent_graph). The prefix isolates A2A
            # sessions from the non-streaming chat in the shared MemorySaver. Derivation is
            # a pluggable seam (#571): a fork registers a resolver to scope memory
            # off request metadata (e.g. per-project) without editing this file.
            # A private steer / parked resume (ADR 0131 P1b.2) resolves the ORIGINAL turn's
            # thread from the persisted inputs — its own carriage metadata has none — and leaves
            # those inputs in place, so this resume lands on the parked interrupt rather than a
            # fresh thread; every ordinary turn resolves from, and persists, its own metadata.
            _tid = _resolve_turn_thread_id(request_metadata, session_id)
            if _private_ref and private_steering_enabled():
                # Defense in depth: a private turn runs only on the checkpoint it was bound to
                # at acceptance. A resolver that raises, or is gone or changed, would put it on
                # the default thread — refuse instead, and close the turn so it is not retried.
                _unbound = await _private_stream_binding_failure(
                    session_id, _private_ref, _tid, _private_store, _private_ctx
                )
                if _unbound:
                    log.warning("[private] private turn for %s refused, not run: %s", session_id, _unbound)
                    _private_consumed = True
                    # The executor publishes failure at this yield, before closing the
                    # generator. Settle durable acceptance now, not only in finally.
                    await _close_consumed_private_turn(session_id, _private_ref, _private_store, _private_ctx)
                    _private_consumed = False
                    yield ("error", _PRIVATE_UNAVAILABLE)
                    return
            config = {
                "configurable": {"thread_id": _tid},
                "recursion_limit": getattr(STATE.graph_config, "max_iterations", 200),
            }

            # Serialize turns on the SAME thread_id: two near-simultaneous A2A
            # message/send on one context_id would otherwise run concurrent graph turns
            # against the shared checkpointer thread → lost-update history corruption. A
            # per-thread async lock runs them one-at-a-time (mirrors the console steering
            # queue; different contexts never block each other). The turn body lives in
            # _run_native_turn so the lock wraps it without a deep in-line reindent.
            #
            # A private turn first takes its place in the session's private order (#5504): the
            # previous private execution has then settled its durable segment — which happens
            # AFTER this lock is released, on the error/closed-stream paths — and every older
            # accepted private turn has run, so the claim below is made in queue order.
            if _private_ref and private_steering_enabled():
                _private_seq = await _enter_private_run(session_id, _private_ref, _private_store, _private_ctx)
            async with (
                _turn_control._thread_lock(_tid),
                # Which task is RUNNING, not merely created (#3963): a turn queued behind
                # this lock is already a working task row, and a newer one.
                _turn_activity.holding(session_id, str((request_metadata or {}).get("a2a.task_id") or "")),
            ):
                if _private_ref and private_steering_enabled():
                    if not await _claim_private_pending_turn(session_id, _private_ref, _private_store, _private_ctx):
                        yield ("error", _PRIVATE_UNAVAILABLE)
                        return
                    _private_claimed = True
                # HITL hold (#1560): while this thread is parked at a form/question/
                # approval interrupt, a fresh operator message is HELD in the steering
                # queue (it folds in right after the form response) and the turn re-parks
                # on the same payload; the marked form answer converts to a real resume.
                # No pending interrupt ⇒ hold is None and nothing changes.
                #
                # A message continuing an input-required TASK (A2A §3.4.3) is only a
                # graph resume while the THREAD still has that interrupt pending (#3930).
                # A task orphaned by an answer that landed elsewhere (a fresh task, the
                # /api/chat fallback) is still input-required but its interrupt is gone:
                # `Command(resume=…)` on a thread with nothing pending is a silent no-op
                # in LangGraph, so the operator's text would vanish and the task complete
                # empty. Run it as the fresh message it now is instead.
                # Only a verified human operator answers a paused decision (#5678 5b): from
                # anyone else a ``decision_id`` / ``decision_resolution`` is ignored, and a
                # message naming the paused task runs as an ordinary message (held below).
                if not resume and not _private_ref:
                    typed = await _turn_control.answer_typed_decision(config, message, session_id, request_metadata)
                    if typed is not None:
                        config, message = typed
                if (decision_id := (request_metadata or {}).get("decision_id")) and (
                    _turn_control.caller_may_answer_decision()
                ):
                    # A no-pause decision (#5678 2c) has no interrupt to resume: the answer
                    # route saved its answer and started this turn to deliver it. It runs as an
                    # ordinary new turn on the record's thread, carrying the LEDGER's answer.
                    delivery = await _turn_control.claim_decision_delivery(config, decision_id, session_id)
                    if delivery is not None:
                        config, message = delivery
                        resume = False
                    else:
                        config = await _turn_control.validate_decision_resume(config, decision_id, session_id)
                        resolution = {**((request_metadata or {}).get("decision_resolution") or {}), "id": decision_id}
                        config = {**config, "configurable": {**config["configurable"], "decision_resolution": resolution}}
                if resume:
                    _pending_resume = await _pending_interrupt_value(config)
                    if _pending_resume is None:
                        log.info(
                            "[a2a-stream] session=%s: resume on a task with no pending interrupt — running it as a fresh message",
                            session_id,
                        )
                        resume = False
                    elif _turn_control.is_decision_interrupt(_pending_resume) and (
                        not _turn_control.caller_may_answer_decision()
                    ):
                        log.info(
                            "[decision] session=%s: a non-operator message named the paused task — held, decision stays pending",
                            session_id,
                        )
                        resume = False
                if not resume:
                    hold = await _turn_control._hold_if_hitl_pending(
                        message, session_id, config, request_metadata=request_metadata, fence=_fence, images=images
                    )
                    if hold is _turn_control._HITL_RESUME:
                        resume = True
                    elif hold is not None:
                        hold = await _turn_control.decision_pause_payload(session_id, hold, config)
                        if _private_ref and private_steering_enabled():
                            await _finish_private_pending_turn(_private_ref, _private_store, _private_ctx, parked=True)
                        yield ("input_required", _interrupt_payload(hold))
                        return
                if resume:
                    # The form is being answered: re-push any finished background work the
                    # hold deferred. It queues on this lock, so it lands right after this turn.
                    _turn_control.redeliver_deferred_background(session_id)
                elif _turn_control.background_delivery_is_empty(session_id, request_metadata):
                    log.info("[background] delivery into %s has nothing left to drain — ending it empty", session_id)
                    yield ("done", "")
                    return
                # ADR 0115 D6 (#3760): a live operator turn (empty origin) runs under
                # `interactive`; inbound `a2a` and the server-fired autonomous origins stay
                # `default`. The class is set for the whole native turn — both loops inside
                # _run_native_turn — so its subagent tasks inherit it.
                with _turn_control._interactive_turn_priority((request_metadata or {}).get("origin")):
                    # aclosing (#3877): close the native turn inside this generator's own
                    # close, so its cleanup (goal_turn scope, the inner event loop) runs
                    # before aclose() returns rather than at GC.
                    _native = _run_native_turn(
                        message,
                        session_id,
                        config,
                        request_metadata=request_metadata,
                        resume=resume,
                        images=images,
                        # Only when there is one: keeps the call shape the seam fakes pin.
                        **({"model_notice": _model_notice} if _model_notice else {}),
                    )
                    # A private turn folds its reply into the partition record on ``done`` (ADR
                    # 0131 P1b.2), so the console recovers it and a retried steer starts no
                    # second turn. Inert for an ordinary turn (``_private_ref`` is "").
                    if _private_ref:
                        _native = _fold_private_reply_frames(_native, _private_ref, _private_store, _private_ctx)
                    async with contextlib.aclosing(_native) as _native_frames:
                        async for frame in _native_frames:
                            yield frame

        except GeneratorExit:
            # Expected: A2A consumers break out of the SSE loop after
            # capturing the initial task event,
            # then hand off to TaskTracker for polling. Re-raise so Python
            # finalizes the generator cleanly; the OTel cross-context detach
            # noise this used to emit is silenced at the logger level in
            # tracing.py.
            raise
        except Exception as e:
            # Context overflow (#2783, ADR 0101 D4): force-compact the thread once and
            # retry a single time. A second failure falls through to the honest error
            # below, but the thread is smaller, so the NEXT turn no longer inherits the
            # wall. Same classifier as the non-streaming driver (#3805).
            if await _overflow_compacted(e, _tid, session_id):
                yield ("tool_start", _OVERFLOW_NOTICE)
                try:
                    # The retry is the same turn: it keeps the fence the failed pass ran
                    # under, narrowed by anything it folded in — never a wider one.
                    _retry_fence = await _turn_stream._carried_fence(config, _metadata_fence(request_metadata))
                    async with (
                        _turn_control._thread_lock(_tid),
                        # The retry is still this task holding the lock (#3963).
                        _turn_activity.holding(session_id, str((request_metadata or {}).get("a2a.task_id") or "")),
                    ):
                        # Same class as the initial turn (ADR 0115 D6) — the retry is the
                        # same operator/A2A turn, just after a force-compact.
                        with _turn_control._interactive_turn_priority((request_metadata or {}).get("origin")):
                            _retry = _run_native_turn(
                                _OVERFLOW_RETRY_PROMPT,
                                session_id,
                                config,
                                request_metadata=request_metadata,
                                resume=False,
                                images=None,
                                overflow_retry=True,
                                fence=_retry_fence,
                                # Only when there is one: keeps the call shape the seam fakes pin.
                                **({"model_notice": _model_notice} if _model_notice else {}),
                            )
                            if _private_ref:
                                _retry = _fold_private_reply_frames(_retry, _private_ref, _private_store, _private_ctx)
                            async with contextlib.aclosing(_retry) as _retry_frames:
                                async for frame in _retry_frames:
                                    yield frame
                    return
                except Exception as retry_exc:  # noqa: BLE001 — second failure surfaces honestly
                    log.exception("[a2a-stream] overflow retry failed for session=%s: %s", session_id, retry_exc)
                    e = retry_exc
            elif _tid is not None and _is_provider_stream_drop(e):
                # A2A collects the final result: continue from saved tool rounds once.
                # This elif excludes an overflow retry; retry failures go straight to
                # _fail_turn below, so neither recovery can trigger another retry.
                log.warning(
                    "[a2a-stream] model stream dropped for session=%s (%s: %s) — resuming once",
                    session_id,
                    type(e).__name__,
                    e,
                )
                yield ("tool_start", _STREAM_DROP_NOTICE)
                try:
                    _retry_fence = await _turn_stream._carried_fence(config, _metadata_fence(request_metadata))
                    async with (
                        _turn_control._thread_lock(_tid),
                        _turn_activity.holding(session_id, str((request_metadata or {}).get("a2a.task_id") or "")),
                    ):
                        with _turn_control._interactive_turn_priority((request_metadata or {}).get("origin")):
                            _retry = _run_native_turn(
                                _STREAM_DROP_RETRY_PROMPT,
                                session_id,
                                config,
                                request_metadata=request_metadata,
                                resume=False,
                                images=None,
                                # Recovery prompts must not get a second goal kickoff.
                                overflow_retry=True,
                                fence=_retry_fence,
                                **({"model_notice": _model_notice} if _model_notice else {}),
                            )
                            if _private_ref:
                                _retry = _fold_private_reply_frames(_retry, _private_ref, _private_store, _private_ctx)
                            async with contextlib.aclosing(_retry) as _retry_frames:
                                async for frame in _retry_frames:
                                    yield frame
                    return
                except Exception as retry_exc:  # noqa: BLE001 — second failure surfaces honestly
                    log.exception("[a2a-stream] stream-drop retry failed for session=%s: %s", session_id, retry_exc)
                    e = retry_exc
            # Same record as the non-streaming path: the two surfaces must leave the
            # SAME transcript, or an exported thread depends on which one ran (#2593).
            # Record on the thread the turn ran on (#3871): `_tid` once the native turn
            # resolved it, else the same metadata-aware resolution (pre-turn chain / ACP).
            _fail_tid = _tid or _turn_control._resolve_thread_id(request_metadata, session_id)
            yield ("error", await _fail_turn(e, session_id, tag="a2a-stream", thread_id=_fail_tid))
        finally:
            if _private_claimed:
                # Own the whole execution, including provider retries. Closing an inner
                # native stream on a retry must not release its durable reservation.
                # A parked segment remains reserved; a process crash never runs this.
                try:
                    await _finish_private_pending_turn(_private_ref, _private_store, _private_ctx)
                    await _settle_recovered_private_turn(_private_ref, _private_store, _private_ctx)
                except Exception:
                    log.warning("[private] could not settle durable private turn on exit", exc_info=True)
            elif _private_consumed and _private_ref and private_steering_enabled():
                try:
                    await _close_consumed_private_turn(session_id, _private_ref, _private_store, _private_ctx)
                except Exception:
                    log.warning("[private] could not close an answered private turn", exc_info=True)
            if _private_seq is not None:
                # Only now — the segment is settled — may the next private turn of this
                # session take the thread lock and claim.
                _forget_private_run(session_id, _private_seq, runner=True)
            tracing.flush()


# OpenAI-shaped `error.type` per upstream HTTP status. Anything unmapped — including
# 5xx and "no status at all" (a bug in our own code) — is a server_error.
# Moved to graph/upstream_errors.py so the subagent routes share it (#3991).
_ERROR_TYPE_BY_STATUS = _upstream_errors.ERROR_TYPE_BY_STATUS


# Moved to graph/upstream_errors.py so the operator API (which may not import server)
# classifies a failed subagent run the same way /v1 classifies a failed turn (#3957).
_upstream_status = _upstream_errors.upstream_status
_upstream_unreachable = _upstream_errors.upstream_unreachable


def _model_pick_failure(exc: BaseException | None) -> BaseException | None:
    """The per-turn model pick's own failure (#3957) — ``ModelOverrideError`` (an unknown
    connection) or ``ModelUnavailableError`` (a known one that could not be built right
    now) — found on ``exc`` or its explicit ``__cause__`` chain (a framework layer may
    re-raise it ``from`` the original), else ``None``."""
    from graph.middleware.model_override import ModelOverrideError, ModelUnavailableError

    seen: set[int] = set()
    while exc is not None and id(exc) not in seen and len(seen) < 16:
        if isinstance(exc, (ModelOverrideError, ModelUnavailableError)):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__
    return None


async def record_failed_turn(session_id: str, text: str, *, thread_id: str | None = None) -> bool:
    """Append a failed turn's error to its checkpointed thread. Returns True if recorded.

    A turn that raises used to leave the checkpoint holding only the user's message: the
    graph saved the human turn, the failure was returned to the caller, and nothing wrote
    it back. An export of that session read ``message_count: 1`` — the operator's
    instruction present, no answer, no record that one was even attempted — and the NEXT
    turn on the same thread had no idea the earlier one never ran, so an instruction could
    evaporate silently and only resurface hours later when the session was reused (#2593).

    Recording it makes the transcript honest and gives the following turn the context. The
    message is a normal ``AIMessage`` so history, ``/export`` and the model all see it,
    tagged in ``additional_kwargs`` so a surface that wants to render it as an error entry
    rather than an answer can tell the difference.

    Best-effort by construction: this runs ON the failure path, so it must never raise and
    mask the error it exists to describe.

    ``thread_id`` is the thread the failed turn ran on. Callers that resolved it (both
    turn drivers) must pass it: re-resolving here has no request metadata, so under a
    metadata-aware resolver (ADR 0069 D4) the record landed on a different thread
    (#3871). Omitted, it falls back to the metadata-less default resolution.
    """
    graph = STATE.graph
    if graph is None or not text.strip():
        return False
    try:
        from langchain_core.messages import AIMessage  # lazy, like every other use here

        await graph.aupdate_state(
            {"configurable": {"thread_id": thread_id or _turn_control._resolve_thread_id(None, session_id)}},
            {"messages": [AIMessage(content=text, additional_kwargs={"protoagent_turn_failed": True})]},
        )
        return True
    except Exception:  # noqa: BLE001 — never let bookkeeping bury the real failure
        log.warning("[chat] could not record the failed turn for session=%s", session_id, exc_info=True)
        return False


async def record_directive_withdrawal(session_id: str, directive, reason: str = "") -> bool:
    """Append the operator's withdrawal of a directive to its chat thread (ADR 0127 D3,
    #4861). Returns True when the note was appended or queued.

    When an operator withdraws a directive from the console or the API, nothing lands in the
    transcript today, so after a compaction the agent still reads the original approval
    verbatim — with nothing after it showing the withdrawal (ADR 0127 D3 carries every
    OPERATOR message word for word, ``graph.compaction_engine``). This writes one
    operator-originated note — ``You withdrew: "<first line>"`` plus the reason, when the
    operator gave one — so compaction keeps it next to the approval. (A ``/directives revoke``
    typed in chat already leaves the operator's own message, so that path gets no note; this
    is only for the console / API ``DELETE`` that leaves nothing behind.)

    The note is stamped :func:`sent_at_kwargs` and marked
    :data:`~graph.compaction_engine.DIRECTIVE_WITHDRAWN_KWARG` (never the injected-context,
    guard-note or ``lc_source`` tags, nor a system-prompt opening), so ``human_kind``
    classifies it OPERATOR and compaction never drops it as system text. The marker lets the
    console ledger view (#4861 part 2) render it as a quiet event row, not a chat bubble.

    Best-effort by construction: it runs AFTER the revoke already succeeded, so a failure
    here is logged and never turns a good revoke into a request error. With no graph it skips
    quietly.

    Concurrency: if a turn is live on the session we must not block the ``DELETE`` on its
    thread lock, so the note text is queued on the steering queue instead — folded in at the
    next model call. The steering frame classifies OPERATOR (``STEERING_PREFIX``) but the
    marker CANNOT ride the steering path, so a note queued this way reaches the agent yet
    carries no tag for the console to style. When idle, it is written straight to the
    checkpoint under the thread lock so it can't race a turn that is just starting — EXCEPT
    when that idle thread is parked at a HITL form/approval ``interrupt()`` (no live turn, so
    :func:`runtime.turn_activity.is_active` is False yet the checkpoint still holds an
    unanswered interrupt). Writing a fresh ``HumanMessage`` there is the "fresh input on an
    interrupted thread" LangGraph treats as *abandon the interrupt*
    (:func:`server.turn_control._hold_if_hitl_pending`): the un-answered tool_call would
    dangle, the model would see the note before the form answer, and the paused form could
    never resolve. So a pending interrupt diverts the note to the steering queue too (the
    same hold the HITL path uses for any other operator message — it folds in at the first
    model call after the form resolves, in arrival order, likewise losing the marker). The
    interrupt check is made UNDER the thread lock so it can't race a turn that is parking.
    """
    graph = STATE.graph
    if graph is None:
        return False
    try:
        from graph.compaction_engine import DIRECTIVE_WITHDRAWN_KWARG, sent_at_kwargs
        from graph.directives import withdrawal_note

        text = withdrawal_note(getattr(directive, "quote", "") or "", reason)
        if not text:
            return False
        if _turn_activity.is_active(session_id):
            # A turn is live — don't block the DELETE on its thread lock. The marker can't
            # ride the steering path; the note still reaches the agent at the next model call.
            from graph import steering

            return steering.enqueue(session_id, text) is not None
        from langchain_core.messages import HumanMessage  # lazy, like record_failed_turn

        tid = _turn_control._resolve_thread_id(None, session_id)
        config = {"configurable": {"thread_id": tid}}
        # The lock serializes with a turn that is just starting on this thread, so the
        # out-of-band append can't lost-update the turn's own history write, and the
        # pending-interrupt check below can't race a turn that is parking on a form.
        async with _turn_control._thread_lock(tid):
            if await _pending_interrupt_value(config) is not None:
                # No live turn (is_active was False), yet the thread is parked at a HITL
                # form/approval interrupt. Writing a fresh HumanMessage straight to the
                # checkpoint is the "fresh input on an interrupted thread" LangGraph treats
                # as abandoning the interrupt (_turn_control._hold_if_hitl_pending): it
                # strands the unanswered tool_call, the model sees the note before the form
                # answer, and the paused form can never resolve. Hold the note on the
                # steering queue instead — it folds in at the first model call after the
                # form resolves, in arrival order (losing the marker, as the live-turn path
                # above does). enqueue is a cheap in-memory op, safe under the lock.
                from graph import steering

                return steering.enqueue(session_id, text) is not None
            msg = HumanMessage(
                content=text,
                additional_kwargs={**sent_at_kwargs(), DIRECTIVE_WITHDRAWN_KWARG: {"id": directive.id}},
            )
            await graph.aupdate_state(config, {"messages": [msg]})
        return True
    except Exception:  # noqa: BLE001 — a bookkeeping append must never fail the revoke
        log.warning("[chat] could not record the directive withdrawal for session=%s", session_id, exc_info=True)
        return False


def turn_error(exc: BaseException | None, message: str | None = None) -> dict[str, Any]:
    """Machine-readable companion to the ``**Error:** …`` bubble a failed turn returns.

    A turn that raises is reported as assistant *content*, which is right for a chat UI
    and wrong for ``/v1/chat/completions``: that endpoint answered HTTP 200 with
    ``finish_reason: "stop"`` and an upstream 401 as the assistant's "answer", so every
    OpenAI SDK client read a hard auth failure as a successful completion (#2578).

    Carrying the failure structurally lets each surface decide. The console keeps
    rendering the bubble (it ignores the extra key, like ``usage``); ``/v1`` maps this to
    a real HTTP error. The content string is unchanged, so nothing that reads it moves.
    """
    err = {
        "message": message or str(exc or "the turn failed"),
        "type": _ERROR_TYPE_BY_STATUS.get(_upstream_status(exc), "server_error"),
        "upstream_status": _upstream_status(exc),
        # None for a failure with no exception behind it (a turn that produced no reply, #3873).
        "exception": type(exc).__name__ if exc is not None else None,
    }
    rate_limit = _upstream_errors.rate_limit_details(exc)
    if rate_limit:
        err.update(rate_limit)
        err["upstream_status"] = 429
        err["type"] = "rate_limit_error"
    pick_failure = _model_pick_failure(exc)
    if pick_failure is not None:
        from graph.middleware.model_override import ModelOverrideError

        # The turn's model pick failed to build (#3957). An unknown connection is the
        # caller's input — /v1 answers 400; a known one that could not be built right now
        # (a sign-in refresh, a network blip) is not their fault — /v1 answers 503. Either
        # way the short message is the one shown; the cause is in the server log.
        err["message"] = str(pick_failure)
        err["param"] = "model"
        if isinstance(pick_failure, ModelOverrideError):
            err["type"] = "invalid_request_error"
        else:
            err["type"] = "server_error"
            err["model_unavailable"] = True
            err["retry_after"] = int(getattr(pick_failure, "RETRY_AFTER_S", 30))
        return err
    if err["upstream_status"] is None and exc is not None and _is_provider_stream_drop(exc):
        # The provider closed the stream and the reconnects were exhausted (#1728) — a
        # failed upstream hop, so /v1 and /api/chat answer 502, not an internal 500
        # (#3973). Only present when true, like `upstream_unreachable`.
        err["upstream_stream_closed"] = True
    if err["upstream_status"] is None and _upstream_unreachable(exc):
        # The gateway never answered (connection refused / DNS / timeout) — no status to
        # carry, but still a failed upstream hop: /v1 maps it to 502, not 500 (#3946).
        # Only present when true, so the established error shape is otherwise unchanged.
        err["upstream_unreachable"] = True
    return err


@local_turns.tracked
async def _chat_langgraph(
    message: str,
    session_id: str,
    *,
    model: str | None = None,
    incognito: bool = False,
    hitl_resume: bool = False,
    images: list[tuple[str, str]] | None = None,
    tool_fence: list[str] | None = None,
    origin: str = "local",
) -> list[dict[str, Any]]:
    """Idle-beacon wrapper (#1720): mark a turn in flight for the call's lifetime,
    then delegate. Keeps the public name/signature for every caller.

    Also the telemetry seam for this driver (#3000). The non-streaming path used
    to record nothing at all — no store row, no Prometheus sample — so every turn
    from ``/v1/chat/completions``, ``/api/chat``, and the plugin ``HOST.invoke()``
    seam was invisible to the cost, latency, and success-rate surfaces that claim
    to describe the agent. The row is written HERE rather than inside the impl
    because the impl has a dozen return points; the wrapper has exactly one exit.
    """
    if refusal := _turn_control.autonomous_admission_error(origin, session_id):
        return [{"role": "assistant", "content": refusal,
                 "error": {"message": refusal, "type": "spend_cap"}}]
    _turn_control.expire_redo_on_message(session_id, origin, resume=hitl_resume)
    _turn_control._turn_started(session_id)
    with fence_scope(tool_fence):  # the triggering turn's fence — see _chat_langgraph_stream
        _note_agent_active(session_id)  # ADR 0074 — idle→active lifecycle event (debounced)
    started = time.monotonic()
    sink: dict[str, Any] = {}
    result: list[dict[str, Any]] = []
    state = "failed"
    error = ""  # why a failed turn failed, for the telemetry row (#4726)
    try:
        # ADR 0115 D6 (#3760): a console / operator turn runs under `interactive`; the OpenAI-
        # compat (`v1`) and plugin surfaces stay `default`. Scoped to the turn here (the impl
        # has a dozen return points, this wrapper has one) so the subagent tasks it spawns
        # inherit the class and it resets when the awaited turn returns.
        with _turn_control._interactive_turn_priority(origin):
            result = await _turn_sync._chat_langgraph_impl(
                message,
                session_id,
                model=model,
                incognito=incognito,
                hitl_resume=hitl_resume,
                images=images,
                tool_fence=tool_fence,
                origin=origin,
                _telemetry_sink=sink,
            )
        # The impl catches its own exceptions and reports them as an assistant
        # bubble carrying a structured `error` (server.chat.turn_error), so the
        # error key — not an exception — is what distinguishes a failed turn.
        # A turn parked at a HITL ask is neither — the impl stamps `input_required` on
        # the sink, the state the A2A surface records for the same park (#3945).
        failure = next((m["error"] for m in result if isinstance(m, dict) and m.get("error")), None)
        if failure is not None:
            state = "failed"
            error = str(failure.get("message") or "") if isinstance(failure, dict) else str(failure)
        else:
            state = sink.get("state") or "completed"
        return result
    except asyncio.CancelledError:
        state = "canceled" if local_turns.cancellation_requested() else "failed"
        if state == "failed":
            # Cancelled from outside with no stop request (a dropped client, a shutdown).
            # "cancelled" is also the cue for record_turn to prefer a stall reason (#4726).
            error = "cancelled"
        raise
    except Exception as exc:
        error = str(exc).strip() or type(exc).__name__
        raise
    finally:
        _turn_control._turn_ended(session_id)
        _turn_telemetry.record_local_turn(
            sink,
            session_id=session_id,
            origin=origin,
            state=state,
            started=started,
            error=error,
            incognito=incognito,
        )
