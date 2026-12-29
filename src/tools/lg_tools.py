"""LangChain/LangGraph tool adapters for protoAgent.

This is the integration point between the A2A handler and your agent's
business logic. Each ``@tool`` function becomes a LangGraph node that
the lead agent can invoke during a run.

The template ships with a small starter set of free, keyless tools so
a fresh clone can demonstrate real agent behaviour out of the box:

- ``current_time`` — wall-clock time in any IANA timezone
- ``calculator`` — safe numeric expression evaluation
- ``web_search`` — DuckDuckGo text search (via ``ddgs``, no API key)
- ``fetch_url`` — fetch a URL and return cleaned text

Plus the memory / knowledge / history tools (ADR 0125 D3), constructed in
``server/`` and threaded through ``get_all_tools(knowledge_store)``:

- ``memory_save``   — save a durable memory (preference / decision / rule / fact)
- ``memory_search`` — search durable memory
- ``memory_list``   — list recent memories (ends with a per-kind count)
- ``memory_forget`` — hard-delete one memory by id
- ``knowledge_ingest`` — fetch + store a URL/file into a knowledge collection
- ``knowledge_search`` — search ingested knowledge documents
- ``session_search`` — search prior session transcripts by content
- ``recall_session`` — expand one <prior_sessions> digest entry in full

Replace or extend this file with your agent's real tools and update
``get_all_tools()`` to return the full list.

Every tool that hits an external service should:

- Require explicit identifiers on every call — don't silently fall
  back to env-var defaults for something like ``repo`` / ``project``.
  (An LLM that forgets to pass ``repo`` and picks up a global default
  will fire the call at the wrong target every time.)
- Return clear error strings on failure (the LLM reads them and
  retries) rather than raising — exceptions bubble to the A2A
  handler's ``_deliver_webhook`` path and may surface as 500s.
- Log tool invocations at INFO — ``AuditMiddleware`` already stamps
  duration + success/failure, but domain-specific logs go here.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import logging
import operator as _op
from datetime import UTC, datetime
from typing import Annotated, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState

from tools.fallbacks import with_fallback
from tools.fleet_demo_tools import _build_fleet_demo_tools
from tools.goal_tools import (  # re-exported: tests / plugins / forks import them from here
    _build_abandon_goal_tool,
    _build_goal_plan_tool,
    _build_list_verifiers_tool,
    _build_set_goal_tool,
)
from tools.memory_tools import (  # re-exported: tests / plugins / forks import them from here
    _build_memory_tools,
    _memory_citation,  # noqa: F401 — re-export only (tests/test_memory_provenance.py)
)
from tools.restart_tools import build_restart_tools
from tools.scheduler_tools import (  # re-exported: tests / plugins / forks import them from here
    _build_scheduler_tools,
    _build_task_tools,
    _build_watch_tools,
    _humanize_duration,  # noqa: F401 — re-export only (forks / plugins import it from here)
)
from tools.self_edit_tools import (  # re-exported: tests / plugins / forks / operator MCP import them from here
    _CONFIG_WRITE_DENIED,  # noqa: F401 — re-export only
    _CONFIG_WRITE_DENIED_LEAVES,  # noqa: F401 — re-export only
    _SOUL_MAX_BYTES,  # noqa: F401 — re-export only
    _apply_soul_section_edit,  # noqa: F401 — re-export only (tests/test_edit_soul_tool.py)
    _build_config_editor_tool,
    _build_curation_tools,
    _build_fleet_diagnostics_tool,
    _build_skill_editor_tools,
    _build_soul_editor_tool,
    _config_write_refusal,  # noqa: F401 — re-export only
    _publish_persona_event,  # noqa: F401 — re-export only
)
from tools.session import _session_id_from  # noqa: F401 — re-exported: forks / plugins import it from here

log = logging.getLogger("protoagent.tools")


# ── current_time ─────────────────────────────────────────────────────────────


@tool
def ask_human(question: str) -> str:
    # Model-facing text is kept terse (it is sent on every model call). Maintainer notes:
    # the turn pauses as A2A ``input-required`` until the operator answers. On autonomous
    # turns (scheduled / inbox / background) the runtime auto-answers so the turn can't
    # deadlock — the docstring still steers the model away from asking there.
    """Pause and ask the human operator a free-text question; returns their answer.

    Use only for an answer you must wait on (an approval, a missing input, a choice) —
    never for narration or status. Make ``question`` self-contained. On autonomous turns
    (scheduled / inbox / background) nobody is watching: proceed on your best judgment and
    state the assumption instead. For structured fields use ``request_user_input``.
    """
    # LangGraph HITL: interrupt() checkpoints the graph at this exact point. On
    # resume (Command(resume=answer)) it returns the operator's reply. Requires a
    # checkpointer (bound at compile) — which protoAgent always has.
    from langgraph.types import interrupt

    answer = interrupt({"question": question})
    return answer if isinstance(answer, str) else str(answer)


@tool
def request_user_input(title: str, steps: list[dict], description: str = "") -> str:
    # Maintainer notes (kept out of the model-facing docstring to save tokens): multiple
    # steps render as a Back/Next wizard with a progress indicator and submit together as
    # one object; a bare ``enum`` renders as a dropdown, ``oneOf`` of {const,title,
    # description} as selectable cards; required fields gate Next/Submit; a ``default``
    # prefills and counts as an answer. The turn pauses as ``input-required``; on
    # autonomous turns the runtime auto-answers.
    """Ask the operator for structured input via a form; returns the submitted fields as JSON.

    Use for specific values, choices, credentials or config. For one free-text or yes/no
    question use ``ask_human``. Don't block on this in an autonomous turn.

    ``steps``: list of ``{"schema": <JSON Schema draft-07 object>, "title"?, "description"?}``
    (at least one with fields; several = a wizard). Field shapes: ``string|number|integer|
    boolean`` (``"format": "textarea"`` for multi-line); pick-one cards = ``{"type": "string",
    "oneOf": [{"const": "a", "title": "A", "description": "…"}, ...]}``; pick-any = ``{"type": "array",
    "items": {"oneOf": [...]}}``. Use ``"required": [...]`` to gate; a ``"default"`` prefills
    and counts as an answer, so use it only for values you want confirmed.
    """
    import json
    from langgraph.types import interrupt

    # A form with no steps renders as a bare free-text box (the console treats zero-step
    # payloads as an ask_human prompt), silently dropping the structured contract — guide
    # the model back instead of degrading. The LLM reads this and retries.
    if not steps:
        return (
            "Error: request_user_input needs at least one form step. Pass "
            'steps=[{"schema": {"type": "object", "properties": {…}, "required": […]}}], '
            "or use ask_human for a single free-text or yes/no question."
        )

    response = interrupt(
        {
            "kind": "form",
            "title": title,
            "description": description,
            "steps": steps,
        }
    )
    # The resume value is the submitted form object; return it as JSON so the
    # model reads structured fields. (A plain string resume is passed through.)
    return response if isinstance(response, str) else json.dumps(response)


@tool
def request_decision(question: str, options: list[str | dict], context: str = "",
                     expires_in_minutes: int | None = None, default_option: str | None = None,
                     default_action: str | None = None, requires_pick: bool = False,
                     state: Annotated[Any, InjectedState] = None, priority: str = "normal") -> str:
    # Maintainer notes (kept out of the model-facing docstring): the ask never pauses the
    # turn (#5678 slice 10 removed the old ``interrupt()`` path). The tool writes a no-pause
    # record to the durable decisions ledger (graph/decisions.py: a thread, an empty
    # interrupt id) and returns "asked, waiting", which tells the model to end the turn with a
    # short reply of its own (not return_direct: a fixed fallback line used to replace the
    # turn's real answer on every ask). The chat stays free, and the operator's answer
    # reaches the agent later as a delivery turn (server/turn_control.py
    # claim_decision_delivery). ``decisions.never_block`` is still declared but no longer
    # read. One legacy seam remains: a decision PAUSED before the upgrade still has a
    # checkpoint interrupt, and answering it re-runs this tool call with a resume value —
    # ``_legacy_resume_value`` hands that answer back instead of asking again.
    # Agent callers (#bd-0lu.g1): when another agent drives this turn (fleet service token,
    # federation, a paired agent device) the operator's ledger is the wrong inbox — the
    # caller would never see the question. The tool then parks the turn on a plain
    # ``ask_human``-shaped ``interrupt({"question": ...})`` so the A2A task goes
    # ``input-required`` and the caller answers (``delegate_to(..., resume_task_id=...)``).
    """Ask the operator to decide, then end your turn; their answer arrives later.

    Use it when a skill rule forbids proceeding on your own judgment, for a destructive or
    outward-facing step, or for a choice only the operator can make. ``options`` is the list
    of allowed answers — each a short string, or ``{"id", "label", "description"?}``;
    ``context`` is optional background for the operator. The question is recorded without
    blocking the chat; then end your turn with a short reply (what you did, what you're
    asking — the card shows the options). The operator's answer reaches you as a later
    message, so don't ask again or guess meanwhile — only use it for a decision that genuinely
    cannot be made autonomously.
    Pass both ``expires_in_minutes`` (positive) and ``default_option`` (an option id)
    to apply that default on expiry, or neither to wait indefinitely. ``default_action``
    is an optional verb phrase describing that action, valid only with expiry.
    Set ``requires_pick=True`` for approvals that must use an option instead of typed text.
    At most one option may carry ``recommended: true``.
    Set ``priority`` to low, normal, or high; use high only when a late answer causes real harm.
    When another agent called you, the question goes to that agent instead and your turn pauses
    until it answers; its answer is this tool's result.
    """
    from graph.decisions import DecisionError, normalize_options

    to_caller = _decision_goes_to_caller()
    legacy = _legacy_resume_value()
    if legacy is not _NO_RESUME:
        if to_caller:  # the calling agent answered the question this call parked on
            return _caller_answer(legacy)
        return _legacy_answer(legacy, state)
    try:
        if priority not in ("low", "normal", "high"):
            raise DecisionError("priority must be low, normal or high")
        opts = normalize_options(options)
        if (expires_in_minutes is None) != (default_option is None):
            raise DecisionError("pass both expires_in_minutes and default_option, or neither")
        if default_action is not None and expires_in_minutes is None:
            raise DecisionError("default_action requires an expiry")
        if expires_in_minutes is not None and expires_in_minutes <= 0:
            raise DecisionError("expires_in_minutes must be positive")
        if default_option is not None and default_option not in [o["id"] for o in opts]:
            raise DecisionError("default_option must name an option id")
    except DecisionError as exc:
        return f"Error: {exc}"
    if to_caller:
        from langgraph.types import interrupt

        text = _caller_question_text(question, opts, context, expires_in_minutes, default_option)
        return _caller_answer(interrupt({"question": text}))
    return _record_unpaused_decision(
        state, question, options, context=context, expires_in_minutes=expires_in_minutes,
        default_option=default_option, default_action=default_action, requires_pick=requires_pick,
        priority=priority,
    )


_NO_RESUME = object()


def _decision_goes_to_caller() -> bool:
    """True when another AGENT drives this turn, so the question must go back to it.

    An agent caller is exactly one ``server.turn_control.caller_may_answer_decision``
    rejects: a bound principal that is not a human operator credential and not the open-mode
    anonymous caller (rated the operator). No principal is an in-process turn (operator
    path). A turn whose metadata says ``unattended: true`` keeps the ledger record: its
    caller can't answer a park. Any failure falls back to the operator ledger."""
    try:
        from a2a_impl.auth import is_human_operator, open_mode
        from graph.middleware.request_context import current_request_metadata, current_verified_principal

        kind = current_verified_principal()
        if kind is None or is_human_operator(kind) or (kind == "open/unknown" and open_mode()):
            return False
        unattended = (current_request_metadata() or {}).get("unattended")
        if isinstance(unattended, str):
            unattended = unattended.strip().lower() in {"1", "true", "yes", "on"}
        return not unattended
    except Exception:  # noqa: BLE001 — fail closed to today's operator ledger
        log.warning("request_decision: caller check failed; recording for the operator", exc_info=True)
        return False


def _caller_question_text(question: str, opts: list[dict], context: str,
                          expires_in_minutes: int | None, default_option: str | None) -> str:
    """The self-contained question a calling agent reads in the ``input-required`` status."""
    lines = [question.strip()]
    if context and context.strip():
        lines.append(context.strip())
    for o in opts:
        line = f"- {o['id']}: {o['label']}"
        if o.get("description"):
            line += f" — {o['description']}"
        if o.get("recommended"):
            line += " (recommended)"
        lines.append(line)
    reply = "Reply with exactly one option id."
    if expires_in_minutes is not None and default_option is not None:
        reply += (f" If there is no answer within {expires_in_minutes} minutes, "
                  f"proceed with {default_option!r}.")
    lines.append(reply)
    return "\n".join(lines)


def _caller_answer(answer: Any) -> str:
    """The resume value of a caller-parked decision, labelled so the model knows its source."""
    text = answer if isinstance(answer, str) else str(answer)
    return f"The calling agent answered: {text}"


def _legacy_resume_value() -> Any:
    """The operator's answer when this call resumes a decision paused before #5678 slice 10.

    Such a decision parked the turn on an ``interrupt()`` in this tool; answering it resumes
    the checkpoint, which re-runs the call with a resume value queued. Only then is
    ``interrupt()`` called, and it returns that value at once (it never raises here, since a
    value is waiting). Any other call — no graph run, or no resume value — returns
    ``_NO_RESUME`` and the tool writes a no-pause record instead."""
    from langgraph.config import get_config
    from langgraph.types import interrupt

    try:  # the per-task scratchpad LangGraph threads through a node's config
        from langgraph._internal._constants import CONFIG_KEY_SCRATCHPAD
    except Exception:  # noqa: BLE001 — private module; the key's value is stable
        CONFIG_KEY_SCRATCHPAD = "__pregel_scratchpad"
    try:
        scratchpad = (get_config().get("configurable") or {}).get(CONFIG_KEY_SCRATCHPAD)
    except RuntimeError:  # called outside a graph run: nothing to resume
        return _NO_RESUME
    if scratchpad is None:
        return _NO_RESUME
    if not scratchpad.resume and scratchpad.get_null_resume(False) is None:
        return _NO_RESUME
    return interrupt({"kind": "decision"})


def _legacy_answer(answer: Any, state: Any) -> Any:
    """Hand a pre-upgrade decision's answer back AND keep the resumed turn going.

    The bound tool is ``return_direct`` (a new ask ends the turn), but a resumed legacy
    pause must reach the model, as it did when the tool paused: so the answer comes back as
    a ``Command`` that writes this call's ToolMessage and routes to the agent's model-loop
    entry. When the call id or that entry can't be resolved, the plain answer is returned:
    it is still recorded in the thread, only the turn ends there."""
    text = answer if isinstance(answer, str) else str(answer)
    call_id = _decision_call_id(state)
    entry = _model_loop_entry()
    if not call_id or not entry:
        return text
    from langchain_core.messages import ToolMessage
    from langgraph.types import Command

    return Command(
        update={"messages": [ToolMessage(content=text, tool_call_id=call_id, name="request_decision")]},
        goto=entry,
    )


def _decision_call_id(state: Any) -> str:
    """The id of the one ``request_decision`` call on the thread's last AI message, else ""."""
    try:
        messages = state.get("messages") if isinstance(state, dict) else getattr(state, "messages", None)
        last_ai = next((m for m in reversed(messages or []) if getattr(m, "type", "") == "ai"), None)
        ids = [c.get("id") for c in (getattr(last_ai, "tool_calls", None) or [])
               if c.get("name") == "request_decision" and c.get("id")]
    except Exception:  # noqa: BLE001 — an unreadable state just ends the turn at the answer
        return ""
    return str(ids[0]) if len(ids) == 1 else ""


def _model_loop_entry() -> str:
    """The live agent graph's node the tool loop returns to (first before_model, or model)."""
    from runtime.state import STATE

    try:
        branches = getattr(getattr(STATE.graph, "builder", None), "branches", None) or {}
        spec = next(iter((branches.get("tools") or {}).values()))
        return next((n for n in spec.ends if n.endswith(".before_model") or n == "model"), "")
    except Exception:  # noqa: BLE001 — no resolvable entry just ends the turn at the answer
        return ""


def _record_unpaused_decision(state: Any, question: str, options, **fields) -> str:
    """Write a no-pause decision for this turn's thread and say it was asked (#5678).

    The record is the whole ask: no ``interrupt()`` runs, so the chat stays free and the
    turn ends completed. Its thread is the running graph config's, the same key the
    delivery, reminder and typed-answer paths look it up by."""
    from langgraph.config import get_config

    from graph.decisions import DecisionError, decision_store
    from runtime.state import STATE

    try:
        thread_id = str((get_config().get("configurable") or {}).get("thread_id") or "")
    except RuntimeError:  # called outside a graph run: no thread to deliver the answer on
        thread_id = ""
    session_id = _session_id_from(state)
    if not thread_id or not session_id:
        return "Error: request_decision needs a chat thread to ask on; none was found."
    try:
        rec = decision_store().create(
            session_id, question, options,
            agent=str(getattr(STATE.graph_config, "identity_name", "") or ""),
            thread_id=thread_id, interrupt_id="", **fields,
        )
    except DecisionError as exc:
        return f"Error: {exc}"
    return (f"Asked, waiting for the operator's answer (decision {rec.id}): {rec.question} "
            'Their answer arrives as a later message; do not ask again. Address the operator as "you", '
            "never by name or in the third person. Never show decision ids in a reply. "
            "End this turn now with no more tool calls: in one or two sentences, tell the operator "
            "what you did and what you are asking them. The card shows the options; do not list them.")


@tool
async def withdraw_decision(decision_id: str, reason: str = "", state: Annotated[Any, InjectedState] = None) -> str:
    """Withdraw your own pending decision when it is no longer needed, with a reason."""
    from graph.decision_resume import CANCELLED_RESUME, ResumeOutcome, resume_parked_turn
    from graph.decisions import DecisionError, decision_store, is_unpaused_decision, restart_recovery_ref
    from runtime.state import STATE

    store = decision_store()
    rec = store.get(decision_id)
    session_id = _session_id_from(state)
    agent = getattr(STATE.graph_config, "identity_name", "")
    if rec is None:
        # A typo or a stale id is not an ownership problem; saying so lets the agent fix it.
        return f"Error: no decision with id {decision_id!r}. Use the id request_decision returned."
    # Another session of this agent may learn that the parked choice is obsolete.
    # Unnamed legacy records can only be withdrawn from their own injected session.
    owns_record = rec is not None and (
        (bool(session_id) and rec.session_id == session_id)
        or (bool(rec.agent) and rec.agent == agent)
    )
    if not owns_record:
        return "Error: decision does not belong to this agent or session"
    try:
        updated = store.withdraw(decision_id, reason)
    except DecisionError as exc:
        return f"Error: {exc}"
    if restart_recovery_ref(updated) is not None:
        # A restart-recovery record (ADR 0129 D7 S7) has no parked checkpoint interrupt:
        # withdrawing it IS the whole dismissal, exactly like the operator's Dismiss. A
        # clearing resume here would start a fresh turn on the job session, which only
        # the operator's Re-run answer may do.
        return f"Decision {decision_id} withdrawn: {reason}"
    if is_unpaused_decision(updated):
        # A no-pause record (#5678: a thread, no pause id) has no parked checkpoint either,
        # so a clearing resume would start a stray turn. Closing the record closes the card.
        return f"Decision {decision_id} withdrawn: {reason}"
    # Like operator dismissal, clear the checkpoint after closing the ledger record.
    # Omit decision_id: the answer gate rejects this now-withdrawn record.
    outcome = await resume_parked_turn(updated.session_id, CANCELLED_RESUME)
    if outcome is ResumeOutcome.TURN_FAILED:
        return (f"Decision {decision_id} withdrawn: {reason}. The parked turn was resumed to clear it, "
                "but that turn then ended with an error.")
    if outcome is ResumeOutcome.UNKNOWN:
        return (f"Decision {decision_id} withdrawn: {reason}. Clearing the parked turn timed out; "
                "it may still be finishing.")
    if not outcome:
        return f"Decision {decision_id} withdrawn: {reason}. Warning: could not resume the parked turn."
    return f"Decision {decision_id} withdrawn: {reason}"


@tool
def show_component(component: str, props: dict, title: str = "") -> str:
    # ADR 0051: data-only typed widgets rendered inline by the console's component registry
    # (no sandbox). Custom visuals go through show_artifact's sandboxed panel instead.
    """Render data as a typed widget inline in chat.

    Use for a data shape — a ``table``, ``keyvalue`` metrics, or a ``timeline`` of steps; for a
    chart, diagram or custom HTML/SVG use ``show_artifact``. Also summarize the data in your reply.

    Args:
        component: ``"table"``, ``"keyvalue"`` or ``"timeline"``.
        props: table ``{"columns": [...], "rows": [[...]], "source"?}`` — pass ``source``
            (≤200 chars, where the rows came from) whenever rows aren't the user's own input;
            keyvalue ``{"items": [{"label": "…", "value": "…"}]}``; timeline ``{"steps":
            [{"label": "…", "state": "done|active|todo", "detail": "…"}]}`` (``detail`` optional).
        title: optional heading.
    """
    from graph.components import COMPONENT_TYPES, encode_component

    if component == "code-ref":
        # A code-ref is a pointer into a fenced file; only show_code (ADR 0112) validates
        # the fence, the secret deny-list and the line range before emitting one.
        return "Error: use the show_code tool to point the operator at code (bound when the code pane is on)."
    if component not in COMPONENT_TYPES:
        return f"Error: unknown component '{component}'. Use one of: {', '.join(t for t in COMPONENT_TYPES if t != 'code-ref')}."
    payload = dict(props or {})
    if title and "title" not in payload:
        payload["title"] = title
    return f"Rendered a {component} component for the user. " + encode_component(component, payload)


@tool
@with_fallback()
async def current_time(timezone: str = "UTC") -> str:
    """Return the current time (ISO-8601 + human-readable) in an IANA timezone.

    Use whenever you reason about "now" — you can't infer it. ``timezone`` e.g. ``"UTC"``,
    ``"America/New_York"``.
    """
    try:
        tz = ZoneInfo(timezone)
    except ZoneInfoNotFoundError:
        # Two distinct failures share this exception: an unknown NAME, and a host
        # with NO IANA database at all — Windows ships none (stdlib zoneinfo needs
        # the bundled `tzdata` package there, #1683) and slim containers often lack
        # /usr/share/zoneinfo. On a database-less host every name fails — including
        # this docstring's examples — so answer in UTC rather than erroring the
        # tool's core job ("what time is it").
        try:
            ZoneInfo("UTC")
        except ZoneInfoNotFoundError:
            now = datetime.now(UTC)
            note = (
                ""
                if timezone.strip().upper() in ("UTC", "ETC/UTC")
                else f"\nNote: no IANA timezone database on this host — {timezone!r} unavailable, showing UTC."
            )
            return f"{now.isoformat()} (UTC)\nHuman: {now.strftime('%A, %B %d %Y, %H:%M:%S %Z')}{note}"
        return f"Error: unknown timezone {timezone!r}. Use an IANA name like 'UTC' or 'America/New_York'."

    now = datetime.now(tz)
    return f"{now.isoformat()} ({timezone})\nHuman: {now.strftime('%A, %B %d %Y, %H:%M:%S %Z')}"


# ── calculator ───────────────────────────────────────────────────────────────
#
# AST-based safe eval — never calls Python's built-in eval(). Supports
# arithmetic, comparison, power, modulo, and unary negation. No names,
# no attribute access, no calls.

_BIN_OPS: dict[type, object] = {
    ast.Add: _op.add,
    ast.Sub: _op.sub,
    ast.Mult: _op.mul,
    ast.Div: _op.truediv,
    ast.FloorDiv: _op.floordiv,
    ast.Mod: _op.mod,
    ast.Pow: _op.pow,
}
_UNARY_OPS: dict[type, object] = {
    ast.UAdd: _op.pos,
    ast.USub: _op.neg,
}

_CALC_MAX_CHARS = 4096
_CALC_MAX_NODES = 512
_CALC_MAX_DEPTH = 64
_CALC_MAX_BITS = 4096


def _bounded_number(value):
    if isinstance(value, int) and value.bit_length() > _CALC_MAX_BITS:
        raise ValueError(f"integer size limit is {_CALC_MAX_BITS} bits")
    return value


def _safe_eval(node: ast.AST, depth: int = 0) -> float | int:
    if depth > _CALC_MAX_DEPTH:
        raise ValueError(f"expression depth limit is {_CALC_MAX_DEPTH}")
    if isinstance(node, ast.Expression):
        return _safe_eval(node.body, depth + 1)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)):
            return _bounded_number(node.value)
        raise ValueError(f"unsupported constant: {node.value!r}")
    if isinstance(node, ast.BinOp):
        op = _BIN_OPS.get(type(node.op))
        if op is None:
            raise ValueError(f"unsupported binary op: {type(node.op).__name__}")
        left = _safe_eval(node.left, depth + 1)
        right = _safe_eval(node.right, depth + 1)
        if isinstance(node.op, ast.Pow):
            if abs(right) > _CALC_MAX_BITS:
                raise ValueError(f"exponent magnitude limit is {_CALC_MAX_BITS}")
            # Reject before pow allocates its result. Other integer operations have
            # bounded operands and can grow by at most a factor of two in bit size.
            if isinstance(left, int) and isinstance(right, int) and right > 0:
                if left.bit_length() * right > _CALC_MAX_BITS:
                    raise ValueError(f"power result size limit is {_CALC_MAX_BITS} bits (estimated)")
        return _bounded_number(op(left, right))
    if isinstance(node, ast.UnaryOp):
        op = _UNARY_OPS.get(type(node.op))
        if op is None:
            raise ValueError(f"unsupported unary op: {type(node.op).__name__}")
        return _bounded_number(op(_safe_eval(node.operand, depth + 1)))
    raise ValueError(f"unsupported expression node: {type(node).__name__}")


@tool
@with_fallback()
async def calculator(expression: str) -> str:
    # Bounded (length / AST nodes / depth / integer bits) so oversized work errors before
    # expensive exponentiation.
    """Evaluate an arithmetic expression, e.g. ``"(100 - 12.5) / 7"``.

    Supports ``+ - * / // % **`` and unary ``-`` only — no names, calls or variables.
    """
    try:
        if len(expression) > _CALC_MAX_CHARS:
            raise ValueError(f"expression length limit is {_CALC_MAX_CHARS} characters")
        tree = ast.parse(expression, mode="eval")
        if sum(1 for _ in ast.walk(tree)) > _CALC_MAX_NODES:
            raise ValueError(f"expression complexity limit is {_CALC_MAX_NODES} AST nodes")
        result = _safe_eval(tree)
    except SyntaxError:
        return f"Error: not a valid expression: {expression!r}"
    except ZeroDivisionError:
        return "Error: division by zero"
    except Exception as e:
        return f"Error: {e}"
    return f"{expression} = {result}"


# ── web_search (DuckDuckGo + configured provider) ────────────────────────────

# ddgs signals a throttled/failing backend with the SAME ``DDGSException('No results
# found.')`` it raises for a genuinely empty result, so a single failed call can't tell
# "the web has nothing" from "we never actually searched" — a daily sweep once logged
# "nothing found" for three days without having searched at all (#4578). web_search
# therefore tries twice and only calls a query empty when a call actually *completed*.
_DDGS_RETRY_BACKOFF_S = 2.0
# A different engine rotation than ddgs's default "auto" (which leads with encyclopedic
# sources) so the retry can route around whichever backend was throttled.
_DDGS_RETRY_BACKEND = "google, duckduckgo, brave, mojeek, yahoo, startpage"


def _ddgs_supports_backend(text_method) -> bool:
    """True when ddgs's ``text`` accepts a ``backend=`` kwarg (named, or via ``**kwargs``).

    ddgs releases differ in how ``text`` is declared; fall back to a plain call otherwise.
    """
    try:
        params = inspect.signature(text_method).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "backend" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def _format_search_results(query: str, results: list) -> str:
    """Render search rows as ``N result(s) for 'q':`` + ``N. title — url`` + indented snippet."""
    if not results:
        # A search actually COMPLETED and came back empty — the one true "miss".
        return f"No results for {query!r}."
    lines = [f"{len(results)} result(s) for {query!r}:"]
    for i, r in enumerate(results, 1):
        title = (r.get("title") or "").strip() or "(no title)"
        url = (r.get("href") or r.get("url") or "").strip()
        body = (r.get("body") or "").strip()
        lines.append(f"{i}. {title} — {url}")
        if body:
            lines.append(f"   {body}")
    return "\n".join(lines)


def _configured_search_provider() -> tuple[str, str]:
    """``(web.search_provider, web.searxng_url)`` from the live config; DuckDuckGo when unset."""
    from runtime.state import STATE

    cfg = STATE.graph_config
    provider = str(getattr(cfg, "web_search_provider", "") or "duckduckgo").strip().lower()
    return provider, str(getattr(cfg, "web_searxng_url", "") or "")


@tool
@with_fallback()
async def web_search(query: str, max_results: int = 5) -> str:
    """Search the web; returns numbered ``title — url`` + snippet results.

    ``max_results`` 1–10. Rate-limited — don't hammer. Use ``fetch_url`` to read a result.
    """
    max_results = max(1, min(max_results, 10))
    provider, searxng_url = _configured_search_provider()
    if provider == "duckduckgo":
        return await _duckduckgo_search(query, max_results, suggest_provider=True)

    from tools.web_providers import PROVIDER_LABELS, WebProviderError, provider_search

    label = PROVIDER_LABELS.get(provider, provider)
    try:
        rows = await provider_search(provider, query, max_results, searxng_url=searxng_url)
    except WebProviderError as e:
        provider_reason = e.reason
    except Exception as e:  # noqa: BLE001 — any provider crash falls back, never reads as empty
        provider_reason = str(e).strip() or type(e).__name__
    else:
        return _format_search_results(query, rows)

    log.warning("web_search: %s failed (%s); falling back to DuckDuckGo", label, provider_reason)
    ddg = await _duckduckgo_search(query, max_results)
    if ddg.startswith("Error"):
        # Same load-bearing "Error:" prefix as the DuckDuckGo paths below: a failed search
        # must never be audited as a success or read as an empty result.
        ddg_reason = ddg.removeprefix("Error:").strip()
        return (
            f"Error: web search via {label} (web.search_provider={provider}) failed: {provider_reason}; "
            f"the DuckDuckGo fallback also failed: {ddg_reason}"
        )
    return f"{ddg}\n(answered by DuckDuckGo — the configured provider {label} failed: {provider_reason})"


async def _duckduckgo_search(query: str, max_results: int, *, suggest_provider: bool = False) -> str:
    """The keyless ``ddgs`` path: two attempts, never collapsing a failure into "No results"."""
    try:
        from ddgs import DDGS
    except ImportError:
        return "Error: the 'ddgs' package is not installed. Add `ddgs>=9.0` to requirements.txt and rebuild the image."

    try:
        from ddgs.exceptions import RatelimitException as ratelimit_exc
    except Exception:  # older ddgs without a dedicated ratelimit exception type
        ratelimit_exc = None

    use_backend = _ddgs_supports_backend(DDGS.text)

    # ddgs.text() is a SYNCHRONOUS network call — running it inline would block the asyncio
    # event loop for the whole search. Under a fan-out (e.g. task_batch's parallel
    # researchers) those blocking searches serialise on the loop and starve everything else,
    # incl. the cancel/tasks API. Offload to a worker thread so the loop stays responsive.
    def _run_search(alternate_backend: bool) -> list:
        kwargs = {"max_results": max_results}
        if alternate_backend and use_backend:
            kwargs["backend"] = _DDGS_RETRY_BACKEND
        with DDGS() as ddgs:
            rows = list(ddgs.text(query, **kwargs))
        # Some backends hand out a relative redirect ("/go/v1/…") that nothing can open.
        usable = [r for r in rows if str(r.get("href") or r.get("url") or "").startswith(("http://", "https://"))]
        if rows and not usable:
            raise RuntimeError("the search returned only unusable links")
        return usable

    # Two attempts: the first call, then — after a short *async* backoff that keeps the
    # loop free — a retry on an alternate backend. A single ddgs failure is NOT proof the
    # web is empty, so we never collapse a failed retry into "No results".
    results = None
    last_error: Exception | None = None
    rate_limited = False
    for attempt in range(2):
        try:
            results = await asyncio.to_thread(_run_search, attempt == 1)
            break
        except Exception as e:  # noqa: BLE001 — surface every ddgs failure as a tool string
            last_error = e
            if ratelimit_exc is not None and isinstance(e, ratelimit_exc):
                rate_limited = True
            if attempt == 0:
                log.warning(
                    "web_search first attempt failed (%r); retrying in %ss",
                    e,
                    _DDGS_RETRY_BACKOFF_S,
                )
                await asyncio.sleep(_DDGS_RETRY_BACKOFF_S)

    if results is None:
        # Both attempts RAISED — the search never completed, so this must read as a failure,
        # never an empty result (#4578). The "Error:" prefix is load-bearing: AuditMiddleware
        # and wait_yield record a returned (not raised) tool reply as a *failed* call only when
        # it startswith("Error") (see src/graph/middleware/audit.py — the other signal is a
        # status="error" ToolMessage from a raised ToolException), so EVERY both-attempts failure — including
        # ddgs's ambiguous 'No results found.' — keeps the prefix or a failed search is logged
        # as a success and callers read it as an empty result all over again.
        hint = (
            " A keyed search provider (tavily, firecrawl or searxng) can be set under web.search_provider."
            if suggest_provider else ""
        )
        reason = str(last_error).strip() or type(last_error).__name__
        if rate_limited:
            return (
                f"Error: web search was rate-limited (tried twice: {reason}); "
                f"this is NOT an empty result — retry later.{hint}"
            )
        if "no results" in reason.lower():
            # ddgs reports throttling with the SAME 'No results found.' it uses for a genuine
            # empty result, so an ambiguous miss on BOTH tries is unverified — not a confirmed
            # empty. Still an Error, so the audit trail doesn't score it as a successful empty.
            return (
                f"Error: web search could not be verified (tried twice: {reason}); "
                "DuckDuckGo reports throttling the same way it reports an empty result, so "
                f"this is NOT a confirmed empty result — retry later.{hint}"
            )
        return (
            f"Error: web search was rate-limited or failed (tried twice: {reason}); "
            f"this is NOT an empty result — retry later.{hint}"
        )

    return _format_search_results(query, results)


# ── fetch_url ────────────────────────────────────────────────────────────────


_MAX_FETCH_BYTES = 2_000_000  # 2MB — enough for most articles, caps blast radius
_MAX_OUTPUT_CHARS = 8000  # LLM context budget; callers can ask for a shorter limit


@tool
@with_fallback()
async def fetch_url(url: str, max_chars: int = _MAX_OUTPUT_CHARS) -> str:
    """Fetch an http(s) URL and return its main text (HTML stripped, PDFs decoded).

    Output is truncated at ``max_chars``. Pairs with ``web_search``.
    """
    if not (url.startswith("http://") or url.startswith("https://")):
        return f"Error: url must start with http:// or https:// — got {url!r}"

    # Egress allowlist (ADR 0008) — deny-by-default when configured; permissive
    # (no-op) otherwise. fetch_url is the model-chosen-host exfil/SSRF vector.
    from security import egress

    blocked = egress.check_url(url)
    if blocked:
        return blocked

    from runtime.state import STATE

    provider = str(getattr(STATE.graph_config, "web_extract_provider", "") or "none").strip().lower()
    if provider != "none":
        from tools.web_providers import provider_extract

        try:
            markdown = await provider_extract(provider, url)
        except Exception as e:  # noqa: BLE001 — provider failures must preserve plain fetch
            log.warning("fetch_url: %s extraction failed (%s); falling back to plain fetch", provider, e)
        else:
            return _format_fetch_output(markdown, url, 200, max_chars)

    try:
        import httpx
    except ImportError:
        return "Error: httpx not installed — cannot fetch URLs."

    try:
        # Disable auto-redirects and follow manually so each hop's host is
        # re-checked against egress — otherwise a public URL that 30x-redirects
        # to http://169.254.169.254/ would bypass the SSRF guard above.
        async with httpx.AsyncClient(
            follow_redirects=False,
            timeout=15,
            headers={
                "User-Agent": "protoAgent/0.1 (+https://github.com/protoLabsAI/protoAgent)",
            },
        ) as client:
            resp = await client.get(url)
            hops = 0
            while resp.is_redirect and hops < 5:
                nxt = str(resp.url.join(resp.headers.get("location") or ""))
                if not (nxt.startswith("http://") or nxt.startswith("https://")):
                    return f"Error: refusing non-http(s) redirect to {nxt!r}"
                blocked = egress.check_url(nxt)
                if blocked:
                    return blocked
                resp = await client.get(nxt)
                hops += 1
    except httpx.HTTPError as e:
        return f"Error: fetch failed: {e}"

    # Out of hops while still redirecting: the body is a 30x stub, not the page — say so
    # rather than hand it to the model as the page's content under a `[302]` header.
    if resp.is_redirect:
        return f"Error: too many redirects (more than {hops}) fetching {url}"

    if resp.status_code >= 400:
        error = f"Error: HTTP {resp.status_code} for {url}"
        if resp.status_code in {403, 405} and "browser_open" in (_invocation_bound_tool_names() or ()):
            error += " — the site may block plain HTTP clients; browser_open can load it in a real browser."
        return error

    hint = ""
    content = resp.content[:_MAX_FETCH_BYTES]
    ctype = (resp.headers.get("content-type") or "").lower()

    if "application/pdf" in ctype or content.lstrip().startswith(b"%PDF-"):
        # PDF payloads (NerdNotes, the Necromunda FAQ, …) are a binary stream: decoding
        # them as text returns the raw `%PDF-1.7` bytes. Extract real text with pypdf,
        # offloaded like the HTML path since parsing is synchronous and CPU-heavy.
        text = await asyncio.to_thread(_extract_text_from_pdf, content)
        # A bytes stream truncated at _MAX_FETCH_BYTES can leave pypdf unable to parse;
        # surface that as a bare readable error (like the redirect/HTTP guards above),
        # never the header-wrapped `%PDF` bytes. A valid-but-text-free PDF returns a
        # note that flows through the normal `[status] url` path below.
        if text.startswith("Error:"):
            return text
    elif "html" in ctype or content.lstrip().startswith(b"<"):
        # BeautifulSoup parsing of up to _MAX_FETCH_BYTES (2MB) is CPU-heavy and synchronous;
        # inline it would block the event loop per fetch. Offload to a thread so concurrent
        # fetches (and the rest of the server) keep making progress.
        text = await asyncio.to_thread(_extract_text_from_html, content)
        if (
            200 <= resp.status_code < 300
            and len(text.strip()) < 200
            and "browser_open" in (_invocation_bound_tool_names() or ())
        ):
            hint = (
                "\n(little or no text extracted — the page may render with JavaScript; "
                "browser_open can load it in a real browser)"
            )
    else:
        try:
            text = content.decode(resp.encoding or "utf-8", errors="replace")
        except LookupError:
            text = content.decode("utf-8", errors="replace")

    return _format_fetch_output(text, url, resp.status_code, max_chars) + hint


def _format_fetch_output(text: str, url: str, status_code: int, max_chars: int) -> str:
    """Apply the same output budget to plain text and provider markdown."""
    text = text.strip()
    if len(text) > max_chars:
        # Say how much was cut and how to get the rest. A bare "[truncated]" lets the
        # model blame the page (e.g. "JS-rendered") when the cap cut off real content.
        total = len(text)
        text = (
            text[:max_chars].rstrip() + f"\n…[truncated: showing {max_chars} of {total} chars — "
            "re-call with a larger max_chars to read the rest]"
        )

    return f"[{status_code}] {url}\n\n{text}"


def _extract_text_from_html(content: bytes) -> str:
    """Strip HTML to plain text. Uses BeautifulSoup when available, falls
    back to a simple tag-stripping regex otherwise."""
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        import re

        raw = content.decode("utf-8", errors="replace")
        # Remove script/style blocks first so their contents don't leak through
        raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", raw, flags=re.DOTALL | re.IGNORECASE)
        raw = re.sub(r"<[^>]+>", " ", raw)
        return re.sub(r"\s+", " ", raw)

    soup = BeautifulSoup(content, "html.parser")

    # <header> is dual-use: page banners are chrome, but article/section headers
    # hold the title and byline. Decide per-header BEFORE the generic <nav> strip
    # below — "wraps a <nav>" is the strongest chrome signal and would be invisible
    # afterwards. A header inside sectioning content (main/article/section/aside)
    # is content and survives. On pages WITHOUT <main>/<article> (div-soup pages),
    # only banner-position headers (direct children of <body>/<html>) and
    # nav-wrapping headers are chrome — a header nested deeper is presumed to be
    # an article header (title/byline) and is kept.
    has_semantic = soup.find(["main", "article"]) is not None
    page_top = [t for t in (soup, soup.html, soup.body) if t is not None]
    for el in soup.find_all("header"):
        if el.decomposed:
            continue
        if el.find_parent(["main", "article", "section", "aside"]) is not None:
            continue
        if has_semantic or any(el.parent is t for t in page_top) or el.find("nav") is not None:
            el.decompose()

    for el in soup(["script", "style", "nav", "footer", "noscript"]):
        el.decompose()

    # ARIA landmark chrome — explicit roles mark nav/banner/footer regions even
    # when the page is all <div>s (Reddit-style).
    for role in ("navigation", "banner", "contentinfo"):
        for el in soup.find_all(attrs={"role": role}):
            if not el.decomposed:
                el.decompose()

    # Widget chrome by exact class token — bs4 matches whole tokens, so
    # class="sidebar" is stripped while class="sidebar-open" survives.
    for cls in ("sidebar", "menu", "breadcrumb"):
        for el in soup.find_all(class_=cls):
            if not el.decomposed:
                el.decompose()

    # Prefer <main> / <article> when the page uses them, then an explicit
    # role="main"; otherwise the dominant <div> (readability-lite) before body.
    main = (
        soup.find("main")
        or soup.find("article")
        or soup.find(attrs={"role": "main"})
        or _dominant_content_node(soup.body or soup)
    )
    lines = [line.strip() for line in main.get_text("\n").splitlines() if line.strip()]
    return "\n".join(lines)


def _dominant_content_node(node):
    """Readability-lite fallback for pages without <main>/<article>/role="main":
    starting at <body>, descend into the single child <div> holding the majority
    of the text, and return the tightest such container. A step that would drop a
    kept <header> or <h1> (the article title/byline on wrapper-less pages) stops
    the descent instead — narrowing must never cost content, only chrome."""
    while True:
        total = len(node.get_text())
        if not total:
            return node
        nxt = None
        for child in node.find_all("div", recursive=False):
            if 2 * len(child.get_text()) > total:
                nxt = child
                break
        if nxt is None:
            return node
        if any(len(nxt.find_all(t)) != len(node.find_all(t)) for t in ("header", "h1")):
            return node
        node = nxt


def _extract_text_from_pdf(content: bytes) -> str:
    """Extract text from a PDF byte stream with pypdf (a core dependency).

    Page texts are joined with blank lines. This NEVER raises and NEVER
    returns binary: a stream truncated at ``_MAX_FETCH_BYTES`` leaves pypdf
    unable to parse the structure, which comes back as a readable
    ``Error: could not extract text from PDF (…)``. A valid PDF that yields
    no text — encrypted, or image-only/scanned — returns a clear note rather
    than an empty body."""
    import io

    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError:
        return "Error: pypdf not installed — cannot extract text from PDF."

    try:
        reader = PdfReader(io.BytesIO(content))
    except (PyPdfError, OSError, ValueError, EOFError) as e:
        return f"Error: could not extract text from PDF ({e})"

    # Restricted-but-not-password PDFs are encrypted with an empty user password;
    # decrypt("") unlocks them. A truly password-protected PDF stays locked and
    # simply yields no text below (the note), rather than raising.
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:  # noqa: BLE001 — treat any decrypt failure as "no text"
            pass

    pages: list[str] = []
    try:
        for page in reader.pages:
            pages.append((page.extract_text() or "").strip())
    except Exception as e:  # noqa: BLE001 — a mid-parse failure must stay readable
        if not pages:
            return f"Error: could not extract text from PDF ({e})"

    text = "\n\n".join(p for p in pages if p).strip()
    if not text:
        return "Note: the PDF has no extractable text (it may be encrypted or image-only/scanned)."
    return text


# ── memory tools ─────────────────────────────────────────────────────────────
#
# The memory/knowledge tool cluster lives in ``tools/memory_tools.py`` (#3820);
# ``_build_memory_tools`` is re-exported above and bound in ``get_all_tools``.


# Operator/fork tool denylist — names dropped from the agent's toolset. Set once from
# config (``tools.disabled``) by ``set_disabled_tools`` at config load/reload, so an
# operator removes tools via YAML/Settings instead of editing core (an edit that would
# conflict on every upstream re-sync). Applied inside ``get_all_tools`` AND — via
# ``drop_disabled_tools`` — over the fully assembled set in ``graph.agent`` (so it also
# covers plugin/MCP ``extra_tools``, the delegation tools, the filesystem tools incl.
# ``run_command``, and late-seam tools). Plugins still ADD tools.
_disabled_tools: set[str] = set()


def set_disabled_tools(names) -> None:
    """Set the operator tool denylist (config ``tools.disabled``)."""
    global _disabled_tools
    _disabled_tools = {str(n).strip() for n in (names or []) if str(n).strip()}


def drop_disabled_tools(tools: list, dropped: list | None = None) -> list:
    """Filter the denylist (``tools.disabled``) out of ``tools`` — the single filter
    every assembly point uses, so a disabled name is gone no matter which seam
    contributed it. Returns ``tools`` unchanged (same list) when the denylist is empty.

    ``dropped`` (optional) collects the tool objects that were filtered out, so the
    graph builder can stamp a full catalog (bound + disabled) for the operator Tools
    tab — a toggled-off tool must stay visible there or it could never be re-enabled."""
    if not _disabled_tools:
        return tools
    kept = []
    for t in tools:
        if getattr(t, "name", None) in _disabled_tools:
            if dropped is not None:
                dropped.append(t)
        else:
            kept.append(t)
    return kept


# Stable list of scheduler tool names. Exposed as a module-level
# constant so ``graph/config_io.py::list_available_tools`` can show
# the wizard the right surface even when the runtime hasn't yet
# constructed a scheduler instance (e.g. fresh boot before setup is
# complete). Keep in sync with ``tools/scheduler_tools.py::_build_scheduler_tools``.
SCHEDULER_TOOL_NAMES: tuple[str, ...] = (
    "schedule_task",
    "list_schedules",
    "cancel_schedule",
)
MEMORY_TOOL_NAMES: tuple[str, ...] = (
    "memory_save",
    "knowledge_ingest",
    "knowledge_search",
    "memory_search",
    "session_search",
    "recall_session",
    "memory_list",
    "memory_forget",
)
INBOX_TOOL_NAMES: tuple[str, ...] = ("check_inbox", "reply_to_dm")


def _publish(topic: str, data: dict) -> None:
    """Best-effort bus push (the `/api/events` SSE stream). A bus hiccup never fails a tool."""
    try:
        from graph.plugins.host import HOST

        if HOST.publish:
            HOST.publish(topic, data)
    except Exception:  # noqa: BLE001
        pass


def _build_inbox_tools(inbox_store) -> list:
    """Bind the inbox tool to an ``InboxStore`` (ADR 0003). Returns a list."""

    @tool
    async def check_inbox(priority_floor: str = "next", limit: int = 10) -> str:
        # Tiers: ``now`` items already fired a turn; ``next`` wait to be surfaced; ``later`` are
        # background. Items returned are marked delivered.
        """Pull pending inbound messages (webhooks, external systems, sister agents) and mark them delivered.

        Use when asked "anything new?" or outside input seems relevant. ``priority_floor``:
        ``"now"``, ``"next"`` (now + next) or ``"later"`` (everything).
        """
        floor = priority_floor if priority_floor in ("now", "next", "later") else "next"
        items = inbox_store.list(priority_floor=floor, limit=max(1, min(int(limit), 50)))
        if not items:
            return "Inbox empty."
        inbox_store.mark_delivered([i["id"] for i in items])
        lines = []
        for i in items:
            src = f" (from {i['source']})" if i.get("source") else ""
            lines.append(f"[{i['priority']}]{src} {i['text']}")
        return "\n".join(lines)

    @tool
    async def reply_to_dm(id: int, text: str) -> str:
        # The sender is another session, not the operator: it reads this with
        # `protoagent dm --wait` / `--check`, and `inbox.reply` goes out on the event stream.
        """Answer a direct message that arrived from outside this chat (an ``[outside-message]`` note).

        ``id`` is the message number shown in the note. Use it when the sender needs an answer
        or an acknowledgement; say what you did or will do, briefly. Optional: not every
        message needs a reply. The sender is another session, not the operator.
        """
        import asyncio

        try:
            item = await asyncio.to_thread(inbox_store.reply, int(id), text)
        except ValueError as exc:
            return f"Error: {exc}."
        _publish(
            "inbox.reply",
            {
                "id": item["id"],
                "source": item.get("source") or "",
                "text": item["reply_text"],
                "replied_at": item["replied_at"],
            },
        )
        return f"Reply recorded for direct message #{item['id']} (from {item.get('source') or 'an unnamed sender'})."

    return [check_inbox, reply_to_dm]


# ── registry ─────────────────────────────────────────────────────────────────


def _config_gated_tool_reasons(config) -> dict[str, str]:
    """The small, EXPLICIT set of host-config gates that guarantee a named tool is
    absent or would refuse, evaluated against the live ``config`` — tool name → reason.

    Only UNCONDITIONAL gates belong here: a disabled subsystem or an empty allowlist
    that refuses regardless of arguments. Per-call/network refusals (a bad URL, an
    offline remote) are NOT guarantees and must never be reported as one. Keyed by
    tool name so ``load_skill`` can turn a bare "not bound" into an actionable reason.
    """
    reasons: dict[str, str] = {}
    if config is None:
        return reasons
    # Project onboarding (#2555): ``onboarding.enabled: false`` makes
    # ``build_onboard_tools`` return ``[]`` — the registration tool is removed from the
    # toolset entirely rather than bound-and-refusing. Name the config, not just the
    # absence, so the agent can tell the operator what to turn on. Both the current
    # tool name and the reported historical alias (see ``graph/tool_delta``) are covered.
    if not getattr(config, "onboarding_enabled", True):
        reason = "project onboarding is disabled — set onboarding.enabled to bind it"
        for tool_name in ("board_register_project", "onboard_project", "register_local_project"):
            reasons[tool_name] = reason
    return reasons


#: Cap on tools listed in the load_skill unavailable annotation — keeps the note bounded
#: even if a skill declares an unusually long advisory tool list.
_MAX_UNAVAILABLE_LISTED = 20


def _invocation_bound_tool_names() -> frozenset[str] | None:
    """The tool names bound to the graph EXECUTING this call, or ``None`` when no graph
    is committed (boot, or the operator-MCP skills path, where there is no running graph).

    Reads ``STATE.graph.bound_tools`` — the set ``create_agent_graph`` stamps on the
    compiled graph as the single source of truth for "what tools the model has" (derived
    from the real assembled surface after every filter/append/deferral pass), the same
    attribute ``/api/tools`` and the capability-contract audit read. This is deliberately
    NOT ``tool_delta.current_toolset``: that module global is re-recorded by EVERY graph
    build in the process — a cache-warmer build, a ``create_simple_agent``, a test graph,
    an in-progress reload — so a build that never becomes the running graph could overwrite
    the set another invocation reconciles against. The committed ``STATE.graph`` is the one
    this tool call actually runs inside, so its ``bound_tools`` is the invocation's own
    surface. Read-only and error-safe: any surprise degrades to ``None`` (no absence claim)."""
    try:
        from runtime.state import STATE

        bound = getattr(STATE.graph, "bound_tools", None)
        if bound is None:
            return None
        # Subagent-only tools (ADR 0117) are not the lead's, but the subagent that owns them
        # loads its skills through this same graph state, so they are not PROVEN absent for
        # this caller: never annotate them as unavailable.
        held = getattr(STATE.graph, "subagent_only_tools", None) or []
        # ``bound_tools`` is a list of tool OBJECTS (each with ``.name``); mirror the
        # reader in ``server/agent_init`` so a stray non-tool entry can't raise here.
        return frozenset(getattr(t, "name", None) or str(t) for t in [*bound, *held])
    except Exception:  # noqa: BLE001 — advisory annotation must never break a skill load
        return None


def _skill_tools_unavailable_note(tools_used) -> str:
    """Reconcile a skill's advisory ``Relevant tools`` against what is ACTUALLY reachable
    in this invocation, returning a one-line ``Unavailable in this context:`` annotation
    (or ``""`` when everything declared is reachable).

    Two sources, both authoritative — never a duplicated static inventory:

    - the tools bound to the graph executing this call (``STATE.graph.bound_tools`` via
      ``_invocation_bound_tool_names``), used to report PROVEN absence — a tool the model
      simply does not have; and
    - the small explicit set of host-config gates (``_config_gated_tool_reasons``) that
      guarantee a named tool refuses, used to name the *reason* (e.g. onboarding disabled).

    Deliberately conservative: with no committed graph (nothing built yet) we make no
    absence claim, and we never predict runtime/network failure. Error-safe (never
    raises) and bounded (``_MAX_UNAVAILABLE_LISTED``)."""
    names = [n for n in ((tools_used or []) if not isinstance(tools_used, str) else tools_used.split())]
    if not names:
        return ""
    bound = _invocation_bound_tool_names()
    try:
        from runtime.state import STATE

        gated = _config_gated_tool_reasons(STATE.graph_config)
    except Exception:  # noqa: BLE001
        gated = {}

    entries: list[str] = []
    seen: set[str] = set()
    for raw in names:
        tool_name = (raw or "").strip()
        if not tool_name or tool_name in seen:
            continue
        seen.add(tool_name)
        # A known fail-closed config gate is the most specific, actionable reason —
        # prefer it over a bare "not bound" even though the gate also unbinds the tool.
        if tool_name in gated:
            entries.append(f"{tool_name} ({gated[tool_name]})")
        # Otherwise report ONLY proven absence: without an authoritative bound set we
        # cannot say a tool is missing, and the card forbids guessing.
        elif bound is not None and tool_name not in bound:
            entries.append(f"{tool_name} (not bound in this context)")

    if not entries:
        return ""
    shown = entries[:_MAX_UNAVAILABLE_LISTED]
    more = f" (+{len(entries) - len(shown)} more)" if len(entries) > len(shown) else ""
    return f"Unavailable in this context: {', '.join(shown)}{more}."


@tool
def load_skill(name: str) -> str:
    # Progressive disclosure (ADR 0060): <available_skills> lists name + summary only.
    # The skill's advisory ``Relevant tools`` are reconciled against the tools bound to the
    # executing graph (``STATE.graph.bound_tools``) plus known host-config gates; missing
    # ones are called out under ``Unavailable in this context:`` before the body (advisory —
    # the full body still loads). Never raises; errors come back as strings.
    """Load a skill's full procedure by its exact ``<skill name="…">`` from ``<available_skills>``.

    Call it as soon as a listed skill fits — before acting — and follow the steps; don't guess
    a skill from its summary.
    """
    from runtime.state import STATE

    idx = STATE.skills_index
    if idx is None:
        return "Skills index is not available."
    rec = idx.get_skill((name or "").strip())
    if rec is None:
        # Recover from a typo'd name by offering the discoverable set — capped so a
        # large library can't blow up the error string.
        try:
            names = [s["name"] for s in idx.skill_summaries()]
        except Exception:  # noqa: BLE001
            names = []
        shown = names[:40]
        more = f" (+{len(names) - len(shown)} more — call list_skills)" if len(names) > len(shown) else ""
        hint = f" Available skills: {', '.join(shown)}.{more}" if shown else ""
        return f"No skill named {name!r}.{hint}"

    desc = " ".join((rec.get("description") or "").split())
    body = (rec.get("prompt_template") or "").strip()
    tools_used = rec.get("tools_used") or []
    if isinstance(tools_used, str):
        tools_used = tools_used.split()

    lines = [f"# Skill: {rec.get('name')}"]
    if desc:
        lines.append(desc)
    if tools_used:
        lines.append(f"\nRelevant tools: {', '.join(tools_used)}")
        note = _skill_tools_unavailable_note(tools_used)
        if note:
            lines.append(note)
    lines.append(f"\n## Procedure\n{body}" if body else "\n(This skill has no recorded procedure.)")
    return "\n".join(lines)


# ── self-editing tools ────────────────────────────────────────────────────────
#
# Curation / skill editor / SOUL editor / config editor / fleet-diagnostics builders live
# in ``tools/self_edit_tools.py`` (#3839); they are re-exported above and bound in
# ``get_all_tools``.


# Answer-type HITL tools: each interrupt ASKS A QUESTION and the resume is an ANSWER (not an
# approval). SubagentFenceMiddleware extends this set with legacy decision pauses — a parked
# answer-type call completes on its own resume even when the resumer's fence excludes it, so
# the operator's answer isn't dropped. An APPROVAL-type interrupt tool (``self_restart``) must
# NOT be here: a resumer whose fence excludes it must DECLINE it, not run it. Add only
# question/answer interrupts here; add every lead-only interrupt tool to SUBAGENT_DENIED_TOOLS.
# ``request_decision`` is not here: it no longer pauses the turn (#5678 slice 10).
HITL_TOOL_NAMES = frozenset({"ask_human", "request_user_input"})

# Lead-only interrupt tools hard-denied to every subagent: a subagent runs on a
# checkpointer-less graph, so binding any ``interrupt()``-based tool (answer-type or
# approval-type) would fail opaquely mid-delegation — graph.agent hard-denies these from every
# subagent's tool set (``_subagent_tools`` / ``_subagent_tool_names``) and tool_access excludes
# them from read inheritance, regardless of a SubagentConfig.tools allowlist. This is the
# superset of HITL_TOOL_NAMES plus approval-type restart tools. Keep it in sync when a
# new interrupt-based lead tool is added. ``request_decision`` stays denied although it no
# longer pauses: its ledger record needs the lead's chat thread, and an ask to the operator
# is the lead's to make, not a delegated subagent's.
SUBAGENT_DENIED_TOOLS = HITL_TOOL_NAMES | frozenset({"self_restart", "fleet_member_restart", "request_decision"})


def get_all_tools(
    knowledge_store=None,
    scheduler=None,
    inbox_store=None,
    tasks_store=None,
    goal_enabled=False,
    watches_enabled=False,
    graph_config=None,
    background_mgr=None,
    dropped=None,
    soul_edit_enabled=False,
    self_config_enabled=False,
    skill_edit_enabled=False,
    self_improvement_provenance_required=False,
    reload_callback=None,
    restart_scheduler=None,
    restart_preflight=None,
):
    """Return every LangChain tool the lead agent + subagents can use.

    Optional dependencies:

    - ``knowledge_store`` enables the knowledge + history tools (knowledge_ingest,
      knowledge_search, session_search, recall_session); the memory tools
      (memory_save, memory_search, memory_list, memory_forget) bind to the core
      ``MemoryStore`` resolved from ``STATE.memory_store`` at invocation.
    - ``scheduler`` enables the scheduler tools (schedule_task,
      list_schedules, cancel_schedule). Accepts any backend that
      implements ``scheduler.interface.SchedulerBackend``.
    - ``graph_config`` (the ``LangGraphConfig``) lets ``knowledge_ingest``
      build the gateway STT/vision functions for audio/video/image sources.
      Optional — without it, only the text/URL/PDF/YouTube ingest paths work.
    - ``background_mgr`` (ADR 0050) lets ``knowledge_ingest`` run a slow
      source (URL fetch / media transcription) as a detached background job
      instead of blocking the turn. Optional — without it it ingests inline.
    - ``self_config_enabled`` binds the guarded ``set_config`` tool (operational keys
      only; the trust surface is refused). Lead-agent only, like ``edit_soul``.
    - ``soul_edit_enabled`` (ADR 0079/0081) binds the guarded ``edit_soul`` tool
      — the lead agent's self-authored persona editor. Default off; lead-only
      (no subagent build passes it). ``reload_callback`` is the server-owned
      graph reload, INJECTED (not imported) and handed to ``edit_soul`` so a
      persona self-edit goes live on the next turn without ``tools/`` reaching
      into ``server/``. ``None`` degrades to next-natural-reload semantics.
    - ``restart_scheduler`` enables consent-gated self_restart for the lead agent.
      The server injects the scheduler so tools do not import the operator API.
    - ``restart_preflight`` checks the current graph's config exclusions before consent.
    - ``skill_edit_enabled`` binds guarded skill update/delete tools. Each mutation
      archives the outgoing skill for rollback before changing the live artifact.

    Pass ``None`` to disable either subsystem — the lead agent runs
    fine with just the four keyless general tools.
    """
    # ask_human, request_user_input (answer-type) and self_restart (approval-type) are lead-only
    # interrupt tools — each pauses the A2A turn via a LangGraph interrupt that only the lead
    # turn's runner resumes. Subagents (run outside that runner, on a graph with no checkpointer)
    # must not get any of them: they're absent from every subagent allowlist in
    # graph/subagents/config.py AND hard-denied via SUBAGENT_DENIED_TOOLS in
    # graph.agent._subagent_tools, so a fork can't enable one via a tools list either.
    # show_component (inline component rendering, ADR 0051 / #1323): table/keyvalue/timeline
    # widgets rendered inline in chat by the console's extensible component registry.
    tools = [
        current_time,
        calculator,
        web_search,
        fetch_url,
        ask_human,
        request_user_input,
        # request_decision never pauses (#5678). Not return_direct: after the ask the model
        # writes the turn's reply itself (what it did, what it is asking), so the operator
        # never gets one fixed line in place of the turn's real answer.
        request_decision,
        withdraw_decision,
        load_skill,
        show_component,
    ]
    tools.extend(build_restart_tools(restart_scheduler, restart_preflight))
    # GitHub read tools (PRs/issues/commits) moved to the first-party `github`
    # plugin (opt-in) — not everyone needs them. Enable with plugins.enabled: [github].
    # Notes tools now ship with the first-party `notes` plugin (ADR 0034 S4):
    # read_note / write_note / append_note over one shared markdown doc. Enabled
    # by default (the plugin manifest), so the agent gets them without a core list here.
    # A2A federation is the `delegate_to` tool over the delegate registry (ADR
    # 0025, plugins/delegates) — it replaced the env-var `peer_consult`/`peer_list`
    # tools, which were retired (delegate_to does a2a + openai + acp behind one tool
    # with a console panel). Nothing to wire here.
    # Outbound chat-channel tools (e.g. Discord) come from their plugins (ADR
    # 0018/0019) — an installed comms plugin registers its tools when a token is set;
    # nothing to wire here.
    if graph_config is not None:
        # Read-only self-config introspection (#2540). An agent could see neither its
        # own YAML (outside every fs fence) nor any merged view of it, so a
        # misconfiguration was indistinguishable from a bug — protoEngineer burned two
        # sessions on a board bound to the wrong repo. Enabled wherever a config is
        # available; `tools.disabled` turns it off for an instance that doesn't want it.
        from tools.config_tools import build_config_tools

        tools.extend(build_config_tools(graph_config))
        # Project onboarding (#2555) — bounded clone (`onboard_project`) + local
        # registration (`register_local_project`) within the operator-consented
        # `onboarding` space. Absent unless `onboarding.enabled`;
        # the factory returns [] when off, so a non-opted-in instance gets no
        # onboarding surface at all rather than a tool that only refuses.
        from tools.onboard_tools import build_onboard_tools

        tools.extend(build_onboard_tools(graph_config))
    if knowledge_store is not None:
        from runtime.state import STATE

        # Reload publishes the new store after constructing the graph. Resolve it
        # at invocation so tools cannot retain the previous instance's history.
        tools.extend(
            _build_memory_tools(
                knowledge_store,
                graph_config,
                background_mgr,
                history_store_getter=lambda: STATE.history_store,
                memory_store_getter=lambda: STATE.memory_store,
            )
        )
    if scheduler is not None:
        tools.extend(_build_scheduler_tools(scheduler))
    if inbox_store is not None:
        tools.extend(_build_inbox_tools(inbox_store))
    if tasks_store is not None:
        tools.extend(_build_task_tools(tasks_store))
    # ADR 0127 D6 — the per-chat operator directive ledger. Always bound: an approval the
    # operator gave must survive compaction whatever else is configured on.
    from tools.directive_tools import build_directive_tools

    tools.extend(build_directive_tools())
    # The agent's own console theme (ADR 0042): a preset, custom colors, or both. Always
    # bound — it writes only this agent's theme.json, which the operator can reset.
    from tools.theme_tools import build_theme_tools

    tools.extend(build_theme_tools())
    from graph.goals.verifiers import plugin_verifier_names

    _has_verifiers = bool(plugin_verifier_names())
    if goal_enabled or watches_enabled:
        tools.append(_build_list_verifiers_tool())  # discover registered verifiers before set_goal/create_watch
    if goal_enabled and _has_verifiers:
        tools.append(_build_set_goal_tool())  # ADR 0028 — agent owns a plugin-verified goal
        tools.append(_build_goal_plan_tool())  # goal loop — record running plan (retired <goal_plan>)
        tools.append(_build_abandon_goal_tool())  # goal loop — explicit give-up (retired <goal_unachievable>)
    if watches_enabled and _has_verifiers:
        # ADR 0067 — many concurrent supervised watches, gated by `watches.enabled` ALONE.
        # A watch is not a goal: it's verifier-only, keyed by its own id, and moved by an
        # external process, so binding it inside the goal-enabled group (as it was until
        # this change) coupled two unrelated dispositions — an instance that turned goal
        # mode off lost the watch tools it never asked to lose. Tool availability ONLY:
        # stored watches and the background poller are independent of both flags.
        tools.extend(_build_watch_tools())
    if self_config_enabled:
        # Guarded agent-owned config writes (config tools.self_config_enabled, default
        # off). Lead-agent only — no subagent build passes the flag, so a bounded subagent
        # can never reach the write path. The fence lives in the tool, not here, so the
        # refusal is legible to the model that tried it.
        tools.extend(_build_config_editor_tool())
    if getattr(graph_config, "tools_fleet_diagnostics_enabled", False):
        # Fleet diagnostics (ADR 0071 / #3170), default off. The adapter exposes only
        # read-only member logs and exact task-by-id inspection through the existing
        # authenticated fleet proxy; no operator/runtime mutation path is bound here.
        tools.extend(_build_fleet_diagnostics_tool())
        # Fleet read tools (ADR 0135 D8, #5534): the same read-only diagnostics gate, and the
        # hub only — a workspace member has no fleet of its own to report on.
        from graph.workspaces.manager import is_workspace_member

        if not is_workspace_member():
            from tools.fleet_supervision import build_fleet_supervision_tools

            tools.extend(build_fleet_supervision_tools())
    from tools.fleet_supervision import build_fleet_member_restart_tools

    tools.extend(build_fleet_member_restart_tools(graph_config))
    if getattr(graph_config, "tools_fleet_demo_enabled", False):
        # Demo-agent tools (#4609), default off (the setting lands in part 3 — read absent-safe).
        # create / configure / chat / delete / list, every op routed through the demo-stamp guard
        # (graph.fleet.demo.require_demo) so none can ever touch a real fleet member.
        tools.extend(_build_fleet_demo_tools(graph_config))
    if soul_edit_enabled:
        # ADR 0079/0081 — guarded self-authored persona (config soul.self_edit_enabled,
        # default off). Lead-agent only: no subagent build passes soul_edit_enabled, so
        # edit_soul never reaches a bounded subagent. reload_callback (server-injected)
        # makes the edit live on the next turn without tools/ importing server/.
        tools.extend(
            _build_soul_editor_tool(
                reload_callback,
                provenance_required=self_improvement_provenance_required,
            )
        )
    if skill_edit_enabled:
        tools.extend(_build_skill_editor_tools(provenance_required=self_improvement_provenance_required))
    # ADR 0054 — curation tools for the dream/distill subagents (read-only activity
    # + skill inventory + additive-only skill creation). Self-gate on STATE at call
    # time; present in the full set so the subagent allowlists can pick them up.
    tools.extend(_build_curation_tools(provenance_required=self_improvement_provenance_required))
    # Operator denylist (config ``tools.disabled``): drop named core tools without
    # editing this function. Applied last so it covers every branch above. (graph.agent
    # re-applies it over the FULL assembled set — extra/fs/late tools — post-assembly.
    # ``dropped`` collects the filtered-out tools for the operator catalog.)
    return drop_disabled_tools(tools, dropped)


# ── deferred tools (ADR 0005 #3) ──────────────────────────────────────────────

SEARCH_TOOLS_NAME = "search_tools"

# Tools always exposed to the model when deferral is on. The keyless core +
# delegation/workflow tools + the search meta-tool itself — enough to operate
# and to *discover* the rest. Everything else is deferred until searched.
DEFERRED_BASE_TOOL_NAMES = frozenset(
    {
        "current_time",
        "calculator",
        "web_search",
        "fetch_url",
        "ask_human",
        "request_user_input",
        # request_decision is a core HITL capability — never deferred, like its siblings:
        # the agent must be able to stop-and-ask without first searching for the tool.
        "request_decision",
        "withdraw_decision",
        "load_skill",
        "task",
        "task_batch",
        "run_workflow",
        "save_workflow",
        # ADR 0127 D6 — never deferred: the agent must be able to record an approval the
        # moment it is given and see/close the ledger without first searching for it.
        "record_directive",
        "list_directives",
        "fulfil_directive",
        "revoke_directive",
        SEARCH_TOOLS_NAME,
    }
)


def resolve_deferred_keep(configured_keep) -> set[str]:
    """Resolve the always-on tool set for deferral: the configured override (if
    any) else the built-in base. ``search_tools`` and the four directive tools
    (``DIRECTIVE_TOOL_NAMES``) are always kept, even against a configured override —
    without ``search_tools`` the agent could never load anything back, and a deferred
    directive tool would stop it recording or consulting an operator approval (ADR 0127 D6)
    until it first searched for the tool."""
    from tools.directive_tools import DIRECTIVE_TOOL_NAMES

    keep = {str(n) for n in (configured_keep or [])} or set(DEFERRED_BASE_TOOL_NAMES)
    keep.add(SEARCH_TOOLS_NAME)
    keep.update(DIRECTIVE_TOOL_NAMES)
    return keep


def _tool_summary(t) -> str:
    """First non-empty line of a tool's description, truncated."""
    desc = (getattr(t, "description", "") or "").strip()
    first = next((ln.strip() for ln in desc.splitlines() if ln.strip()), "")
    return (first[:119].rstrip() + "…") if len(first) > 120 else first


def build_search_tools_tool(all_tools, keep_names, held_names=()):
    """Build the ``search_tools`` meta-tool over the *deferred* tools.

    It keyword-matches the deferred tools (everything not in ``keep_names``) by
    name + description and returns matches as a backticked bulleted list. The
    ``ToolDeferralMiddleware`` reads those backticked names from the result and
    binds the matched tools on subsequent turns (progressive disclosure).

    ``held_names`` are ``tools.subagent_only`` tools (ADR 0117): listed only to a call
    running under a turn fence that names them (a background subagent on the lead graph),
    never to the lead, so deferral can still load them for the subagent that owns them.
    """
    from graph.fence_scope import current_fence

    keep = set(keep_names)
    held = set(held_names)
    full_catalog = [(t.name, _tool_summary(t)) for t in all_tools if getattr(t, "name", None) and t.name not in keep]

    def _render(pairs, header) -> str:
        lines = [header]
        for name, summary in pairs:
            lines.append(f"- `{name}` — {summary}" if summary else f"- `{name}`")
        return "\n".join(lines)

    @tool
    def search_tools(query: str = "", limit: int = 10) -> str:
        """Find and load additional tools by capability.

        Most tools are not shown up-front, to keep your working context focused.
        When your visible tools don't cover the task, call this with a few
        keywords describing what you need (e.g. "github pull request", "schedule
        reminder", "read notes panel"). Matching tools become available to call
        on your next step. Leave ``query`` empty to list every available tool.
        Returns a bulleted list of ``name — purpose``.
        """
        fence = set(current_fence())
        catalog = [(n, s) for n, s in full_catalog if n not in held or n in fence]
        if not catalog:
            return "No additional tools are available beyond the ones already shown."
        terms = (query or "").lower().split()
        lim = max(1, min(int(limit or 10), 50))
        if not terms:
            return _render(catalog[:lim], "All additional tools — now available to call:")
        scored = []
        for name, summary in catalog:
            hay = f"{name} {summary}".lower()
            score = sum(hay.count(term) for term in terms)
            if score:
                scored.append((score, name, summary))
        if not scored:
            return _render(
                catalog[:lim],
                f'No tool matched "{query}". Here are the available tools (now callable):',
            )
        scored.sort(key=lambda r: (-r[0], r[1]))
        shown = [(n, s) for _, n, s in scored[:lim]]
        return _render(shown, f'Found {len(shown)} tool(s) for "{query}" — now available to call:')

    return search_tools
