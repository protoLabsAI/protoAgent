"""Main LangGraph agent for protoAgent.

Builds the agent graph with middleware, tools, and subagent support.
Uses langchain's create_agent() with AgentMiddleware for the DeerFlow pattern.
"""

import logging
import re
import threading
import time
from typing import Annotated, Any

from langchain.agents import create_agent
from langchain.agents.middleware import ModelFallbackMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.constants import START
from langgraph.errors import GraphBubbleUp
from langgraph.prebuilt import InjectedState

from graph.config import LangGraphConfig
from graph.llm import RETRYABLE_STREAM_ERRORS, create_llm
from graph.middleware.quota_routing import account_for_model, is_blocked_for_model, quota_429, resolve_account
from graph.prompts import build_system_prompt, build_subagent_prompt
from graph.self_improvement import lead_skill_edit_allowed as _lead_skill_edit_allowed
from graph.middleware.audit import AuditMiddleware, NativeToolReceiptMiddleware
from graph.middleware.knowledge import KnowledgeMiddleware
from graph.middleware.memory import SessionSummaryMiddleware
from graph.middleware.message_capture import MessageCaptureMiddleware
from graph.state import ProtoAgentState
from graph.tool_renames import LEGACY_TOOL_RENAMES
from graph.subagents.config import SUBAGENT_REGISTRY, BackgroundSpawnRefused
from graph.tool_errors import return_tool_exceptions
from tools.lg_tools import SUBAGENT_DENIED_TOOLS, drop_disabled_tools, get_all_tools
from tools.session import _session_id_from

logger = logging.getLogger(__name__)

# Subagent tool-list compatibility only; remove once fleet plugins and configs
# have moved over (tracked on #4555). Never register these as tool aliases.
# The map itself lives in graph.tool_renames, shared with every other tool-list reader.
_SUBAGENT_TOOL_NAME_MIGRATIONS = LEGACY_TOOL_RENAMES
_SUBAGENT_TOOL_WARNINGS: set[tuple[str, str, str]] = set()


def _subagent_tool_warning(subagent: str, name: str, kind: str, message: str, *args) -> None:
    key = (subagent, name, kind)
    if key not in _SUBAGENT_TOOL_WARNINGS:
        _SUBAGENT_TOOL_WARNINGS.add(key)
        logger.warning(message, subagent, name, *args)


def _migrated_subagent_tool_names(sub_config) -> list[str]:
    names = []
    for name in sub_config.tools or []:
        replacement = _SUBAGENT_TOOL_NAME_MIGRATIONS.get(name)
        if replacement:
            _subagent_tool_warning(
                sub_config.name, name, "legacy",
                "[subagent] '%s' lists legacy tool '%s'; using '%s'. "
                "Update the source config or plugin tools list.",
                replacement,
            )
        names.append(replacement or name)
    return list(dict.fromkeys(names))


def _model_label(model) -> str:
    """A human-readable name for a chat-model instance (gateway clients expose
    ``model_name``; fall back to ``model``, then the class name)."""
    return getattr(model, "model_name", None) or getattr(model, "model", None) or model.__class__.__name__


def _provider_error_message(exc: BaseException) -> str:
    """The provider's own error text for ``exc``, redacted and bounded — "" on any failure.

    An Anthropic ``BadRequestError`` keeps the cause in ``body["error"]["message"]``
    (e.g. ``messages: text content blocks must be non-empty``); anything else falls back to
    ``str(exc)``. The text goes through ``safe_error_text`` so a log line or bus event never
    carries an echoed credential or an unbounded body (#5949).
    """
    try:
        message = None
        body = getattr(exc, "body", None)
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict) and error.get("message"):
                message = error["message"]
        if message is None:
            message = str(exc)
        from observability.error_text import safe_error_text

        return safe_error_text(message)
    except Exception:  # noqa: BLE001 — diagnostics must never break the failover
        return ""


def _describe_primary_error(exc: BaseException) -> str:
    """``<Class>: <message>``, or just ``<Class>`` when no message could be extracted."""
    message = _provider_error_message(exc)
    return f"{exc.__class__.__name__}: {message}" if message else exc.__class__.__name__


def _emit_fallback_event(
    primary_exc: Exception, fallback_model, index: int, skipped_blocked: list[str] | None = None
) -> None:
    """Publish ``model.fallback`` to the event bus (ADR 0039) — best-effort.

    The bus is server-owned; graph code reaches it through the plugin-host seam
    (``HOST.publish``), which is ``None`` outside a running server (tests, CLI).
    A missing or failing bus never touches the turn — the fallback already served it.

    ``skipped_blocked`` names any earlier fallbacks skipped because their account held a
    ``blocked`` window applying to their model (ADR 0122 D2) — so a reader can tell a clean
    failover from one that had to step over an exhausted subscription on the way.
    """
    try:
        from graph.plugins.host import HOST

        if HOST.publish is not None:
            HOST.publish(
                "model.fallback",
                {
                    "primary_error": primary_exc.__class__.__name__,
                    "primary_error_message": _provider_error_message(primary_exc),
                    "fallback_model": _model_label(fallback_model),
                    "fallback_index": index,
                    "skipped_blocked": list(skipped_blocked or []),
                },
            )
    except Exception:  # noqa: BLE001 — observability must never break the turn
        logger.exception("[routing] failed to publish model.fallback event")


# ── primary breaker (#5257) ─────────────────────────────────────────────────────
# A primary that is UNAVAILABLE (transport drop, timeout, first-token stall) costs its
# whole reconnect budget before the fallback runs: 3 x 120 s on a wedged gateway lane.
# Without memory, every call pays that again, so a multi-step workflow whose stages have
# 300-450 s budgets never reaches its fallback at all (Vera, 2026-11-13: 4.5 h with no
# completed review while the fallback was healthy). After one such failure the breaker
# routes calls for that primary straight to the fallbacks for a cool-off that doubles
# per consecutive trip; the first call after it expires probes the primary again.
# Process-wide, keyed by primary model name, because every subagent step builds its own
# middleware instance.
_BREAKER_BASE_S = 60.0
_BREAKER_MAX_S = 600.0
_breaker_lock = threading.Lock()
_breaker: dict[str, tuple[float, float, BaseException]] = {}  # name -> (open_until, cooloff, exc)


def _unavailable_errors() -> tuple[type[BaseException], ...]:
    # NOT bare TimeoutError: GatewayQueueTimeout subclasses it and means OUR in-flight
    # queue is congested, not that the primary is down (review on #5258). The stall and
    # SDK timeouts that do mean "unreachable" are named here explicitly.
    errors: tuple[type[BaseException], ...] = tuple(RETRYABLE_STREAM_ERRORS)
    try:  # pragma: no cover - trivial import guard
        import openai

        errors += (openai.APIConnectionError,)  # includes APITimeoutError
    except ImportError:  # pragma: no cover
        pass
    return errors


_UNAVAILABLE_ERRORS = _unavailable_errors()


def _is_unavailable(exc: BaseException) -> bool:
    """The primary could not be REACHED or went silent, as opposed to refusing the request
    (4xx, quota 429, context overflow), which another call to it may well pass."""
    from graph.llm_limiter import GatewayQueueTimeout

    return isinstance(exc, _UNAVAILABLE_ERRORS) and not isinstance(exc, GatewayQueueTimeout)


def _breaker_key(model) -> str:
    """The primary's name; a bare string IS the name (``_model_label`` would say ``str``)."""
    return model if isinstance(model, str) else _model_label(model)


def _breaker_open(name: str, now: float | None = None) -> BaseException | None:
    """The exception that tripped ``name``'s breaker while it is open, else None."""
    now = time.monotonic() if now is None else now
    with _breaker_lock:
        hit = _breaker.get(name)
    return hit[2] if hit and hit[0] > now else None


def _breaker_trip(name: str, exc: BaseException, now: float | None = None) -> float:
    now = time.monotonic() if now is None else now
    with _breaker_lock:
        prev = _breaker.get(name)
        cooloff = min(prev[1] * 2, _BREAKER_MAX_S) if prev else _BREAKER_BASE_S
        _breaker[name] = (now + cooloff, cooloff, exc)
    return cooloff


def _breaker_reset(name: str) -> None:
    with _breaker_lock:
        _breaker.pop(name, None)


def reset_primary_breakers() -> None:
    """Close every breaker (tests; an operator config reload)."""
    with _breaker_lock:
        _breaker.clear()


_ALL_FAILED = object()  # every fallback failed or was skipped


class ObservableModelFallbackMiddleware(ModelFallbackMiddleware):
    """langchain's ModelFallbackMiddleware with logging, event emission (#2956) and
    quota-aware routing (ADR 0122 D2/D4/D8, #4437).

    The upstream middleware fails over SILENTLY — a successful fallback is
    indistinguishable from a normal turn, so the operator's first clue of a
    degraded primary is a quality drop days later. Same retry semantics (try
    fallbacks in order, re-raise when all fail), plus two signals when a
    fallback actually serves the turn: a WARNING log line and a
    ``model.fallback`` bus event (ADR 0039) for plugins/telemetry.

    Quota-aware failover (ADR 0122), reading core's OWN usage store (D8) — never the board:

    - A fallback whose account holds a ``blocked`` window applying to its model is SKIPPED
      (logged, named in the event's ``skipped_blocked``) and the next one is tried (D2).
    - When a subscription-quota 429 has a fresh account-wide blocked window, only
      fallbacks on a DIFFERENT account are tried — a same-account fallback would hit the
      same exhausted quota, so it is skipped.
    - Unknown usage — no config/snapshot, a stale/unknown snapshot, an unresolvable account —
      fails over in exactly today's order (D4).

    Unlike the base class, a ``GraphBubbleUp`` (a HITL interrupt propagating
    out of the model call) is re-raised untouched — it is control flow, not a
    model failure, and must never trigger a fallback retry. All-fallbacks-fail
    (or every one skipped) re-raises the PRIMARY exception (the failure worth
    diagnosing), not the last fallback's.
    """

    def __init__(self, *models, config: LangGraphConfig | None = None, usage_store=None, names=None):
        super().__init__(*models)
        self._config = config
        self._usage_store = usage_store
        # The configured slot names, index-aligned with ``self.models``. The NAME is what
        # resolves an account — a built instance has its provider prefix stripped (see
        # resolve_account). Defaults to ``routing.fallback_models`` (the lead chain and every
        # inherited subagent tier build their instances from it in order); a subagent tier
        # PINNED to its OWN chain (ADR 0133 M5) passes ``names=`` so account resolution keys on
        # THAT chain's models rather than the global fallbacks.
        self._fallback_names = list(names if names is not None else (getattr(config, "routing_fallback_models", None) or []))

    def _store(self):
        if self._usage_store is not None:
            return self._usage_store
        from observability.usage_store import default_store

        return default_store()

    def _fallback_route(self, index: int, fallback_model) -> tuple[str | None, str]:
        name = self._fallback_names[index] if index < len(self._fallback_names) else _model_label(fallback_model)
        return resolve_account(name, self._config)

    def _fallback_plan(self, request, primary_exc: Exception):
        """``(ordered [(index, model)] to try, skipped_blocked labels)`` under the ADR 0122
        policy. Unknown accounts/usage fall through to today's order (D4)."""
        primary_account = account_for_model(request.model, self._config)
        store = self._store() if primary_account is not None else None
        # A native 429 may be a short throttle or a model-scoped limit. D2/D4
        # require fresh evidence before treating it as account-wide exhaustion.
        cross_account_only = (
            primary_account is not None
            and quota_429(primary_exc, native_oauth=True)
            and is_blocked_for_model(store, primary_account, None)
        )
        order: list[tuple[int, Any]] = []
        skipped_blocked: list[str] = []
        for i, fallback_model in enumerate(self.models):
            account, bare = self._fallback_route(i, fallback_model)
            if cross_account_only and account is not None and account == primary_account:
                logger.info(
                    "[routing] skipping same-account fallback[%d] %s on a quota 429 — account %s "
                    "shares the exhausted quota",
                    i,
                    _model_label(fallback_model),
                    primary_account,
                )
                skipped_blocked.append(_model_label(fallback_model))
                continue
            if account is not None:
                if store is None:
                    store = self._store()
                if is_blocked_for_model(store, account, bare):
                    logger.warning(
                        "[routing] skipping fallback[%d] %s — account %s is blocked for %s",
                        i,
                        _model_label(fallback_model),
                        account,
                        bare,
                    )
                    skipped_blocked.append(_model_label(fallback_model))
                    continue
            order.append((i, fallback_model))
        return order, skipped_blocked

    def _observe_fallback(
        self, primary_exc: Exception, fallback_model, index: int, skipped_blocked: list[str] | None = None
    ) -> None:
        logger.warning(
            "Fallback activated: primary failed (%s), using fallback[%d] %s%s",
            primary_exc.__class__.__name__,
            index,
            _model_label(fallback_model),
            f" (skipped blocked accounts: {', '.join(skipped_blocked)})" if skipped_blocked else "",
        )
        _emit_fallback_event(primary_exc, fallback_model, index, skipped_blocked)

    def _on_primary_failure(self, request, primary_exc: Exception) -> None:
        logger.warning(
            "Primary model failed, trying fallback models: %s",
            _describe_primary_error(primary_exc),
        )
        if self.models and _is_unavailable(primary_exc):
            name = _breaker_key(request.model)
            cooloff = _breaker_trip(name, primary_exc)
            logger.warning(
                "[routing] primary %s unavailable (%s) — routing straight to fallbacks for %.0fs (#5257)",
                name,
                _describe_primary_error(primary_exc),
                cooloff,
            )

    def wrap_model_call(self, request, handler):
        key = _breaker_key(request.model)
        tripped = _breaker_open(key) if self.models else None
        if tripped is not None:
            result = self._try_fallbacks(request, handler, tripped)
            if result is not _ALL_FAILED:
                return result
        try:
            result = handler(request)
        except GraphBubbleUp:
            raise
        except Exception as primary_exc:
            self._on_primary_failure(request, primary_exc)
            if tripped is not None:  # the fallbacks already failed this same call
                raise
            result = self._try_fallbacks(request, handler, primary_exc)
            if result is _ALL_FAILED:
                raise primary_exc
            return result
        _breaker_reset(key)
        return result

    def _try_fallbacks(self, request, handler, primary_exc):
        order, skipped_blocked = self._fallback_plan(request, primary_exc)
        for i, fallback_model in order:
            try:
                result = handler(request.override(model=fallback_model))
            except GraphBubbleUp:
                raise
            except Exception:  # noqa: BLE001 — try the next fallback
                continue
            self._observe_fallback(primary_exc, fallback_model, i, skipped_blocked)
            return result
        return _ALL_FAILED

    async def awrap_model_call(self, request, handler):
        key = _breaker_key(request.model)
        tripped = _breaker_open(key) if self.models else None
        if tripped is not None:
            result = await self._atry_fallbacks(request, handler, tripped)
            if result is not _ALL_FAILED:
                return result
        try:
            result = await handler(request)
        except GraphBubbleUp:
            raise
        except Exception as primary_exc:
            self._on_primary_failure(request, primary_exc)
            if tripped is not None:  # the fallbacks already failed this same call
                raise
            result = await self._atry_fallbacks(request, handler, primary_exc)
            if result is _ALL_FAILED:
                raise primary_exc
            return result
        _breaker_reset(key)
        return result

    async def _atry_fallbacks(self, request, handler, primary_exc):
        order, skipped_blocked = self._fallback_plan(request, primary_exc)
        for i, fallback_model in order:
            try:
                result = await handler(request.override(model=fallback_model))
            except GraphBubbleUp:
                raise
            except Exception:  # noqa: BLE001 — try the next fallback
                continue
            self._observe_fallback(primary_exc, fallback_model, i, skipped_blocked)
            return result
        return _ALL_FAILED


def _build_middleware(
    config: LangGraphConfig,
    knowledge_store=None,
    skills_index=None,
    extra_middleware=None,
    stable_sections=None,
    bound_tool_names: frozenset[str] | None = None,
    subagent_only: frozenset[str] = frozenset(),
    inbox_store=None,
    shell_first: frozenset[str] = frozenset(),
):
    middleware = []

    # Self-heal a thread left with a dangling tool_call (a tool that hung while
    # the user sent the next message, an interrupted turn, …) before anything
    # else touches the history — otherwise the provider 400s every later turn
    # ("insufficient tool messages following tool_calls"). No-op on a healthy
    # history, so it never affects a normal turn.
    from graph.middleware.tool_call_repair import ToolCallRepairMiddleware

    middleware.append(ToolCallRepairMiddleware())

    # End the turn after the `wait` tool runs (yield-and-resume instead of
    # busy-polling) — and end a goal-driven turn once its verifier passes, probed
    # (debounced) after each tool round (graph/middleware/goal_checkpoint.py). No-op on
    # any other turn.
    from graph.middleware.wait_yield import WaitYieldMiddleware

    middleware.append(WaitYieldMiddleware())

    # Break a no-progress tool loop (#1446) — the same tool + args returning the
    # same result over and over. Nudge once, then end the turn instead of spinning
    # to the recursion limit. No-op on any healthy/varied history.
    from graph.middleware.stall_guard import StallGuardMiddleware

    middleware.append(StallGuardMiddleware())

    # Round governance (#2710, ADR 0101 D8) — the stall guard's sibling for a
    # different failure: not a stuck loop, a LONG one. One re-grounding nudge at
    # N rounds (adherence decays with round count — the duplicate-card incident),
    # optional hard cap, and a goal-turn-only cap (#3957: an unsatisfiable goal spun
    # one turn for 130+ model calls). No-op until the soft threshold / a cap.
    from graph.middleware.round_governor import RoundGovernorMiddleware

    middleware.append(
        RoundGovernorMiddleware(
            nudge_after=getattr(config, "round_nudge_after", 25),
            hard_cap=getattr(config, "round_hard_cap", 0),
            goal_cap=getattr(config, "goal_max_rounds_per_turn", 0),
        )
    )

    # Mid-turn user steering (spike) — fold queued user input into the running
    # turn at the next model call, so a user can redirect ongoing work without
    # stopping the stream. No-op when nothing was injected this turn.
    from graph.middleware.steering import SteeringMiddleware

    middleware.append(SteeringMiddleware())

    # Outside messages (ADR 0003 amendment) — a note another session left with
    # `protoagent dm` is folded into the operator's live chat at the next model
    # call, as information only. No-op (no SQLite touch) when nothing is pending.
    if inbox_store is not None:
        from graph.middleware.outside_messages import OutsideMessageMiddleware

        middleware.append(OutsideMessageMiddleware(inbox_store))

    # Recover saved no-pause answers whose delivery turn never reached the agent.
    from graph.middleware.decision_context import DecisionContextMiddleware

    middleware.append(DecisionContextMiddleware())

    # Per-turn model override (per chat tab). Outermost wrap_model_call so the
    # PromptCache below sees the ACTUAL model when deciding caching. No-op unless
    # the turn carries state["model"].
    from graph.middleware.model_override import ModelOverrideMiddleware

    middleware.append(ModelOverrideMiddleware(config))

    # Trajectory writer (ADR 0102 S1, #2806) — one request/response ref event
    # per model call. Inside ModelOverride (real model) but OUTSIDE PromptCache:
    # the refs hash STORED message bytes so reconstruction joins the checkpoint;
    # the cache decoration is a wire concern (wire_capture's job).
    from graph.middleware.trajectory import TrajectoryMiddleware

    middleware.append(TrajectoryMiddleware())

    # Prompt caching + knowledge-context delivery (wrap_model_call). Added
    # first/outermost so the cache breakpoint lands on the stable system
    # prefix; KnowledgeMiddleware's context is delivered just after it.
    from graph.middleware.prompt_cache import PromptCacheMiddleware

    middleware.append(
        PromptCacheMiddleware(
            enabled=config.prompt_cache_enabled,
            ttl=config.prompt_cache_ttl,
            force=config.prompt_cache_force,
        )
    )

    # Tool results directly after their calls (view-only). A foreground delegate_to once
    # wrote room envelopes AHEAD of its ToolMessage, and a native Anthropic model rejects
    # that history on every later turn. Inside PromptCache (Trajectory, outside it, hashes
    # the STORED order), outside PromptCapture (which records what the model saw).
    from graph.middleware.tool_call_repair import ToolResultOrderMiddleware

    middleware.append(ToolResultOrderMiddleware())

    # Who is in this chat (#3049) — one system-SUFFIX line naming the delegates that
    # have spoken on this thread, so the lead knows who is already caught up and
    # prefers them for follow-ups. Awareness, never permission; no-op on a thread with
    # no room participants (every ordinary chat). Placed INSIDE PromptCache — a suffix
    # block never disturbs the prefix the cache anchors on — and OUTSIDE PromptCapture,
    # which must see the final prompt, cast line included.
    from graph.middleware.room_cast import RoomCastMiddleware

    middleware.append(RoomCastMiddleware(lead_name=getattr(config, "identity_name", "") or ""))

    # Private steering (best effort): the private exchange stays in the model's context,
    # labelled as a confidential operator note. View-only — the checkpoint never carries
    # the label — so, like the two above, it sits INSIDE Trajectory/PromptCache (Trajectory
    # hashes the STORED message bytes) and OUTSIDE PromptCapture (which records what the
    # model saw). No-op with private steering off or on a conversation with no private turn.
    from graph.middleware.private_label import PrivateNoteLabelMiddleware

    middleware.append(PrivateNoteLabelMiddleware())

    # Prompt snapshot capture (#2243) — records the EXACT system prompt each
    # model call received. After PromptCache and every prompt mutator above (the
    # ordering IS the correctness: it must see the final assembled system message,
    # and nothing downstream mutates the prompt). Best-effort; a capture failure
    # never touches the turn.
    if config.prompt_capture_enabled:
        from graph.middleware.prompt_capture import PromptCaptureMiddleware

        middleware.append(
            PromptCaptureMiddleware(
                retention_days=config.prompt_capture_retention_days,
                max_calls=config.prompt_capture_max_calls,
                stable_sections=stable_sections,
            )
        )

    # Fleet tracing: stamp the active Langfuse trace context onto each gateway
    # LLM call (extra_body.metadata existing_trace_id/parent_observation_id) so
    # the gateway's own Langfuse callback lands its generations in OUR trace.
    # Inside ModelOverride (it must stamp the ACTUAL per-tab model) and inside
    # PromptCache (whose locked [ModelOverride, PromptCache] wrapper order and
    # caching decisions stay untouched — this only copies extra_body). No-op
    # when tracing is disabled.
    from graph.middleware.trace_context import TraceContextMiddleware

    middleware.append(TraceContextMiddleware())

    # Enforcement gate first (outermost) so disallowed/rate-limited tool
    # calls are blocked before any execution. Opt-in via config.
    if config.enforcement_enabled and (config.enforcement_disallowed_tools or config.enforcement_rate_limits):
        from graph.middleware.enforcement import EnforcementMiddleware

        middleware.append(
            EnforcementMiddleware(
                disallowed_tools=config.enforcement_disallowed_tools,
                rate_limits=config.enforcement_rate_limits,
            )
        )

    # Per-turn subagent tool fence for detached background runs (#1639) — sits with
    # the enforcement gate (block before execution). Always on: it's a no-op unless
    # the turn's state carries `subagent_fence` (stamped only by the background fire
    # path for registry subagents), so ordinary turns pay one dict lookup.
    from graph.middleware.subagent_fence import SubagentFenceMiddleware

    middleware.append(SubagentFenceMiddleware())
    # Subagent-only tools (ADR 0117): hidden from and blocked for the lead's unfenced
    # passes; a fenced (background subagent) pass is left to the fence above.
    if subagent_only:
        from graph.middleware.subagent_only import SubagentOnlyMiddleware

        middleware.append(SubagentOnlyMiddleware(subagent_only))
    # Shell-first reads (``filesystem.shell_first``): the lead's model view loses
    # list_dir/find_files/search_files when run_command runs unapproved; subagents keep them.
    if shell_first:
        from graph.middleware.shell_first import ShellFirstMiddleware

        middleware.append(ShellFirstMiddleware(shell_first))

    # Unattended approval policy (ADR 0124 D5): allow / ask / never for a tool's approval
    # pause on a turn nobody is watching. Always on, and a no-op unless the turn driver
    # marked the invocation unattended, so an operator's turn pays one contextvar read.
    from graph.middleware.unattended_policy import UnattendedPolicyMiddleware

    middleware.append(UnattendedPolicyMiddleware(config))

    # Multimodal tool results (#1930) — a tool that opts in (via the
    # graph.multimodal sentinel envelope) can return an image the vision model
    # SEES as ToolMessage content blocks; on a text-only model it degrades to
    # the text part (optionally described via knowledge.image_describe_model).
    # Always on: inert for every ordinary tool (one startswith per result).
    from graph.middleware.multimodal_tool import build_multimodal_middleware

    middleware.append(build_multimodal_middleware(config))

    # One always-installed projection carries live commitments even without
    # knowledge or skills. Keep prior-session recall at its previous activation
    # boundary: restoring operational state must not silently enable memory.
    _skills_index = skills_index if config.skills_enabled else None
    recall_active = bool(config.knowledge_middleware and knowledge_store) or _skills_index is not None
    # ONE wiring (ADR 0108 D6/D8): every delivery knob — RAG top-k, namespace
    # scope, trust floor, the skill-index caps (~2% of the model window as chars,
    # 8KB when no window is reported, #2867) and the projected-context budget
    # (`context.budget_pct`) — is read off the config by
    # ProjectionOptions.from_config, the same reader the external runtime uses,
    # so the two paths cannot drift.
    from graph.projection import ProjectionOptions

    middleware.append(
        KnowledgeMiddleware(
            knowledge_store if config.knowledge_middleware else None,
            skills_index=_skills_index,
            prior_sessions_enabled=recall_active,
            options=ProjectionOptions.from_config(config),
            # …and the config itself, so the window-derived knobs can be
            # re-read against a per-chat model override (the graph is
            # compiled once, but each tab picks its own model).
            config=config,
            # The assembled tool surface, so the skill index can flag skills whose
            # declared tools this agent doesn't have (ADR 0060 amendment).
            bound_tool_names=bound_tool_names,
        )
    )

    # Runtime toolset changes (#2640), announced once to the next turn. ALWAYS on:
    # an agent that refuses work it can now do is a worse failure than a missed
    # injection, so this must not ride a switchable subsystem.
    #
    # Both this and KnowledgeMiddleware deliver via wrap_model_call
    # (request.override, ADR 0108 D2) — ephemeral, never checkpointed.
    # KnowledgeMiddleware is outer in the wrap_model_call chain so it strips
    # stale frames before ToolDelta appends its fresh note.
    from graph.middleware.tool_delta import ToolDeltaMiddleware

    middleware.append(ToolDeltaMiddleware())

    # Deferred-tool disclosure (ADR 0005 #3) — trims the per-call tool set to
    # base + agent-loaded. Opt-in; the search_tools meta-tool is added to the
    # tool list in create_agent_graph when this is on.
    if config.tools_deferred_enabled:
        from graph.middleware.tool_deferral import ToolDeferralMiddleware
        from tools.lg_tools import resolve_deferred_keep

        middleware.append(ToolDeferralMiddleware(resolve_deferred_keep(config.tools_deferred_keep)))

    if config.audit_middleware:
        middleware.append(AuditMiddleware())

    if config.memory_middleware:
        middleware.append(SessionSummaryMiddleware(knowledge_store, config=config))

    # In-history tool-result pruning (#2782, ADR 0101 D3/D4) — registered BEFORE
    # compaction on purpose: relief has an order (prune near-lossless, THEN
    # summarize lossy), and before_model hooks run in registration order, so a
    # pruning pass at 0.6 of the window often keeps the 0.8 valve from firing.
    if getattr(config, "pruning_enabled", True):
        from graph.middleware.tool_result_pruner import ToolResultPrunerMiddleware
        from graph.model_window import context_window_for

        try:
            _window = context_window_for(config)
        except Exception:  # noqa: BLE001 — no profile → the middleware's fixed fallback
            _window = None
        middleware.append(
            ToolResultPrunerMiddleware(
                max_input_tokens=_window,
                at_fraction=getattr(config, "pruning_at_fraction", 0.6),
                keep_messages=getattr(config, "pruning_keep_messages", 20),
                min_chars=getattr(config, "pruning_min_chars", 4000),
                # Same reason as KnowledgeMiddleware: the trigger is sized off the
                # window, so it has to follow a per-chat model override.
                config=config,
            )
        )

    # Context compaction — summarize old history near the context limit.
    # CountingSummarizationMiddleware adds a Prometheus compaction counter on top
    # of langchain's SummarizationMiddleware (ADR 0006 — proves the lever fires).
    if config.compaction_enabled:
        from graph.middleware.compaction import CountingSummarizationMiddleware

        from graph.model_window import context_window_for, context_window_for_turn

        summ_model = create_llm(config, model_name=_resolve_aux_model(config, config.compaction_model))
        keep = ("messages", config.compaction_keep_messages)
        ceiling = _compaction_ceiling(config)
        try:
            _window = context_window_for(config)
        except Exception:  # noqa: BLE001 — unknown window → the summarizer's own profile
            _window = None
        common = dict(
            model=summ_model,
            keep=keep,
            # Archive-first (#2784, ADR 0101 D5): the pre-compaction transcript
            # lands in the knowledge store before the rewrite is committed.
            knowledge_store=knowledge_store,
            # The fraction is of THIS turn's model's window (a per-chat model
            # override), not the summarizer's profile; the config model's window
            # is the default.
            window_resolver=lambda state: context_window_for_turn(config, state),
            default_window=_window,
            # A lower ceiling applied ONLY on background ``system:*`` threads (#4625):
            # the middleware OR-es it with the trigger per-thread, so scheduled wakes
            # compact early while chat threads are untouched. 0 = off.
            system_thread_max_tokens=_compaction_system_ceiling(config),
        )
        try:
            mw = CountingSummarizationMiddleware(
                trigger=compaction_trigger_clauses(config.compaction_trigger, ceiling), **common
            )
        except ValueError:
            # A `fraction:` trigger needs a context window and none is known (no
            # gateway entry, no langchain profile, no known family) — langchain
            # raises here. Fall back to the absolute ceiling alone, or a
            # message-count trigger when there is none, so compaction still runs
            # instead of taking down the whole graph at load.
            import logging

            fallback = ("tokens", ceiling) if ceiling else ("messages", max(config.compaction_keep_messages * 3, 60))
            logging.getLogger(__name__).warning(
                "[compaction] trigger %r needs a context window that %r lacks; falling back to %s:%d",
                config.compaction_trigger,
                config.model_name,
                *fallback,
            )
            mw = CountingSummarizationMiddleware(trigger=fallback, **common)
        middleware.append(mw)

    # Model routing / failover — retry on fallback models (same gateway).
    # Observable wrapper (#2956): the stock middleware fails over silently.
    #
    # The lead builds the configured primary separately. Coherence filtering may remove
    # that name, in which case ALL surviving entries remain fallbacks, including index 0.
    # Keep the resolved chain's indices so skip diagnostics agree with Settings.
    from graph.config import model_field_primary, role_chain
    from graph.model_roles import build_fallbacks

    fallback_names, fallbacks = build_fallbacks(
        "main", role_chain(config, "main"),
        lambda name: create_llm(config, model_name=name),
        primary_name=model_field_primary(config.model_name),
    )
    if fallbacks:
        middleware.append(ObservableModelFallbackMiddleware(*fallbacks, config=config, names=fallback_names))

    # Self-heal the other thread-bricking history defect (ADR 0097): a replayed
    # encrypted-reasoning blob the provider cannot verify — a cross-issuer replay
    # after a model swap, a rotated credential, a relay that doesn't really persist
    # reasoning state. Left alone it 400s every later turn in the thread.
    #
    # INSIDE the failover wrapper on purpose: a fallback attempt is exactly when a
    # thread's reasoning items meet an endpoint that didn't mint them, and the
    # failover middleware swallows each attempt's error and re-raises the PRIMARY
    # one — so from outside it, that 400 is invisible. Outside provider shaping, so
    # the retried request is still shaped for whichever model it lands on. No-op
    # unless that specific error actually fires.
    from graph.middleware.codex_reasoning_replay import CodexReasoningReplayRecoveryMiddleware

    middleware.append(CodexReasoningReplayRecoveryMiddleware())

    # A call cut off at the output limit is refused, never run on half its arguments.
    # Ahead of plugin middleware, so a plugin never sees the partial arguments either.
    from graph.middleware.cut_tool_call import CutToolCallMiddleware

    middleware.append(CutToolCallMiddleware())

    # Plugin-contributed middleware (ADR 0032) — appended after the core chain but
    # before MessageCapture, so their before/after-model + tool hooks run and the
    # turn is still captured. Each is already an instance (factories resolved in
    # agent_init); skip falsy entries (a factory may opt out by returning None).
    for mw in extra_middleware or []:
        if mw is not None:
            middleware.append(mw)

    # Empty-at-cap retry on the LEAD chat stack only when the operator opts in (ADR 0128
    # S3, #4875): a lead turn cut at the output cap or lost to a reasoning loop gets one
    # thinking-off retry. Off by default (Josh) — the chat lead is unchanged otherwise.
    # Before provider shaping, mirroring the subagent stack.
    if getattr(config, "empty_retry_lead", False):
        from graph.middleware.empty_at_cap import EmptyAtCapMiddleware

        middleware.append(EmptyAtCapMiddleware())

    middleware.extend(provider_shape_middleware(config))
    middleware.append(MessageCaptureMiddleware())
    # Innermost tool hook: policy short-circuits must never become receipts.
    if config.audit_middleware:
        middleware.append(NativeToolReceiptMiddleware())

    return middleware


def provider_shape_middleware(config) -> list:
    """Per-call native-OAuth wire shaping, innermost-last (ADR 0097).

    EVERY stack that sends a system prompt on a native-OAuth provider needs
    these, not just the lead agent: Anthropic's OAuth infra refuses traffic
    whose system prompt doesn't LEAD with the Claude Code identity line, and the
    Codex Responses backend rejects a system-role input item outright. The
    subagent stack built its own middleware list without them, so every
    delegation (task/task_batch, dream, distill, the QA tier) failed on both
    providers while the lead agent worked — the #2519 lesson at a different
    seam, which is why this now lives in ONE function both callers use.

    Appended AFTER every prompt-composing middleware so the transform sees the
    final system message, and trailed by the wire observer (#2527) so what the
    call actually carries is recorded rather than assumed.
    """
    # Always mounted: model overrides and fallback retries can change providers
    # after graph compilation. The dispatcher reads request.model's explicit
    # identity for EACH attempt and applies exactly one (or zero) transforms.
    from graph.middleware.provider_shape import ProviderShapeMiddleware

    out: list = [ProviderShapeMiddleware()]
    # Innermost observer (#2527): stash what each call ACTUALLY carries — after
    # the transforms above — so PromptCapture records wire-vs-composed divergence
    # instead of showing a prompt the wire never carried (#2519's invisibility).
    # Same gate as PromptCapture: no capture, no observer.
    if getattr(config, "prompt_capture_enabled", False):
        from graph.middleware.wire_capture import WirePromptCaptureMiddleware

        out.append(WirePromptCaptureMiddleware())
    return out


def _resolve_aux_model(config, specific: str | list[str] = "") -> str | None:
    """Pick the PRIMARY model for an auxiliary call: a specific override, else the
    shared ``routing.aux_model`` fast alias, else None (→ the main model).

    DEPRECATED (ADR 0133 M3): this collapses a role to its FIRST entry and drops the
    fallback tail, so it can never fail over. The harvest / facts / compaction seams now
    build their model through ``graph.model_roles.create_role_llm(config, role)``, which
    resolves the whole role chain and retries the next entry on a retryable provider error.
    Kept as a thin shim for the remaining single-model callers — the automatic-compaction
    middleware summarizer and ``create_aux_llm`` (which still want a scalar name to pass to
    ``create_llm``), and compaction's window-sizing, which needs just the primary id. New
    code should call ``create_role_llm`` (or ``graph.config.role_chain``), not this.

    Either candidate may be a scalar or an ADR 0133 role chain (a list) — both the
    ``specific`` override (compaction passes ``config.compaction_model``) and
    ``routing.aux_model`` are list-capable. The PRIMARY entry of the first non-empty chain
    is used. ``model_field_primary`` is what keeps a list value from raising on the old
    ``.strip()``."""
    from graph.config import model_field_primary

    for candidate in (specific, getattr(config, "aux_model", "")):
        primary = model_field_primary(candidate)
        if primary:
            return primary
    return None


def _incognito_from(state: Any) -> bool:
    """Whether the CURRENT turn is incognito, read from injected graph state (the
    same source ``_session_id_from`` uses — the tracing contextvar is not visible
    in tool bodies). Propagated onto spawned background jobs (ADR 0070) so their
    completions honor the no-memory-trail contract (ADR 0069 D3b)."""
    return bool(state.get("incognito")) if isinstance(state, dict) else False


def _turn_id_from(state: Any) -> str | None:
    """The id of the EMITTING assistant turn — the ``AIMessage`` carrying the tool
    calls (``messages[-1]`` at tool-execution time). Used as the fan-out batch key
    (#1766): every background job a single turn spawns (task_batch's N specs, or a
    lone ``task(run_in_background=True)``) shares this id, so their completions
    coalesce into ONE push-resume when the last member settles. Best-effort — returns
    ``None`` on any miss, so the job simply falls back to the singleton path (its own
    push-resume), same as before."""
    if not isinstance(state, dict):
        return None
    try:
        messages = state.get("messages") or []
        last = messages[-1] if messages else None
        # Only the AIMessage carrying tool calls is a valid turn key; a ToolMessage or
        # a bare AIMessage without tool_calls is not the fan-out's emitter.
        if last is not None and getattr(last, "tool_calls", None):
            return getattr(last, "id", None) or None
    except Exception:  # noqa: BLE001 — batch keying is best-effort; None → singleton path
        return None
    return None


def _auto_background_seconds() -> float:
    """Time budget (seconds) after which a *foreground* ``task`` delegation transparently
    detaches to the background (ADR 0051). ``BACKGROUND_AUTO_S`` env; 0 (default) = off."""
    import os

    try:
        return max(0.0, float(os.environ.get("BACKGROUND_AUTO_S", "0")))
    except ValueError:
        return 0.0


def _compaction_ceiling(config) -> int:
    """``compaction.max_tokens`` as a positive int, or 0 (no ceiling)."""
    try:
        return max(0, int(getattr(config, "compaction_max_tokens", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _compaction_system_ceiling(config) -> int:
    """``compaction.system_thread_max_tokens`` as a positive int, or 0 (no separate
    system-thread ceiling). Applied only on background ``system:*`` threads (#4625) —
    the middleware OR-es it with the trigger the same way ``max_tokens`` is."""
    try:
        return max(0, int(getattr(config, "compaction_system_thread_max_tokens", 0) or 0))
    except (TypeError, ValueError):
        return 0


def compaction_trigger_clauses(spec: str, ceiling: int = 0):
    """The langchain trigger for ``compaction.trigger`` plus the absolute
    ``compaction.max_tokens`` ceiling, OR-ed (a list of clauses fires when ANY is met),
    so the effective threshold is min(fraction × window, ceiling). Without a ceiling
    it is the parsed trigger alone, exactly as before."""
    trigger = _parse_compaction_trigger(spec)
    if not ceiling or trigger == ("tokens", ceiling):
        return trigger
    if trigger[0] == "tokens":
        return ("tokens", min(trigger[1], ceiling))
    return [trigger, ("tokens", ceiling)]


def _parse_compaction_trigger(spec: str):
    """Parse 'fraction:0.8' / 'tokens:120000' / 'messages:80' → langchain trigger tuple."""
    try:
        kind, _, val = spec.partition(":")
        kind = kind.strip().lower()
        if kind == "fraction":
            return ("fraction", float(val))
        if kind in ("tokens", "messages"):
            return (kind, int(val))
    except (ValueError, AttributeError):
        pass
    return ("fraction", 0.8)


class SubagentError(RuntimeError):
    """A subagent delegation failed hard (the subagent itself raised). The ``task``
    tool converts this into a ``status="error"`` ToolMessage so the console renders
    the delegation card as a failure (X) — not a green "done" wrapping an ``Error:``
    string (which read as success). ``task_batch`` reports it inline and continues."""


def _subagent_tools(sub_config, tool_map: dict) -> list:
    """Resolve a subagent's bound tools from its allowlist, hard-denying the lead-only interrupt
    tools (``SUBAGENT_DENIED_TOOLS`` — the answer-type HITL tools plus approval-type
    ``self_restart``) even if the config lists them. A subagent runs on a checkpointer-less
    graph, so any ``interrupt()``-based tool would fail opaquely mid-delegation — this is the
    enforced backstop to the convention that no subagent allowlist names them, so a fork can't
    enable one by editing a ``SubagentConfig.tools`` list."""
    blocked = [n for n in sub_config.tools if n in SUBAGENT_DENIED_TOOLS]
    if blocked:
        import logging

        logging.getLogger(__name__).warning(
            "[subagent] '%s' lists lead-only interrupt tool(s) %s — dropping them; a subagent "
            "can't resume a LangGraph interrupt (no checkpointer). Remove them from its tools list.",
            sub_config.name,
            blocked,
        )
    resolved = []
    for name in _migrated_subagent_tool_names(sub_config):
        if name in SUBAGENT_DENIED_TOOLS:
            continue
        if name not in tool_map:
            _subagent_tool_warning(
                sub_config.name, name, "missing",
                "[subagent] '%s' allowlisted tool '%s' is not bound on this host; skipping it.",
            )
            continue
        resolved.append(tool_map[name])
    return resolved


def _effective_subagent_tools(config, sub_config, tool_map: dict) -> list:
    """Allowlist first, then inherited reads, with policy applied to the final set."""
    from dataclasses import replace

    from graph.tool_access import inherited_read_tools

    names = _migrated_subagent_tool_names(sub_config)
    if names and getattr(sub_config, "inherit_read_tools", True):
        names.extend(t.name for t in inherited_read_tools(tool_map.values(), config))
    effective = replace(sub_config, tools=list(dict.fromkeys(names)))
    return _subagent_tools(effective, _policy_tool_map(config, sub_config.name, tool_map))


def _subagent_tool_names(sub_config, resolvable_names, *, config=None, lead_tools=()) -> list[str]:
    """Resolve detached names, retaining explicit grants to held tools."""
    names = {str(n) for n in resolvable_names}
    explicit = [n for n in _migrated_subagent_tool_names(sub_config) if n in names and n not in SUBAGENT_DENIED_TOOLS]
    inherited = _effective_subagent_tools(config, sub_config, {t.name: t for t in lead_tools})
    combined = dict.fromkeys([*explicit, *(t.name for t in inherited if getattr(t, "name", None))])
    return list(_policy_tool_map(config, sub_config.name, combined))


def _policy_tool_map(config, subagent_type: str, tool_map: dict) -> dict:
    """Apply built-in subagent policy gates before an allowlist resolves."""
    if subagent_type != "self-improve":
        return tool_map
    from graph.self_improvement import review_tool_names

    allowed = review_tool_names(config)
    return {name: tool for name, tool in tool_map.items() if name in allowed}


# A CLOSED fenced code block: an opening run of 3+ backticks or tildes at line start (up
# to 3 spaces of indent, optional info string), through a closing line of the same run or
# longer. An opener with no closer does not match, so it cannot swallow the prose after it.
_FENCED_BLOCK_RE = re.compile(
    r"^[ ]{0,3}(?P<fence>(?P<ch>[`~])(?P=ch){2,})[^`\n]*\n(?:.*?\n)??[ ]{0,3}(?P=fence)(?P=ch)*[ \t\r]*$",
    re.MULTILINE | re.DOTALL,
)

_BLOCKQUOTE_LINE_RE = re.compile(r"^[ ]{0,3}>[^\r\n]*", re.MULTILINE)
_QUOTED_SPAN_RE = re.compile(r'"[^"\r\n]*"|“[^”\r\n]*”')
# A fence opener left over once closed blocks are gone: it is UNCLOSED, so everything from
# it on stays fully scanned — quote/blockquote stripping must not reach inside it.
_UNCLOSED_FENCE_RE = re.compile(r"^[ ]{0,3}(?:`{3,}|~{3,})", re.MULTILINE)


def _prompt_missing_tools(prompt: str, lead_tool_names, sub_tool_names) -> list[str]:
    """Lead tool names a delegation PROMPT asks for that the subagent was never bound (#4327).

    Fail-fast scan: a subagent told to use a tool it doesn't have runs to completion and
    comes back "blocked" (a ``researcher`` asked for ``pdf_look``/``read_file`` it never got).
    A name is flagged only when it is BOTH (a) a real LEAD tool — matched as a whole
    identifier on a word boundary — and (b) absent from the subagent's resolved toolset.
    Alphabetic names can also be ordinary prose (including plugin/MCP names), so they
    require explicit backticks or call syntax: `` `calculator` `` or ``calculator(...)``.
    Structured names such as ``read_file`` match bare whole identifiers. A name the lead
    itself lacks is never flagged. Returned in first-mention order for stable messages.

    Closed fenced code blocks (``` … ``` / ``~~~ … ~~~``, any language tag) are skipped:
    they carry quoted DATA — JSON, logs, diffs — not a request to call a tool. Without
    that, a self-improvement review was refused because the finished goal's JSON record
    happened to name ``request_decision`` (#5677). Markdown blockquote lines and
    same-line closed double quotes (straight or curly) also carry data (#5799).
    Unclosed fences or quotes hide nothing — not even a closed quote or blockquote inside
    an unclosed fence (#5677); single backticks remain explicit references.
    """
    text = _FENCED_BLOCK_RE.sub("\n", prompt or "")
    unclosed = _UNCLOSED_FENCE_RE.search(text)
    head, tail = (text[: unclosed.start()], text[unclosed.start() :]) if unclosed else (text, "")
    head = _BLOCKQUOTE_LINE_RE.sub("", head)
    text = _QUOTED_SPAN_RE.sub(" ", head) + tail
    gap = {str(n) for n in lead_tool_names} - {str(n) for n in sub_tool_names}
    hits: list[tuple[int, str]] = []
    for name in gap:
        if not name:
            continue
        identifier = rf"\b{re.escape(name)}\b"
        if name.isalpha():
            identifier = rf"`{identifier}`|{identifier}\("
        m = re.search(identifier, text)
        if m:
            hits.append((m.start(), name))
    hits.sort()
    return [name for _pos, name in hits]


def _dispatch_tool_gap(
    config,
    subagent_type: str,
    prompt: str,
    tool_map: dict,
    lead_tool_names,
    *,
    background: bool = False,
    allow_missing_tools: bool = False,
) -> str | None:
    """Extend the prompt scan with the same inherited reads used by dispatch."""
    sub_config = SUBAGENT_REGISTRY.get(subagent_type)
    if not sub_config:
        return None
    if background:
        sub_names = _subagent_tool_names(sub_config, lead_tool_names, config=config, lead_tools=tool_map.values())
    else:
        resolved = _effective_subagent_tools(config, sub_config, tool_map)
        sub_names = [n for n in (getattr(t, "name", None) for t in resolved) if n]
    missing = _prompt_missing_tools(prompt, lead_tool_names, sub_names)
    if not missing:
        return None
    if allow_missing_tools:
        return (
            f"Warning: subagent '{subagent_type}' is missing tool(s) {', '.join(missing)}; "
            "dispatching with allow_missing_tools=true override. Its toolset is unchanged."
        )
    its = ", ".join(sorted(sub_names)) or "(none)"
    return (
        f"Not dispatched: subagent '{subagent_type}' does not have tool(s) "
        f"{', '.join(missing)} that the prompt asks for. Its tools: {its}. "
        "Do the step yourself, or pick a subagent that has them. If the prompt only "
        'mentions them without asking for them (e.g. "don\'t use X"), re-send it without '
        f"naming those tools. Write tools must be named in subagents.{subagent_type}.tools. "
        "If the prompt only mentions these tools as content, re-send with allow_missing_tools=true."
    )


def _visible_text_chars(msg) -> int:
    """Length of an ``AIMessage``'s VISIBLE text, excluding reasoning/thinking blocks.

    A str content is counted whole. A block-list content (the Anthropic / Responses
    shape) counts only genuine ``text`` parts and bare strings — ``thinking`` /
    ``redacted_thinking`` / ``reasoning`` blocks and ``tool_use`` blocks contribute
    nothing, so a reasoning-only completion reads as 0 visible characters (the signal
    ADR 0128 S0 wants to size). Never raises."""
    try:
        content = getattr(msg, "content", None)
        if isinstance(content, str):
            return len(content)
        if isinstance(content, list):
            total = 0
            for block in content:
                if isinstance(block, str):
                    total += len(block)
                elif isinstance(block, dict) and block.get("type") == "text":
                    total += len(str(block.get("text") or ""))
            return total
    except Exception:  # noqa: BLE001 — a malformed message must not kill the delegation
        return 0
    return 0


def _extract_subagent_usage(
    messages, *, subagent_type: str, fallback_model: str = "", profile: str | None = None
) -> list[dict]:
    """Per-model-call usage rows from a finished sub-graph's message list (#2872).

    One row per ``AIMessage`` carrying ``usage_metadata`` (LangChain stamps it on
    every model reply; ``stream_usage=True`` in graph/llm.py guarantees it on
    streamed calls too), in the shape the executor's turn accumulator already
    sums — ``{input_tokens, output_tokens, cache_read_input_tokens,
    cache_creation_input_tokens, cost_usd, model}`` — plus a ``subagent_type``
    tag so the accumulator can keep delegated calls out of the LEAD thread's
    context-window fill while still billing their spend. The model is the
    per-reply routed name when the gateway reports one, else ``fallback_model``
    (the pinned/aux resolution) — so a model-pinned subagent attributes to ITS
    model, not the lead's. Never raises: telemetry must never break a delegation.

    Each row also carries descriptive fields for the ADR 0128 output-budget
    measurement (#4875 S0); they are ADDITIVE telemetry, summed by nothing — every
    downstream reader (``observability.turn_telemetry.fold_usage_rows`` /
    ``telemetry_usage``, the A2A executor's usage accumulator) reads named keys via
    ``.get`` and ignores the rest:

    - ``profile`` — the highest-priority resolved profile name, else ``None``.
    - ``finish_reason`` — ``response_metadata['finish_reason']``, or the Anthropic
      ``stop_reason`` alias; ``None`` when neither is present.
    - ``text_chars`` — visible text length, reasoning blocks excluded (see
      :func:`_visible_text_chars`).
    - ``has_tool_calls`` — whether the reply carried any parsed tool call.
    - ``reasoning_tokens`` — ``usage_metadata['output_token_details']['reasoning']``
      when the gateway reports it, else ``None``.
    """
    from observability import pricing

    rows: list[dict] = []
    for msg in messages:
        try:
            if not isinstance(msg, AIMessage):
                continue
            usage = getattr(msg, "usage_metadata", None)
            if not isinstance(usage, dict) or not usage:
                continue
            # Prefix-tolerant: a response carrying a service tier reports
            # `{tier}_cache_read`, and reading the bare key alone records a real
            # cache read as zero (observability.pricing.cache_tokens).
            cache_read, cache_creation = pricing.cache_tokens(usage)
            row = {
                "input_tokens": int(usage.get("input_tokens", 0) or 0),
                "output_tokens": int(usage.get("output_tokens", 0) or 0),
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_creation,
            }
            model = (getattr(msg, "response_metadata", None) or {}).get("model_name") or fallback_model or "model"
            row["cost_usd"] = pricing.cost_usd(model, row)
            row["model"] = model
            row["subagent_type"] = subagent_type
            row["profile"] = profile
            # Descriptive-only fields (#4875 S0). A missing value is None, never a crash.
            rmeta = getattr(msg, "response_metadata", None) or {}
            row["finish_reason"] = rmeta.get("finish_reason") or rmeta.get("stop_reason") or None
            row["text_chars"] = _visible_text_chars(msg)
            row["has_tool_calls"] = bool(getattr(msg, "tool_calls", None) or [])
            details = usage.get("output_token_details")
            reasoning = details.get("reasoning") if isinstance(details, dict) else None
            row["reasoning_tokens"] = int(reasoning) if reasoning is not None else None
            rows.append(row)
        except Exception:  # noqa: BLE001 — a malformed message must not kill the delegation
            continue
    return rows


async def _emit_subagent_usage(usage_rows: list[dict]) -> None:
    """Surface a delegation's collected usage rows onto the parent turn's stream (#2872).

    Dispatched from the ``task``/``task_batch`` TOOL BODY as custom ``usage``
    events: the tool body runs under the lead graph's own callback context, so
    ``astream_events`` surfaces them reliably — unlike the sub-graph's model
    events, whose contextvar-propagated callbacks don't survive every delegation
    path. ``_run_turn_stream`` translates each into the same ``("usage", …)``
    frame the executor already accumulates, so the turn's models list, token
    sums, and cost_usd include delegated work. Best-effort: no run context
    (unit tests, the manual console runner) is not an error.
    """
    if not usage_rows:
        return
    try:
        from langchain_core.callbacks import adispatch_custom_event

        for row in usage_rows:
            await adispatch_custom_event("usage", dict(row))
    except Exception:  # noqa: BLE001 — telemetry must never break a turn
        import logging

        logging.getLogger(__name__).debug("[subagent] usage rows not dispatched to the turn stream", exc_info=True)


# Node-name suffixes `create_agent` gives middleware hooks that run ONCE per invocation
# (entry / exit), as opposed to once per model pass (`.before_model` / `.after_model`).
_RUN_ONCE_NODE_SUFFIXES = (".before_agent", ".after_agent")


def _subagent_recursion_limit(agent_graph: Any, max_turns: int) -> int:
    """The LangGraph ``recursion_limit`` that gives a subagent exactly ``max_turns`` tool rounds.

    ``max_turns`` caps tool rounds. That is what ``SubagentConfig`` documents, and what
    every subagent prompt promises the model ("hard stop at max_turns"). LangGraph's
    ``recursion_limit`` counts something else: super-steps, one per graph NODE executed,
    and ``create_agent`` compiles each middleware ``before_model`` / ``after_model`` hook
    into a node of its own. The old code passed ``max_turns`` through raw, which bought
    about half the promised rounds on a bare stack and about a third once #3199 added a
    ``before_model`` node. ``max_turns=4`` then hard-stopped right after its first tool
    result (#3510).

    The step costs are read from the COMPILED graph's node set rather than a constant,
    so a middleware added to the subagent stack later moves the budget with it instead
    of quietly shrinking it:

    - once per run: ``__start__`` and every ``*.before_agent`` / ``*.after_agent`` node;
    - per model pass: ``model``, every ``*.before_model`` / ``*.after_model`` node, and
      any node not recognised here (over-budgeting is safe; under-budgeting is the bug);
    - per tool round: one model pass plus ``tools``. Parallel tool calls in one round
      are a single super-step.

    ``max_turns`` rounds plus the answering pass fit exactly: a run completes only if it
    needs at most ``recursion_limit`` steps. The model call that would open round
    ``max_turns + 1`` still runs, since it might have been the answer. LangGraph lets one
    node past the limit execute before it raises (``stop = step + limit + 1``, checked
    before it knows nothing is left to run), so that round's tool calls execute too. The
    model never sees their results, though: the run hard-stops there and the caller
    salvages it as before. The raw budget had the same one-node overrun.
    """
    once = per_pass = 0
    has_tools = False
    for name in getattr(agent_graph, "nodes", None) or ():
        if name == "tools":
            has_tools = True
        elif name == START or name.endswith(_RUN_ONCE_NODE_SUFFIXES):
            once += 1
        else:
            per_pass += 1
    if not per_pass:
        # Not a compiled graph (a test double): budget a bare start + model + tools loop.
        once, per_pass, has_tools = 1, 1, True
    per_round = per_pass + (1 if has_tools else 0)
    return max(0, max_turns) * per_round + per_pass + once


async def _run_subagent(
    *,
    config,
    tool_map: dict,
    available_subagents: str,
    description: str,
    prompt: str,
    subagent_type: str,
    truncate: int | None = None,
    parent_task_id: str | None = None,
    usage_sink: list[dict] | None = None,
    session_id: str = "",
    ledger_session_id: str | None = None,
    ledger_task_id: str = "",
    turn_model: str = "",
    profile: str | None = None,
    incognito: bool = False,
) -> str:
    """Run a subagent delegation, recording the edge in the delegation ledger.

    The ledger wrapper lives on this seam because this is the ONE funnel every
    in-process delegation goes through — ``task``, ``task_batch``, and
    ``sdk.run_subagent`` (via ``run_manual_subagent``). Recording at the call sites
    instead would leave the next one that forgets unmeasured, which is precisely how
    CLI coding-agent runs stayed invisible to turn telemetry (#3015).

    The edge's ``cost_usd`` is the delegation's own model spend (#3565): the sum of the
    per-call rows ``_extract_subagent_usage`` prices — the same numbers the parent turn is
    billed through ``usage_sink`` (#2872) and Langfuse records on each generation. It is a
    per-edge VIEW of spend the parent turn already counts, so a rollup must never add
    ``delegations.cost_usd`` to ``turns.cost_usd`` for the same work. It is stored anyway
    because the ledger retains per-edge detail. ``turns`` includes orphan delegations
    with usage but no caller sink, bound collector, or inherited lead-graph billing
    context; delegations billed by a parent turn do not write a second row.

    ``cost_usd`` stays NULL — never ``0`` — when no model call reported usage (a provider
    or native-OAuth path that returns no ``usage_metadata``, or a delegation that failed
    before its first call): unknown is not free. Rows are collected even when the caller
    passed no ``usage_sink``, and the cost is recorded on the failure path too — rows are
    extracted in place, so a salvaged or raising run still bills what it spent.
    """
    from graph import delegation_usage, ledger

    rows: list[dict] = []
    with ledger.dispatch(
        to_kind="subagent",
        to_name=subagent_type,
        what=description,
        session_id=(ledger.current_session_id() or ledger_session_id) if ledger_session_id is not None else session_id,
        parent_task_id=parent_task_id or "",
        task_id=ledger_task_id,
        origin="task",
    ) as edge:
        try:
            return await _run_subagent_inner(
                config=config,
                tool_map=tool_map,
                available_subagents=available_subagents,
                description=description,
                prompt=prompt,
                subagent_type=subagent_type,
                truncate=truncate,
                parent_task_id=parent_task_id,
                usage_sink=rows,
                session_id=session_id,
                turn_model=turn_model,
                profile=profile,
                incognito=incognito,
            )
        finally:
            if usage_sink is not None:
                usage_sink.extend(rows)
            # A short-circuit `/<subagent>` / `/<workflow>` run has no lead-graph stream to
            # carry these rows to its turn's telemetry — it binds a collector instead (#3957).
            delegation_usage.note(rows)
            edge.cost_usd = _delegation_cost_usd(rows)
            if rows and usage_sink is None and not delegation_usage.is_collecting() and not delegation_usage.is_parent_billed():
                try:
                    import asyncio
                    import sys

                    from graph.subagent_model import resolve_subagent_model
                    from observability.turn_telemetry import fold_usage_rows, record_turn

                    models, usage, _ = fold_usage_rows(rows)
                    sub_config = SUBAGENT_REGISTRY.get(subagent_type)
                    requested = resolve_subagent_model(
                        config, subagent_type, turn_model,
                        pinned=getattr(sub_config, "model", "") or "",
                    )
                    failure = sys.exc_info()[1]
                    record_turn(
                        task_id=edge.id,
                        session_id=session_id,
                        state="cancelled" if isinstance(failure, asyncio.CancelledError) else (
                            "failed" if failure else "completed"
                        ),
                        models=models,
                        usage=usage,
                        cost_usd=edge.cost_usd,
                        llm_calls=len(rows),
                        requested_model=requested or "",
                        publish_usage_event=False,
                        error=str(failure) if failure else "",
                    )
                except Exception:  # noqa: BLE001 — telemetry must never break a delegation
                    logger.exception("[telemetry] failed to record subagent %s", subagent_type)


def _delegation_cost_usd(rows: list[dict]) -> float | None:
    """Total priced spend across a delegation's usage rows, or None when unknown.

    None when no row carries a numeric ``cost_usd`` — nothing reported usage, so the
    ledger records the cost as unknown rather than a confident ``0`` that would make an
    unmeasured delegation look free (see ``graph/ledger.py::record_delegation``).
    """
    costs = [float(r["cost_usd"]) for r in rows if isinstance(r.get("cost_usd"), (int, float))]
    return round(sum(costs), 6) if costs else None


async def _run_subagent_inner(
    *,
    config,
    tool_map: dict,
    available_subagents: str,
    description: str,
    prompt: str,
    subagent_type: str,
    truncate: int | None = None,
    parent_task_id: str | None = None,
    usage_sink: list[dict] | None = None,
    session_id: str = "",
    turn_model: str = "",
    profile: str | None = None,
    incognito: bool = False,
) -> str:
    """Run a single subagent delegation and return its output text.

    Shared by the single ``task`` tool and the concurrent ``task_batch`` tool.
    ``truncate`` (chars) bounds the returned body so a wide fan-out can't blow
    the parent context; ``None`` means unbounded (single-task path).
    ``parent_task_id`` is the delegating ``task``/``task_batch`` tool-call id; when
    set, every event the subagent emits is tagged with it so the console can nest
    the subagent's own tool cards under the delegation card.
    ``usage_sink`` (when given) receives one usage row per model call the
    sub-graph made — extended IN PLACE as soon as the sub-graph settles, so rows
    already collected survive a later failure — letting the callers bill
    delegated work to the parent turn's telemetry (#2872).
    """
    sub_config = SUBAGENT_REGISTRY.get(subagent_type)
    if not sub_config:
        return f"Error: Unknown subagent '{subagent_type}'. Available: {available_subagents}"

    # Bare dispatch (`/dream`, scheduled `schedule_task "/dream"`) arrives with an
    # EMPTY user message — OpenAI-compat gateways reject empty content, and when
    # they don't the model stalls. Self-contained subagents declare a
    # `default_prompt`; substituting it HERE covers every dispatch path (slash,
    # scheduler, task/task_batch, console) at one seam. A subagent without one
    # keeps the empty prompt passing through unchanged.
    if not (prompt or "").strip() and getattr(sub_config, "default_prompt", ""):
        prompt = sub_config.default_prompt

    sub_tools = _effective_subagent_tools(config, sub_config, tool_map)
    if not sub_tools and getattr(sub_config, "tools", None):
        # The subagent DECLARED tools and none resolved — a misconfiguration
        # (denylisted / not bound on this instance), not a text-only design.
        return f"Error: No tools available for subagent '{subagent_type}'."
    # A subagent whose config declares tools=[] is a deliberate TEXT-ONLY
    # transform (edit/summarize/classify passes) — legal, and load-bearing for
    # model-pinned passes whose backing lane rejects tools-bearing requests
    # (e.g. a creative-tuned vLLM lane with supports_function_calling: false).
    # The agent below runs with an empty toolset: one model call, text out.

    # Subagent model (#3944, graph/subagent_model.py): the subagent's own pinned
    # model → the delegating turn's model override → routing.aux_model → main model.
    from graph.generation_profile import resolve_profile
    from graph.subagent_model import resolve_subagent_model, subagent_pin_chain

    sub_model = resolve_subagent_model(config, subagent_type, turn_model, pinned=getattr(sub_config, "model", "") or "")
    # ADR 0133 M5: a tier PINNED to a multi-model chain fails over across its OWN models on a
    # retryable provider error. The pin wins precedence (resolve_subagent_model agrees), so its
    # PRIMARY is both the model the window/telemetry below describe AND the one handed to
    # create_agent — a real BaseChatModel, so create_agent can `bind_tools` onto it for a
    # tool-bearing subagent. The chain's FALLBACK entries ride the same
    # ObservableModelFallbackMiddleware the lead chain uses (built from `pin_chain[1:]` below),
    # NOT a Runnable-only chain model — that would have no `bind_tools` and fail the delegation
    # before any 429 failover ran. Every other resolution keeps today's single model, and where
    # the tier INHERITS (no pin) the MAIN chain's fallbacks still apply via that middleware.
    pin_chain = subagent_pin_chain(config, getattr(sub_config, "model", "") or "")
    if pin_chain:
        sub_model = pin_chain[0]

    sub_profile = getattr(sub_config, "profile", "") or ""
    resolved_profile = resolve_profile(config, call=profile, subagent=sub_profile)
    # The highest defined layer names this merged profile for usage attribution.
    profiles = getattr(config, "model_profiles", None) or {}
    profile_name = next(
        (name.strip() for name in (profile, sub_profile) if isinstance(name, str) and name.strip() in profiles),
        None,
    )
    profile_kwargs = {"profile": resolved_profile} if not resolved_profile.empty else {}
    sub_llm = create_llm(config, model_name=sub_model, **profile_kwargs)

    # Subagents do real work (tool calls), so the enforcement rail (ADR 0003) should
    # cover them too — not just the lead agent. Mirror the lead's gate so a disallowed/
    # rate-limited tool is blocked inside a delegation. (Per-instance limiter: each
    # subagent run gets its own window — a per-delegation cap, not a shared budget.)
    # TraceContextMiddleware mirrors the lead chain too: the subagent's gateway LLM
    # calls join the SAME Langfuse trace (nested under the subagent boundary span).
    from graph.middleware.trace_context import TraceContextMiddleware

    # Multimodal tool results (#1930) mirror the lead chain too — otherwise an
    # opt-in tool called inside a delegation would leak its raw base64 envelope
    # into the subagent's context. Vision only when the delegation runs on the
    # MAIN model (`sub_model is None`): `model.vision` describes that model, and
    # an aux/per-subagent override may be text-only — those degrade to text.
    from graph.middleware.multimodal_tool import build_multimodal_middleware

    # Prompt caching mirrors the lead stack (#2778, ADR 0101 D1): a subagent's
    # system prompt is static per build, so every `task`/`task_batch` delegation
    # paying full uncached input on it was free money left on the table — repeat
    # delegations to the same subagent type (and every call inside one
    # delegation's tool loop) now read the prefix from cache. Same knobs as the
    # lead; the middleware's own denylist/zero-activity watchers apply per model.
    from graph.middleware.prompt_cache import PromptCacheMiddleware
    from graph.middleware.tool_call_repair import ToolResultOrderMiddleware

    sub_middleware = [
        TraceContextMiddleware(),
        PromptCacheMiddleware(
            enabled=getattr(config, "prompt_cache_enabled", True),
            ttl=getattr(config, "prompt_cache_ttl", "5m"),
            force=getattr(config, "prompt_cache_force", False),
        ),
        # A subagent can delegate_to as well — same view-only tool-result ordering.
        ToolResultOrderMiddleware(),
        AuditMiddleware(),
        build_multimodal_middleware(config, vision=(sub_model is None and getattr(config, "model_vision", False))),
    ]
    if not resolved_profile.empty:
        from graph.middleware.profile_phase import ProfilePhaseMiddleware

        final_name = getattr(sub_config, "final_profile", "") or ""
        final_profile = resolve_profile(config, call=final_name, subagent=sub_profile) if final_name else None
        sub_middleware.insert(0, ProfilePhaseMiddleware(
            config, model_name=sub_model, explore_profile=resolved_profile,
            explore_name=profile_name, explore_client=sub_llm,
            final_profile=final_profile if final_profile and not final_profile.empty else None,
        ))
    # The delegating turn's tool fence (#1639/#2972): a fenced turn that may call
    # `task` must not reach a wider toolset through the delegation. The subagent runs
    # under (its allowlist ∩ the parent's fence) — deny-all when they don't overlap —
    # read from the scope SubagentFenceMiddleware opens around the parent's `task` call
    # (graph/fence_scope) and enforced by the same middleware on the sub-graph.
    from graph.fence_scope import current_fence
    from graph.middleware.subagent_fence import SubagentFenceMiddleware, intersect_fences

    _parent_fence = current_fence()
    sub_fence = intersect_fences([t.name for t in sub_tools], _parent_fence) if _parent_fence else []
    if sub_fence:
        sub_middleware.append(SubagentFenceMiddleware())
    # In-history tool-result pruning (#3576) — the lead stack has had it since #2782; a
    # delegation had NO relief valve, and a review finder whose whole job is reading files
    # accumulated raw results until the provider refused the call (ContextWindowExceeded,
    # 7 of 8 panels on one PR). Same knobs as the lead; the window is the SUBAGENT model's.
    from graph.model_window import context_window_for_slot

    try:
        # The SUBAGENT model's window, on ITS route: `<provider>:<model>` names another
        # gateway, and only that gateway reports the window (review on #3577).
        sub_window: int | None = context_window_for_slot(config, sub_model)
    except Exception:  # noqa: BLE001 — no window → the pruner's fixed fallback, no context note
        sub_window = None
    if resolved_profile.context_budget is not None:
        sub_window = min(sub_window, resolved_profile.context_budget) if sub_window is not None else resolved_profile.context_budget
    if getattr(config, "pruning_enabled", True):
        from graph.middleware.tool_result_pruner import ToolResultPrunerMiddleware

        sub_middleware.append(
            ToolResultPrunerMiddleware(
                max_input_tokens=sub_window,
                at_fraction=getattr(config, "pruning_at_fraction", 0.6),
                keep_messages=getattr(config, "pruning_keep_messages", 20),
                min_chars=getattr(config, "pruning_min_chars", 4000),
            )
        )
    if getattr(config, "prompt_capture_enabled", False):
        # #2388 P3: subagent prompts were invisible (P1 was main-loop only).
        # Registered after PromptCache (same ordering rule as the lead stack) so
        # the capture sees the final assembled system message; the whole prompt
        # still captures as the stable half with a single labeled section, and
        # rows nest under the delegating tool-call id rather than the turn's task_id.
        from graph.middleware.prompt_capture import PromptCaptureMiddleware

        _sub_prompt = build_subagent_prompt(subagent_type)
        sub_middleware.append(
            PromptCaptureMiddleware(
                retention_days=getattr(config, "prompt_capture_retention_days", 30),
                max_calls=getattr(config, "prompt_capture_max_calls", 5000),
                stable_sections=[{"label": f"{subagent_type} system prompt", "chars": len(_sub_prompt)}],
                parent_task_id=parent_task_id or "",
                subagent_type=subagent_type,
            )
        )
    if getattr(config, "enforcement_enabled", False) and (
        config.enforcement_disallowed_tools or config.enforcement_rate_limits
    ):
        from graph.middleware.enforcement import EnforcementMiddleware

        sub_middleware.insert(
            0,
            EnforcementMiddleware(
                disallowed_tools=config.enforcement_disallowed_tools,
                rate_limits=config.enforcement_rate_limits,
            ),
        )
    # Model routing / failover mirrors the lead chain (#2995). Without it a
    # subagent's primary-model error fails the whole delegation, while the lead
    # would have transparently retried on the configured fallbacks — the failover
    # chain covered only `_build_middleware()`, never `task()`/`task_batch()`.
    # Appended before the provider-shape dispatcher so a cross-provider
    # fallback retry still runs through the native-OAuth wire shaping.
    #
    # ADR 0133 M5: a tier PINNED to a multi-model chain fails over across its OWN chain
    # (`pin_chain[1:]`) through this SAME observable wrapper — the fallbacks ride the
    # request's tools/system prompt, so none of them needs `bind_tools`. Every other tier (a
    # scalar pin, or an inherited tier with no pin) uses routing.fallback_models, exactly as
    # before. The fallback names are passed so quota/account routing keys on the chain's OWN
    # models, not the global fallbacks. No-op when the resolved fallback set is empty — the
    # subagent stack is then unchanged.
    sub_fallback_names = pin_chain[1:] if len(pin_chain) > 1 else list(config.routing_fallback_models or [])
    from graph.model_roles import build_fallbacks

    sub_fallback_names, sub_fallbacks = build_fallbacks(
        f"subagent:{subagent_type}", [sub_model, *sub_fallback_names],
        lambda name: create_llm(config, model_name=name, **profile_kwargs),
    )
    if sub_fallbacks:
        sub_middleware.append(
            ObservableModelFallbackMiddleware(*sub_fallbacks, config=config, names=list(sub_fallback_names))
        )
    # Same history self-heal as the lead stack, in the same slot: a delegation
    # replays the subagent's own thread, so a rejected reasoning blob bricks it the
    # same way. See the lead chain for why this sits inside the failover wrapper.
    from graph.middleware.codex_reasoning_replay import CodexReasoningReplayRecoveryMiddleware

    sub_middleware.append(CodexReasoningReplayRecoveryMiddleware())
    # One thinking-off retry when a turn ended the loop with no tool call and almost no
    # text because it hit the output cap or spent itself thinking (ADR 0128 S3, #4875).
    # On EVERY subagent, and BEFORE the completion guard below so the guard's after_model
    # runs first and defers salvage-eligible turns here. Both share contract knowledge
    # and guard-note state, so exhausted salvage resumes bounded contract recovery.
    from graph.middleware.completion_guard import CompletionRecovery
    from graph.middleware.empty_at_cap import EmptyAtCapMiddleware

    delivered = sub_config.delivered() if hasattr(sub_config, "delivered") else None
    recovery = CompletionRecovery(delivered)
    sub_middleware.append(EmptyAtCapMiddleware(recovery=recovery))
    # A subagent that owes a recognisable deliverable is continued when a turn ends
    # the loop without it, instead of being reported "completed" on a sentence of
    # intent (#3552). Nothing declared, no middleware — the stack is then unchanged.
    if delivered is not None:
        from graph.middleware.completion_guard import CompletionGuardMiddleware, missing_markers

        sub_middleware.append(
            CompletionGuardMiddleware(
                delivered=delivered,
                recovery=recovery,
                contract=sub_config.nudge_contract(),
                prompt_markers=getattr(sub_config, "completion_prompt_markers", ()) or (),
                max_turns=sub_config.max_turns,
                context_window=sub_window,
            )
        )
    # Native-OAuth wire shape — LAST, so the transform sees the final system
    # message (and sits inside PromptCapture above). Without these, a Claude/
    # ChatGPT-subscription instance could chat but every delegation failed:
    # anthropic-oauth refuses a prompt with no identity line, and the Codex
    # backend rejects the system-role item this stack emits.
    sub_middleware.extend(provider_shape_middleware(config))
    from graph.middleware.cut_tool_call import CutToolCallMiddleware

    sub_middleware.append(CutToolCallMiddleware())  # as on the lead stack
    # Keep receipt capture inside subagent fences and result transformations.
    sub_middleware.append(NativeToolReceiptMiddleware())

    sub_system_prompt = build_subagent_prompt(subagent_type)
    subagent = create_agent(
        model=sub_llm,
        tools=sub_tools,
        middleware=sub_middleware,
        system_prompt=sub_system_prompt,
        state_schema=ProtoAgentState,
    )

    # Tag every event the subagent emits with the parent delegation's tool-call id.
    # LangChain propagates config metadata to all child runs, so the subagent's own
    # tool frames carry `parent_task_id` — letting the console nest them under the
    # `task` card BY ID rather than by frame ordering (the delegation runs detached
    # via ensure_future, so its on_tool_end races AHEAD of these child frames).
    # `max_turns` counts TOOL ROUNDS; LangGraph's recursion_limit counts graph steps, and
    # each round costs one step per node the compiled stack runs. Never pass it raw (#3510).
    sub_run_config: dict[str, Any] = {
        "recursion_limit": _subagent_recursion_limit(subagent, sub_config.max_turns),
    }
    if parent_task_id:
        sub_run_config["metadata"] = {"parent_task_id": parent_task_id}

    try:
        # Stream values (not ainvoke) so the last state survives a recursion-limit
        # stop: every subagent prompt promises "hard stop at max_turns: return what
        # you have", but ainvoke() RAISES GraphRecursionError and loses the run —
        # a finder that read one file too many failed its whole panel step (seen
        # live: ADR 0078 shadow reviews on protoContent, GRAPH_RECURSION_LIMIT).
        # max_turns is a budget, not a bomb: on the limit, salvage the transcript.
        from langgraph.errors import GraphRecursionError

        from graph.turn_liveness import note_progress
        from observability import tracing

        result: dict[str, Any] = {}
        hard_stop = False
        # Boundary span (fleet tracing): the subagent's tool/LLM observations
        # nest under one `subagent:<type>` node in the current trace instead of
        # scattering across the session span. No-op when tracing is disabled;
        # exceptions (incl. GraphRecursionError salvage) pass through unchanged.
        with tracing.trace_span(
            f"subagent:{subagent_type}",
            metadata={"description": description, "parent_task_id": parent_task_id or ""},
            as_type="agent",
        ):
            try:
                from graph.tool_receipts import observe_subagent_context

                observe_subagent_context(
                    prompt=prompt, system_prompt=sub_system_prompt, subagent_type=subagent_type,
                    tools=sub_tools, fence=sub_fence,
                    enforcement={
                        "enabled": bool(getattr(config, "enforcement_enabled", False)),
                        "disallowed_tools": config.enforcement_disallowed_tools,
                        "rate_limits": config.enforcement_rate_limits,
                    },
                )
                async for state in subagent.astream(
                    {
                        "messages": [{"role": "user", "content": prompt}],
                        "session_id": session_id,
                        # The parent turn's incognito flag rides onto the sub-graph's
                        # state (ADR 0069 D3b): the in-graph `task` path seeds a fresh
                        # sub-graph, so without this a memory_save/knowledge_ingest run
                        # by a delegated subagent during an incognito chat would read no
                        # flag and write memory the chat was meant to leave no trace of.
                        # Set only when true, so ordinary turns stay byte-for-byte as before.
                        **({"incognito": True} if incognito else {}),
                        **({"subagent_fence": sub_fence} if sub_fence else {}),
                    },
                    config=sub_run_config,
                    stream_mode="values",
                ):
                    result = state
                    # One completed super-step (a model call or a tool round) — the
                    # liveness a `/<workflow>` step reports to the turn's stall guard
                    # (#3940). Silent while wedged inside one call, by design.
                    note_progress(subagent_type)
            except GraphRecursionError:
                hard_stop = True

        messages = result.get("messages", [])

        # Bill the delegation's model calls to the parent turn (#2872): the
        # sub-graph is its own `create_agent`, so its usage never reliably reaches
        # the parent executor's accumulator through the stream. Each AIMessage in
        # the final state carries its call's `usage_metadata` — extract rows NOW,
        # in place, so a GraphRecursionError salvage still bills and rows survive
        # any failure below.
        if usage_sink is not None:
            usage_sink.extend(
                _extract_subagent_usage(
                    messages,
                    subagent_type=subagent_type,
                    fallback_model=sub_model or getattr(config, "model_name", ""),
                    profile=profile_name,
                )
            )

        # The delegation's answer is the subagent's last AIMessage with content —
        # not "any message with content" (which could surface a raw tool dump) and
        # not gated on a fragile startswith("Error") text sniff (which discarded a
        # legitimate answer that opened with "Error"). Hard failures already raise
        # SubagentError below, so they never reach here.
        body = None
        for msg in reversed(messages):
            if isinstance(msg, AIMessage) and msg.content:
                # `.text` flattens Responses-API content blocks (openai-codex, ADR 0097)
                # to a string; a plain string passes through unchanged.
                body = msg.content if isinstance(msg.content, str) else msg.text
                break

        def _completion(verdict: str) -> None:
            # The guard's outcome as fields on the delegation's ledger row (#4726), not only
            # as the text prefix below: countable, and measurable after the fact.
            from graph import ledger
            from graph.middleware.completion_guard import nudges_sent

            ledger.note_completion(ledger.current_edge_id() or "", verdict, nudges=nudges_sent(messages))

        if body is None:
            if hard_stop:
                _completion("partial")
                return (
                    f"[{subagent_type} hard-stopped at max_turns: {description}] -- no salvageable "
                    "output; treat this lane as a Gap, not a verdict."
                )
            if delivered is not None:
                # No output at all is the emptiest way to end without the deliverable.
                _completion("incomplete")
                return (
                    f"[{subagent_type} ended without its deliverable: {description}] -- no output "
                    "produced; treat this lane as a Gap, not a verdict."
                )
            _completion("")
            return f"[{subagent_type} completed: {description}] -- no output produced."

        # Judged on the whole answer: a fan-out's `truncate` may cut the deliverable off.
        missing_deliverable = delivered is not None and (
            not delivered(body)
            or bool(missing_markers(getattr(sub_config, "completion_prompt_markers", ()), prompt, body))
        )
        if truncate is not None and len(body) > truncate:
            body = body[:truncate] + f"\n\n…[truncated to {truncate} chars]"

        if hard_stop:
            _completion("partial")
            return (
                f"[{subagent_type} hard-stopped at max_turns: {description} — PARTIAL output; "
                f"unverified remainder is a Gap]\n\n{body}"
            )
        if missing_deliverable:
            # The guard's nudges did not rescue it. Say so: "completed" over a run
            # that never produced its deliverable is how a dead lane passed for a
            # clean one (#3552).
            _completion("incomplete")
            return (
                f"[{subagent_type} ended without its deliverable: {description} — INCOMPLETE output; "
                f"treat this lane as a Gap, not a verdict]\n\n{body}"
            )
        _completion("complete" if delivered is not None else "")
        return f"[{subagent_type} completed: {description}]\n\n{body}"
    except Exception as e:
        # Surface a hard subagent failure as a tool ERROR (X) rather than a green
        # "done" wrapping an "Error:" string. Callers (``task``/``task_batch``)
        # turn this into a status="error" ToolMessage or an inline batch error line.
        raise SubagentError(f"Subagent '{subagent_type}' failed: {e}") from e


async def run_manual_subagent(
    config: LangGraphConfig,
    knowledge_store=None,
    scheduler=None,
    *,
    description: str,
    prompt: str,
    subagent_type: str = "researcher",
    truncate: int | None = None,
    extra_tools=None,
    reload_callback=None,
    session_id: str = "",
    ledger_session_id: str | None = None,
    ledger_task_id: str = "",
    turn_model: str = "",
    profile: str | None = None,
    check_prompt_tools: bool = True,
    incognito: bool = False,
) -> str:
    """Run a subagent outside the lead agent's ``task`` tool.

    ``incognito`` carries the calling chat's memory-write protection into the subgraph.

    ``ledger_session_id`` supplies a ledger-only fallback when no enclosing edge or
    run scope has a session. It never changes the tool state or telemetry session;
    ``None`` preserves the existing ``session_id`` behavior.

    The React operator console uses this to let a human explicitly fan out
    work. It intentionally uses the same private runner as ``task`` so audit,
    prompt, max-turn, and one-level delegation behavior stay aligned.

    ``extra_tools`` are tools beyond the core ``get_all_tools`` set — plugin and
    MCP tools — that the lead graph exposes via ``extra_tools`` but which this
    out-of-graph runner would otherwise miss. Without them a subagent whose
    allowlist names a plugin tool (e.g. a finance ``backtest_strategy``) sees
    "not a valid tool" and silently degrades. Mirrors the lead graph's tool set.

    ``turn_model`` is the calling turn's model override (a ``/<subagent>`` slash run's
    request ``metadata.model``); the subagent's own pinned model still wins (#3944).

    ``check_prompt_tools`` runs the #4327 fail-fast scan: refuse to start when the prompt
    names a lead tool the subagent was never bound. It exists for a prompt an LLM wrote,
    where naming a tool is a request to use it. A caller whose prompt is a fixed template
    with other steps' output interpolated into it (a workflow step) turns it off: a tool
    name inside that DATA asks for nothing, and the scan refused the step anyway (#4501).
    """
    # Mirror the lead graph's tool set so a subagent run OUTSIDE the lead's
    # `task` tool (slash `/distill`, scheduled `/dream`, the console fan-out) sees
    # the same tools — otherwise allowlisted names like `task_create` (distill's
    # propose path) silently degrade. inbox/tasks come from STATE (not threaded
    # through every caller); goal mode from config.
    from runtime.state import STATE

    self_improvement_run = subagent_type == "self-improve"
    if self_improvement_run:
        from graph.self_improvement import mode, skill_auto_allowed

    all_tools = get_all_tools(
        knowledge_store,
        scheduler=scheduler,
        inbox_store=STATE.inbox_store,
        tasks_store=STATE.tasks_store,
        goal_enabled=getattr(config, "goal_enabled", False),
        watches_enabled=getattr(config, "watches_enabled", False),
        graph_config=config,
        soul_edit_enabled=(
            self_improvement_run
            and getattr(config, "self_improvement_enabled", False)
            and mode(config, "distillation") == "auto"
            and mode(config, "soul_md") == "auto"
        ),
        skill_edit_enabled=self_improvement_run and skill_auto_allowed(config),
        self_improvement_provenance_required=self_improvement_run,
        reload_callback=reload_callback if self_improvement_run else None,
    )
    if extra_tools:
        all_tools = all_tools + list(extra_tools)
    if config.filesystem_enabled:
        from tools.fs_tools import build_fs_tools

        all_tools.extend(build_fs_tools(config))
    all_tools = return_tool_exceptions(drop_disabled_tools(all_tools))
    held = set(getattr(config, "tools_subagent_only", None) or [])
    for factory in STATE.plugin_late_tool_factories:
        try:
            produced = factory([t for t in all_tools if t.name not in held], config)
        except Exception:
            import logging

            logging.getLogger(__name__).exception("[plugins] late tool factory failed — skipped")
            continue
        if produced:
            all_tools.extend(produced if isinstance(produced, list) else [produced])
    # Operator denylist over the extras (get_all_tools filtered the core set) — the
    # out-of-graph runner must not see tools the lead graph dropped (parity, see
    # create_agent_graph).
    all_tools = return_tool_exceptions(drop_disabled_tools(all_tools))
    tool_map = {t.name: t for t in all_tools}
    gap = _dispatch_tool_gap(config, subagent_type, prompt, tool_map, tool_map) if check_prompt_tools else None
    if gap:
        return gap
    if self_improvement_run and subagent_type in SUBAGENT_REGISTRY:
        # Keep the manual review boundary policy-filtered, after inheritance.
        tool_map = {t.name: t for t in _effective_subagent_tools(config, SUBAGENT_REGISTRY[subagent_type], tool_map)}
    available_subagents = ", ".join(SUBAGENT_REGISTRY.keys()) or "(none configured)"

    return await _run_subagent(
        config=config,
        tool_map=tool_map,
        available_subagents=available_subagents,
        description=description,
        prompt=prompt,
        subagent_type=subagent_type,
        truncate=truncate,
        session_id=session_id,
        ledger_session_id=ledger_session_id,
        ledger_task_id=ledger_task_id,
        turn_model=turn_model,
        profile=profile,
        incognito=incognito,
    )


async def run_manual_subagent_batch(
    config: LangGraphConfig,
    knowledge_store=None,
    scheduler=None,
    *,
    tasks: list[dict],
    extra_tools=None,
) -> str:
    """Run independent manual subagent jobs concurrently.

    Mirrors the lead-agent ``task_batch`` tool, including stable output order
    and per-task failure isolation, but is callable from the operator API.
    """
    import asyncio

    if not isinstance(tasks, list) or not tasks:
        raise ValueError("tasks must be a non-empty list")

    max_concurrency = max(1, config.subagent_max_concurrency)
    truncate = config.subagent_output_truncate
    sem = asyncio.Semaphore(max_concurrency)

    async def _one(spec: dict) -> str:
        if not isinstance(spec, dict):
            return f"Error: each task must be an object, got {type(spec).__name__}."
        desc = spec.get("description") or "(no description)"
        prm = spec.get("prompt")
        if not prm:
            return f"Error: task '{desc}' is missing 'prompt'."
        async with sem:
            return await run_manual_subagent(
                config,
                knowledge_store=knowledge_store,
                scheduler=scheduler,
                description=desc,
                prompt=prm,
                subagent_type=spec.get("subagent_type") or spec.get("type", "researcher"),
                truncate=truncate,
                extra_tools=extra_tools,
            )

    results = await asyncio.gather(*(_one(s) for s in tasks), return_exceptions=True)

    parts = []
    for i, res in enumerate(results, start=1):
        if isinstance(res, Exception):
            res = f"Error: task #{i} raised {type(res).__name__}: {res}"
        parts.append(f"=== Task {i}/{len(results)} ===\n{res}")
    return "\n\n".join(parts)


def split_subagent_only(tools: list, config, *, resolvable: frozenset[str] | None = None) -> tuple[list, list]:
    """``(lead, held)`` — partition ``tools`` by config ``tools.subagent_only`` (ADR 0117).

    Logs the configured names nothing can use: ones no registered subagent allowlists, and
    (given ``resolvable``, the in-graph ``task`` snapshot) ones an in-graph subagent can't
    resolve because they are assembled after that snapshot (filesystem and late tools) —
    only a background subagent, which runs the lead graph under its fence, reaches those."""
    import logging

    names = {str(n) for n in (getattr(config, "tools_subagent_only", None) or [])}
    if not names:
        return list(tools), []
    lead = [t for t in tools if getattr(t, "name", None) not in names]
    held = [t for t in tools if getattr(t, "name", None) in names]
    log = logging.getLogger(__name__)
    allowlisted = {n for sub in SUBAGENT_REGISTRY.values() for n in (getattr(sub, "tools", None) or [])}
    orphaned = sorted(t.name for t in held if t.name not in allowlisted)
    if orphaned:
        log.warning(
            "[tools] subagent_only %s: no subagent allowlists them, so nothing can call them. "
            "Add them to a subagent's tools, or take them out of tools.subagent_only.",
            orphaned,
        )
    if resolvable is not None:
        late = sorted(t.name for t in held if t.name not in resolvable and t.name not in orphaned)
        if late:
            log.warning(
                "[tools] subagent_only %s are assembled after subagents resolve their tools "
                "(filesystem/late tools): an in-graph `task` can't use them, only a background one.",
                late,
            )
    return lead, held


def _build_task_tools(
    config: LangGraphConfig, all_tools: list[BaseTool], background_mgr=None, lead_tool_names=None, lead_tools=None
):
    """Build the subagent-delegation tools: single ``task`` and concurrent ``task_batch``.

    Subagents share AuditMiddleware so their tool calls land alongside the
    parent agent's. The session_id contextvar set by trace_session
    propagates because subagents run in the same async context. Subagents are
    given their allowlisted tools plus inherited reads; delegation controls
    never inherit, so delegation depth stays bounded to one level.

    ``background_mgr`` (ADR 0050) enables ``run_in_background`` on the ``task``
    tool — a delegation the agent fires and keeps working past, surfaced back via
    a completion notification on the spawning session's next turn. ``None``
    disables it (the param falls back to synchronous execution).

    ``lead_tool_names`` is the FULL lead tool vocabulary the dispatch guard (#4327)
    scans a prompt against. ``tool_map`` below is a SNAPSHOT taken before the
    filesystem/late/MCP tools are appended to the lead set, so on its own it can't
    see ``read_file``/``pdf_look``; the graph passes a live set it populates with the
    final lead toolset once assembly finishes (always long before any delegation
    runs). ``lead_tools`` publishes the matching final objects for read inheritance.
    Falls back to the snapshot for direct callers (tests, scheduler builder).
    """
    import asyncio
    from typing import Literal

    from langchain_core.tools import InjectedToolCallId, tool

    from graph.subagent_model import turn_model_from

    tool_map = {t.name: t for t in all_tools}
    lead_vocab = lead_tool_names if lead_tool_names is not None else tool_map

    def dispatch_tool_map():
        return {**tool_map, **{t.name: t for t in (lead_tools or [])}}

    subagent_names = list(SUBAGENT_REGISTRY.keys())
    available_subagents = ", ".join(subagent_names) or "(none configured)"
    max_concurrency = max(1, config.subagent_max_concurrency)
    truncate = config.subagent_output_truncate

    # Constrain subagent_type to the live registry (plugin-contributed subagents
    # included — this runs after they're registered) so the model can't pass a name
    # that doesn't exist. A dynamic Literal renders as a JSON-schema ``enum`` the model
    # sees in the tool schema; evaluated at def time → captures the current roster,
    # rebuilt on every graph reload. ``or [...]`` keeps it valid if the registry is bare.
    _SubagentType = Literal[tuple(subagent_names or ["researcher"])]

    @tool
    async def task(
        description: str,
        prompt: str,
        subagent_type: _SubagentType = "researcher",
        run_in_background: bool = False,
        allow_missing_tools: bool = False,
        state: Annotated[Any, InjectedState] = None,
        tool_call_id: Annotated[str, InjectedToolCallId] = "",
    ) -> str:
        """Delegate one focused task to a specialized subagent; use task_batch for independent fan-out.

        Args:
            description: short summary.
            prompt: self-contained instructions.
            subagent_type: registered role.
            allow_missing_tools: dispatch despite missing tools, with a warning (default False).
                Does not grant tools; use when tool names are only prompt content.
            run_in_background: True for long independent work — returns a job id and the result
                arrives on a later turn (when background execution is available). Meanwhile keep
                working or yield; do not poll or spawn a duplicate.
        """
        # Fail fast (#4327): if the prompt tells the subagent to use lead tools it was
        # never bound, refuse BEFORE spawning — the subagent graph is never invoked,
        # so it can't run to completion and come back "blocked". A delegation that will
        # actually run detached (``run_in_background`` with a manager) runs the full lead
        # graph fenced by its effective tools. Both paths resolve inherited reads
        # from the final objects, including filesystem and late plugin tools.
        will_detach = run_in_background and background_mgr is not None
        gap = _dispatch_tool_gap(
            config,
            subagent_type,
            prompt,
            dispatch_tool_map(),
            lead_vocab,
            background=will_detach,
            allow_missing_tools=allow_missing_tools,
        )
        if gap and not allow_missing_tools:
            return gap
        warning = f"{gap}\n" if gap else ""

        async def _spawn_bg() -> str:
            # Resolve the originating session from injected graph state, not the
            # tracing contextvar — the contextvar reads empty in a tool body, so
            # the completion could never drain back to the spawning chat (ADR 0050).
            # The state's incognito flag rides along (ADR 0070): a job spawned from
            # an incognito thread must leave no memory trail at completion (no
            # push-resume, no knowledge indexing) — the report still drains here.
            job_id = await background_mgr.spawn(
                origin_session=_session_id_from(state),
                subagent_type=subagent_type,
                description=description,
                prompt=prompt,
                origin_incognito=_incognito_from(state),
                # Tag the job with the emitting turn's id (#1766) so a fan-out — several
                # task(run_in_background=True) in one turn — coalesces into one push-resume.
                # A lone task → batch_size 1 → the unchanged singleton path.
                batch_id=_turn_id_from(state),
                # The turn's model override (#3944): the manager resolves the job's
                # model as the subagent's pin > this override and carries it in the fire.
                turn_model=turn_model_from(state),
            )
            return job_id

        if run_in_background and background_mgr is not None:
            if subagent_type not in SUBAGENT_REGISTRY:
                return f"Error: Unknown subagent '{subagent_type}'. Available: {available_subagents}"
            try:
                job_id = await _spawn_bg()
            except BackgroundSpawnRefused as e:  # its declared tools aren't bound (#4472)
                return warning + str(e)
            return (
                warning + f"Background agent started: {job_id} ({subagent_type}: {description}). "
                "It is running detached; you will be notified of the result automatically "
                "on a later turn. Do NOT poll, re-check, or spawn a duplicate for this — "
                "Continue independent work; otherwise yield until the result arrives."
            )

        # Delegated model-call usage rows, billed to the parent turn's telemetry
        # (#2872). `_run_subagent` extends the sink in place, so rows collected
        # before a late failure still bill.
        usage_rows: list[dict] = []

        # Auto-background (ADR 0051): a foreground delegation that overruns the budget
        # transparently detaches so it can't freeze the turn. Off unless BACKGROUND_AUTO_S>0.
        auto_s = _auto_background_seconds()
        if auto_s > 0 and background_mgr is not None and subagent_type in SUBAGENT_REGISTRY:
            inline = asyncio.ensure_future(
                _run_subagent(
                    config=config,
                    tool_map=dispatch_tool_map(),
                    available_subagents=available_subagents,
                    description=description,
                    prompt=prompt,
                    subagent_type=subagent_type,
                    truncate=None,
                    parent_task_id=tool_call_id,
                    usage_sink=usage_rows,
                    turn_model=turn_model_from(state),
                    incognito=_incognito_from(state),
                )
            )
            done, _pending = await asyncio.wait({inline}, timeout=auto_s)
            if inline in done:
                await _emit_subagent_usage(usage_rows)
                try:
                    return warning + inline.result()
                except SubagentError as e:
                    return ToolMessage(
                        content=warning + f"[{e}. Continue without its result.]",
                        tool_call_id=tool_call_id,
                        status="error",
                    )
            inline.cancel()
            try:
                await inline
            except BaseException:  # noqa: BLE001 — discard the abandoned inline run
                pass
            try:
                job_id = await _spawn_bg()
            except BackgroundSpawnRefused as e:  # its declared tools aren't bound (#4472)
                return warning + str(e)
            return (
                warning + f"This '{subagent_type}' delegation ran past the {auto_s:.0f}s inline budget, "
                f"so I moved it to the background as {job_id}. You'll be notified when it "
                "finishes. Continue independent work; otherwise yield. Do NOT re-spawn it."
            )

        # Foreground delegation: a blocking `await` that would freeze the turn until
        # the subagent finishes. Wrap it in a cancellable task registered under THIS
        # tool call's id (the one the console sees on the running `task` card) so the
        # user can ABORT just this delegation (Tier 2). On a user cancel the lead
        # CONTINUES with a "cancelled" result; a parent turn-level cancel (the Stop
        # button → A2A CancelTask) still propagates and kills the whole turn.
        from graph import delegations

        session_id = _session_id_from(state)
        deleg = asyncio.ensure_future(
            _run_subagent(
                config=config,
                tool_map=dispatch_tool_map(),
                available_subagents=available_subagents,
                description=description,
                prompt=prompt,
                subagent_type=subagent_type,
                truncate=None,
                parent_task_id=tool_call_id,
                usage_sink=usage_rows,
                turn_model=turn_model_from(state),
                incognito=_incognito_from(state),
            )
        )
        delegations.register(session_id, tool_call_id, deleg, label=description)
        try:
            return warning + await deleg
        except asyncio.CancelledError:
            # User-initiated delegation cancel → swallow and let the lead keep going;
            # a turn-level cancel (flag unset) → re-raise so the whole turn unwinds.
            if delegations.was_cancelled(session_id, tool_call_id):
                return ToolMessage(
                    content=(
                        warning + f"[delegation cancelled by the user before it finished: "
                        f"{subagent_type} — {description}. Continue without its result.]"
                    ),
                    tool_call_id=tool_call_id,
                    status="error",  # cancelled → the card closes as an X, not green "done"
                )
            raise
        except SubagentError as e:
            # Subagent crashed → close the delegation card as a failure (X) while still
            # handing the lead a readable result so it can continue without it.
            return ToolMessage(
                content=warning + f"[{e}. Continue without its result.]",
                tool_call_id=tool_call_id,
                status="error",
            )
        finally:
            delegations.unregister(session_id, tool_call_id)
            # Bill delegated model calls to the parent turn (#2872). No-op (no
            # await) when the sink is empty — incl. the CancelledError re-raise
            # path, where the cancelled sub-graph never reached extraction.
            await _emit_subagent_usage(usage_rows)

    @tool
    async def task_batch(
        tasks: list[dict],
        run_in_background: bool = False,
        state: Annotated[Any, InjectedState] = None,
        tool_call_id: Annotated[str, InjectedToolCallId] = "",
    ) -> str:
        """Delegate independent tasks concurrently (capped); use task for one delegation or dependent steps.

        Args:
            tasks: objects with required ``description`` and ``prompt`` (each standalone) and
                optional ``subagent_type`` (default researcher) and ``allow_missing_tools``
                (default False; dispatch with a warning without granting tools).
            run_in_background: as for ``task`` — job ids now, results on later turns; do not poll
                or re-spawn.

        Foreground results come back in input order (1-based); one failure doesn't abort siblings.
        """

        if not tasks:
            return "Error: task_batch called with an empty task list."
        if not isinstance(tasks, list):
            return "Error: 'tasks' must be a list of task objects."

        # Background fan-out (ADR 0050): spawn every spec detached and return immediately
        # with the job ids — the multi-task analog of task(run_in_background=True), through
        # the same BackgroundManager.spawn. Each completion drains back into this session
        # independently (one task-notification per job); the manager's concurrency cap bounds
        # how many run at once. Degrades to the foreground batch below when no manager exists.
        if run_in_background and background_mgr is not None:
            session_id = _session_id_from(state)
            # All N specs are spawned by THIS one turn → they share the emitting turn's id
            # as their batch key (#1766), so their completions coalesce into ONE push-resume
            # instead of N drip-fed briefings; the real cross-report synthesis happens once.
            batch_id = _turn_id_from(state)
            incognito = _incognito_from(state)
            lines: list[str] = []
            started = 0
            for i, spec in enumerate(tasks, start=1):
                if not isinstance(spec, dict):
                    lines.append(f"Task {i}: skipped — each task must be an object.")
                    continue
                desc = spec.get("description") or "(no description)"
                prm = spec.get("prompt")
                st = spec.get("subagent_type", "researcher")
                if not prm:
                    lines.append(f"Task {i} ({desc}): skipped — missing 'prompt'.")
                    continue
                if st not in SUBAGENT_REGISTRY:
                    lines.append(f"Task {i} ({desc}): skipped — unknown subagent '{st}'.")
                    continue
                # These specs run detached (full lead graph fenced by the allowlist), so
                # resolve against the final toolset — not the pre-filesystem snapshot (#4327).
                allow_missing = spec.get("allow_missing_tools", False) is True
                gap = _dispatch_tool_gap(
                    config,
                    st,
                    prm,
                    dispatch_tool_map(),
                    lead_vocab,
                    background=True,
                    allow_missing_tools=allow_missing,
                )
                if gap and not allow_missing:
                    lines.append(f"Task {i} ({desc}): {gap}")
                    continue
                if gap:
                    lines.append(f"Task {i} ({desc}): {gap}")
                try:
                    job_id = await background_mgr.spawn(
                        origin_session=session_id,
                        subagent_type=st,
                        description=desc,
                        prompt=prm,
                        origin_incognito=incognito,
                        batch_id=batch_id,
                        turn_model=turn_model_from(state),
                    )
                except BackgroundSpawnRefused as e:  # its declared tools aren't bound (#4472)
                    lines.append(f"Task {i} ({desc}): {e}")
                    continue
                started += 1
                lines.append(f"Task {i}: {job_id} ({st}: {desc})")
            if not started:
                return "No background tasks started:\n" + "\n".join(lines)
            return (
                f"Started {started} background agent(s), running detached. You will be "
                "notified automatically as each finishes — do NOT poll, re-check, or "
                "re-spawn. Continue independent work; otherwise yield.\n" + "\n".join(lines)
            )

        sem = asyncio.Semaphore(max_concurrency)
        # One shared sink across the fan-out (#2872): appends from concurrent
        # delegations are safe (single event loop), and a failed task's rows —
        # extended in place before the failure — still bill.
        usage_rows: list[dict] = []

        async def _one(spec: dict) -> str:
            if not isinstance(spec, dict):
                return f"Error: each task must be an object, got {type(spec).__name__}."
            desc = spec.get("description") or "(no description)"
            prm = spec.get("prompt")
            if not prm:
                return f"Error: task '{desc}' is missing 'prompt'."
            # Fail fast (#4327) per item — the offending task returns inline while its
            # siblings still run; the subagent for this spec is never invoked.
            allow_missing = spec.get("allow_missing_tools", False) is True
            gap = _dispatch_tool_gap(
                config,
                spec.get("subagent_type", "researcher"),
                prm,
                dispatch_tool_map(),
                lead_vocab,
                allow_missing_tools=allow_missing,
            )
            if gap and not allow_missing:
                return gap
            warning = f"{gap}\n" if gap else ""
            async with sem:
                try:
                    return warning + await _run_subagent(
                        config=config,
                        tool_map=dispatch_tool_map(),
                        available_subagents=available_subagents,
                        description=desc,
                        prompt=prm,
                        subagent_type=spec.get("subagent_type", "researcher"),
                        truncate=truncate,
                        parent_task_id=tool_call_id,
                        usage_sink=usage_rows,
                        turn_model=turn_model_from(state),
                        incognito=_incognito_from(state),
                    )
                except SubagentError as e:
                    # One failed delegation is reported inline; the batch goes on.
                    return warning + f"Error: {e}"

        results = await asyncio.gather(*(_one(s) for s in tasks), return_exceptions=True)
        await _emit_subagent_usage(usage_rows)

        parts = []
        for i, res in enumerate(results, start=1):
            if isinstance(res, Exception):
                res = f"Error: task #{i} raised {type(res).__name__}: {res}"
            parts.append(f"=== Task {i}/{len(results)} ===\n{res}")
        return "\n\n".join(parts)

    # Background-job control tools (ADR 0051) — only when a background manager exists
    # (so a no-background build doesn't advertise dead controls).
    #
    # There is deliberately NO pull/wait tool here (the former ``task_output`` was
    # removed): its only real capability was blocking-to-wait, which is the exact
    # anti-pattern to fire-and-forget delegation — agents polled it instead of ending
    # their turn, producing duplicate, out-of-order delivery. Push (``drain_pending``)
    # is the sole, exactly-once, in-order delivery path; only cancellation is a tool.
    bg_tools: list[BaseTool] = []
    if background_mgr is not None:

        @tool
        async def stop_task(job_id: str) -> str:
            """Stop a running background job by its ``bg-…`` id (stuck, runaway or no longer needed)."""
            res = await background_mgr.cancel(job_id)
            return res.get("detail", "Done.")

        bg_tools = [stop_task]

    # Declarative multi-step workflows (ADR 0002) are now an opt-in plugin
    # (plugins/workflows) — its run_workflow/save_workflow tools come in via the
    # plugin tool path, not here. Core no longer ships the workflow engine.
    tools = [task, task_batch, *bg_tools]
    return tools


def create_agent_graph(
    config: LangGraphConfig,
    knowledge_store=None,
    scheduler=None,
    skills_index=None,
    extra_tools=None,
    extra_middleware=None,
    late_tool_factories=None,
    include_subagents: bool = True,
    checkpointer=None,
    inbox_store=None,
    tasks_store=None,
    background_mgr=None,
    reload_callback=None,
    restart_scheduler=None,
):
    """Create the protoAgent LangGraph agent.

    ``extra_tools`` are additional LangChain tools to expose to the lead agent
    (e.g. MCP-server tools discovered at startup). Appended before subagent /
    middleware assembly so they're in the tool map and visible to the model.

    ``reload_callback`` is the server-owned graph reload (``_reload_langgraph_agent``),
    injected — not imported — so ``tools/`` stays clear of ``server/``. It's handed to the
    guarded ``edit_soul`` tool (ADR 0079/0081) so a persona self-edit goes live on the
    agent's next turn. ``None`` (subagent / eval / script builds) degrades gracefully: the
    edit still saves and applies on the next natural reload.

    ``checkpointer`` persists conversation state per ``thread_id``: pass one so
    multi-turn chats keep their history (the agent sees prior turns instead of
    starting fresh each message). Compaction middleware summarizes the old part
    of that history near the context limit. A checkpointer set only in the
    invoke ``config`` is ignored by LangGraph — it must be bound at compile time.

    Returns a compiled graph that can be invoked with:
        graph.ainvoke({"messages": [HumanMessage(content="...")]},
                      config={"configurable": {"thread_id": "..."}})
    """
    llm = create_llm(config)

    # Sync the operator denylist from THIS config — the server boot/reload path already
    # set it, but out-of-server builders (eval sweeps, scripts) pass a config directly
    # and would otherwise silently keep whatever the process global last held.
    # Hidden tools (#2172) are a HARD superset: denied here like disabled ones (never
    # bound), and additionally dropped from the console inventory (console_handlers), so
    # a hidden tool can't be re-enabled from the UI. This is THE authoritative sync point,
    # so the union lives here (agent_init's earlier call is for the pre-graph path).
    from tools.lg_tools import set_disabled_tools

    _denied = list(dict.fromkeys([*getattr(config, "tools_disabled", []), *getattr(config, "tools_hidden", [])]))
    set_disabled_tools(_denied)

    # Everything the denylist drops, across every assembly seam below. Stamped on the
    # graph (like bound_tools) so the operator Tools tab can render disabled tools as
    # toggled-off rows — without this a disabled tool vanishes from the catalog and
    # can never be re-enabled from the console.
    disabled_tools: list = []

    from tools.restart_tools import disabled_restart_reason, disabled_tool_groups, disabled_tools_explanation

    # This closure belongs to one graph build. Populate it after ALL assembly seams;
    # a reload creates a new snapshot, without consulting process-global tool state.
    disabled_groups = ()

    def restart_preflight(reason):
        return disabled_restart_reason(reason, disabled_groups)

    all_tools = get_all_tools(
        knowledge_store,
        scheduler=scheduler,
        inbox_store=inbox_store,
        tasks_store=tasks_store,
        # Thread the goal flag so the agent-facing set_goal tool (ADR 0028) is
        # actually BOUND, not just advertised. Without this it defaults False and
        # set_goal silently never reaches the model (it stayed in /api/tools,
        # which passes goal_enabled explicitly — a registry-vs-binding split).
        # Subagent builds deliberately omit it: subagents are bounded by
        # max_turns and must not self-set goals.
        goal_enabled=config.goal_enabled,
        # Watch tools (ADR 0067), gated by `watches.enabled` (#2020) — same
        # registry-vs-binding threading as goal_enabled, but an INDEPENDENT axis: a watch
        # is verifier-only and moved by an external process, so goal mode has no say.
        watches_enabled=config.watches_enabled,
        # Lets knowledge_ingest build the gateway STT/vision fns for audio/video/image.
        graph_config=config,
        # Lets knowledge_ingest detach a slow URL/media ingest as a background job (ADR 0050).
        background_mgr=background_mgr,
        dropped=disabled_tools,
        # Guarded self-authored persona (ADR 0079/0081). Lead-only: subagent builds omit
        # both, so edit_soul never binds on a bounded subagent. reload_callback is the
        # server-owned graph reload (injected, not imported) that makes an edit live next turn.
        # The unified policy never widens an ordinary lead turn. Its privileged
        # writers are bound only in run_manual_subagent's bounded self-improve path.
        soul_edit_enabled=getattr(config, "soul_self_edit_enabled", False),
        # The operator's own opt-in (skills.self_edit_enabled), separate from the
        # self-improvement review: lets the agent apply a skill change the operator asks for.
        skill_edit_enabled=_lead_skill_edit_allowed(config),
        self_config_enabled=getattr(config, "tools_self_config_enabled", False),
        reload_callback=reload_callback,
        restart_scheduler=restart_scheduler,
        restart_preflight=restart_preflight,
    )

    if extra_tools:
        all_tools.extend(extra_tools)
    # Operator denylist (config ``tools.disabled``) over the plugin/MCP extras too —
    # get_all_tools already filtered the core set, but extra_tools bypassed it. Applied
    # BEFORE the subagent tool_map snapshot below so a disabled tool can't ride into a
    # subagent via an allowlist either.
    all_tools = return_tool_exceptions(drop_disabled_tools(all_tools, disabled_tools))

    # Held tools remain explicitly resolvable from the task snapshot; final lead
    # tools are published separately below.
    task_resolvable = frozenset(t.name for t in all_tools)
    # The FULL lead tool vocabulary the dispatch guard (#4327) scans prompts against. The
    # task tool's own tool_map is this pre-filesystem snapshot, so it can't see read_file/
    # pdf_look; this live set is populated with the final lead toolset once assembly ends
    # (below), and the task closures read it only at delegation time — long after.
    lead_tool_name_holder: set[str] = set()
    lead_tool_holder: list[BaseTool] = []
    # The lead-only delegation controls (``task``/``task_batch``/``stop_task``) a subagent
    # can NEVER be granted (depth is bounded to one level) — so they must stay OUT of the
    # vocabulary the #4327 guard scans, or ``\btask\b`` refuses every "Your task is to …"
    # prompt. Captured from the factory's own output so a new control tool is covered too.
    delegation_tool_names: set[str] = set()
    if include_subagents:
        task_tools = _build_task_tools(
            config,
            all_tools,
            background_mgr=background_mgr,
            lead_tool_names=lead_tool_name_holder,
            lead_tools=lead_tool_holder,
        )
        delegation_tool_names = {t.name for t in task_tools}
        all_tools.extend(task_tools)

    # Fenced multi-project filesystem toolset (ADR 0007 — operator primitives).
    # Opt-in; inert unless filesystem.enabled + a non-empty projects registry.
    # Added before the late-tools seam / deferred so they're wrappable + discoverable.
    if config.filesystem_enabled:
        from tools.fs_tools import build_fs_tools

        all_tools.extend(build_fs_tools(config))

    # Operator denylist over the assembled set — covers the tools appended since the
    # extra_tools filter above (task/task_batch, the filesystem tools incl.
    # ``run_command``). Runs BEFORE the late-tools seam (ADR 0103 S4, #2807): a late
    # factory that proxies other tools (execute_code's bridge) snapshots its tool_map
    # from this list, so a denylisted name must already be gone — previously the
    # factories saw the pre-sweep set and a tool could be unbound from the model yet
    # still bridgeable from a script. This is also what makes ``tools.disabled:
    # [run_command]`` actually work (#1527-era gap: the filter used to live only
    # inside get_all_tools, which fs tools bypass).
    all_tools = return_tool_exceptions(drop_disabled_tools(all_tools, disabled_tools))

    # Subagent-only tools (config ``tools.subagent_only``, ADR 0117). ``_build_task_tools``
    # above already snapshotted its tool map, so an in-graph subagent allowlisting one
    # resolves it. They stay in ``all_tools`` (the ToolNode) because a background subagent
    # runs THIS graph under its fence; the lead is kept off them by SubagentOnlyMiddleware.
    # A proxying late tool (execute_code's bridge) only ever sees the lead's view, and
    # search_tools lists a held tool only to a pass whose fence names it.
    held_names = {str(n) for n in (getattr(config, "tools_subagent_only", None) or [])}

    def lead_view(tools: list) -> list:
        return [t for t in tools if getattr(t, "name", None) not in held_names]

    # Plugin-contributed late tools (the late-tools seam) — factories that need the
    # FULLY assembled (and now denylist-final) toolset: core + subagent + plugin +
    # MCP tools. Built here, before the deferred meta-tool, so a late tool can wrap
    # or proxy any other tool (but never itself) and is still surfaced by
    # search_tools. factory(all_tools, config) -> tool | list[tool] | None; a
    # raiser is skipped.
    for _late_factory in late_tool_factories or ():
        try:
            _produced = _late_factory(lead_view(all_tools), config)
        except Exception:
            import logging

            logging.getLogger(__name__).exception("[plugins] late tool factory failed — skipped")
            continue
        if _produced:
            all_tools.extend(_produced if isinstance(_produced, list) else [_produced])

    # Denylist over the late tools THEMSELVES — the factories ran after the sweep
    # above (so their inputs were final), which means their outputs haven't met the
    # filter yet: without this pass ``tools.disabled: [execute_code]`` would silently
    # re-bind. Everything else is already filtered, so only late-seam names can drop.
    all_tools = return_tool_exceptions(drop_disabled_tools(all_tools, disabled_tools))

    # Deferred tools (ADR 0005 #3) — opt-in progressive disclosure. The
    # search_tools meta-tool is built over the full set (so it can surface any
    # of them) and ToolDeferralMiddleware trims the per-call schemas to base +
    # loaded. Every tool stays callable; only the model's view is trimmed.
    #
    # Shell-first reads (``filesystem.shell_first``) are decided HERE, before search_tools
    # is built, so its catalog treats them like held tools: never listed to the lead (which
    # ShellFirstMiddleware would strip from the schemas anyway, leaving a "loaded" tool the
    # model can't see), still listed to a fenced background-subagent pass that names them.
    from graph.middleware.shell_first import shell_first_hidden

    shell_first = shell_first_hidden(config, (t.name for t in lead_view(all_tools)))
    if config.tools_deferred_enabled:
        from tools.lg_tools import build_search_tools_tool, resolve_deferred_keep

        keep = resolve_deferred_keep(config.tools_deferred_keep)
        all_tools.append(build_search_tools_tool(all_tools, keep, held_names=held_names | shell_first))
        # The meta-tool is denylistable like everything else — without this pass,
        # ``tools.disabled: [search_tools]`` silently re-binds it (it's appended after
        # the final filter above), which a Tools-tab row toggle would surface as a
        # switch that snaps back on. Everything else was already filtered, so only
        # search_tools can drop here.
        all_tools = return_tool_exceptions(drop_disabled_tools(all_tools, disabled_tools))

    # Record the FINAL bound toolset so a runtime change is observable to the agent and
    # not only to the process (#2640). Here, after every filter and append, is the only
    # place the set is what the model will actually see. No-op on the first build and
    # whenever nothing changed; when it did change, the next turn gets a one-shot note
    # (KnowledgeMiddleware). Without this an agent mid-session keeps refusing work it
    # can now do — the ADR 0096 spine ends at *use*, and nothing told it.
    from graph.tool_delta import record_toolset

    # Split over the FINAL set, so a held late tool or search_tools is covered too.
    lead_tools, subagent_only_tools = split_subagent_only(all_tools, config, resolvable=task_resolvable)
    # Publish the final lead vocabulary to the dispatch guard (#4327): now that
    # filesystem/late/MCP tools are bound, read_file/pdf_look etc. are visible to the
    # prompt scan. In place so the task closures that already captured this set see it.
    # The delegation controls are excluded (see ``delegation_tool_names`` above): they're
    # lead-only, so scanning for them would flag the ordinary word "task" in a prompt.
    lead_tool_holder.extend(t for t in lead_tools if t.name not in delegation_tool_names)
    lead_tool_name_holder.update(t.name for t in lead_tools if t.name not in delegation_tool_names)
    # A held tool is still the agent's capability, reached through `task`, so moving a tool
    # into or out of tools.subagent_only is not a toolset change to announce. Announcing it
    # as "No longer available" sent a live agent (Frank, 10-10) off answering the note
    # instead of reporting the work it had just delegated.
    record_toolset(t.name for t in all_tools)

    # Composed as labeled parts (#2243 P2) so PromptCapture can persist the
    # stable prefix's section boundaries with the blob it hashes — the prompt
    # the model receives is exactly these texts joined (build_system_prompt is
    # the same join, pinned by test).
    from graph.prompts import build_system_prompt_parts, operator_line

    disabled_groups = disabled_tool_groups(
        disabled_tools, getattr(config, "tools_disabled", []), getattr(config, "tools_hidden", [])
    )
    prompt_parts = build_system_prompt_parts(
        include_subagents=include_subagents,
        projects=(config.effective_filesystem_projects() if config.filesystem_enabled else None),
        bound_tool_names=frozenset(t.name for t in lead_tools) - shell_first,
        disabled_tools_notice=disabled_tools_explanation(disabled_groups),
        operator_line=operator_line(config),
    )
    system_prompt = "\n\n".join(text for _label, text in prompt_parts)

    middleware = _build_middleware(
        config,
        knowledge_store,
        skills_index=skills_index,
        extra_middleware=extra_middleware,
        subagent_only=frozenset(t.name for t in subagent_only_tools),
        stable_sections=[{"label": label, "chars": len(text)} for label, text in prompt_parts],
        # Held tools aren't missing for a skill: the lead delegates them (ADR 0117 D6).
        bound_tool_names=frozenset(t.name for t in all_tools),
        inbox_store=inbox_store,
        shell_first=shell_first,
    )

    agent = create_agent(
        model=llm,
        tools=all_tools,
        middleware=middleware,
        system_prompt=system_prompt,
        checkpointer=checkpointer,
        # Wire the declared state schema so session_id (stamped into every turn's
        # graph input by the chat/A2A layer) is a real channel the tools can read
        # via InjectedState. Without this, create_agent runs on the default
        # messages-only state, session_id is silently dropped, and tool bodies
        # can't recover it (the tracing contextvar is invisible in a tool body) —
        # which broke wait's same-session resume (ADR 0053) and set_goal.
        state_schema=ProtoAgentState,
    )

    # Direct graph consumers need the same configured step budget as server
    # turns. LangGraph's default of 25 can expire during a single tool round
    # once the always-on projection lifecycle nodes are present. Call-specific
    # recursion_limit overrides (including tighter subagent budgets) still win.
    agent = agent.with_config({"recursion_limit": config.max_iterations})

    # Single source of truth for "what tools the model has". Stamp the final
    # assembled set on the compiled graph so the Tools tab (/api/tools) and any
    # other consumer read exactly what's BOUND, instead of re-deriving the list
    # and drifting from it (set_goal advertised-but-unbound bd-2aa; task /
    # filesystem / execute_code under-reported bd-67j).
    agent.bound_tools = list(lead_tools)
    # The denylist's complement — what ``tools.disabled`` dropped, kept as tool objects
    # so /api/tools can list them (name/description/category) as toggle-off rows.
    agent.disabled_tools = list(disabled_tools)
    # Live tools held for subagents only (ADR 0117) — /api/tools lists them, flagged, so a
    # tool kept off the lead doesn't vanish from the console as if it were uninstalled.
    agent.subagent_only_tools = list(subagent_only_tools)
    # #2388 P3 (true next-call preview): the prompt-preview route needs (a) the exact
    # labeled stable parts THIS graph was built with, and (b) the live KnowledgeMiddleware
    # so it can run compose_context(record=False) speculatively. Stamped like bound_tools —
    # consumers read what's BOUND rather than re-deriving and drifting.
    agent.system_prompt_parts = list(prompt_parts)
    agent.knowledge_middleware = next((m for m in middleware if m.__class__.__name__ == "KnowledgeMiddleware"), None)
    return agent


def create_simple_agent(config: LangGraphConfig, knowledge_store=None, scheduler=None):
    """Create a simple agent without subagents (for debugging/testing)."""
    from langgraph.prebuilt import create_react_agent

    llm = create_llm(config)
    all_tools = get_all_tools(knowledge_store, scheduler=scheduler, graph_config=config)

    system_prompt = build_system_prompt(
        include_subagents=False,
        bound_tool_names=frozenset(t.name for t in all_tools),
    )

    return create_react_agent(
        model=llm,
        tools=all_tools,
        prompt=system_prompt,
    )
