"""Build a native Claude client authenticated by a Claude Code OAuth token (ADR 0097).

``ChatAnthropic`` authenticates with an ``x-api-key`` (console API key). A Claude
*subscription* OAuth token instead needs **Bearer** auth plus the identity headers
Anthropic's OAuth infrastructure routes on — the same set Claude Code sends:

- ``Authorization: Bearer <token>`` (not ``x-api-key``)
- ``anthropic-beta: claude-code-20250219,oauth-2025-04-20``
- ``User-Agent: claude-code/<version> (external, cli)``
- a system prompt whose FIRST block is exactly the Claude Code identity line —
  enforced on every request body by ``_OAuthChatAnthropic._get_request_payload``
  (:func:`shape_oauth_system`), so direct model calls that skip the middleware stack
  (summarization, titles, distill, probes) are covered too;
  :class:`graph.middleware.claude_code_identity.ClaudeCodeIdentityMiddleware` applies
  the same shape earlier for the agent's main calls (visible to prompt capture)

We get Bearer auth by subclassing ``ChatAnthropic`` and swapping ``api_key`` for the
SDK's ``auth_token`` in the one place the client params are assembled. Everything else
— streaming, tool binding, native reasoning, ``cache_control`` — is stock ChatAnthropic,
so the graph and middleware treat it like any other model.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from functools import cached_property
from typing import TYPE_CHECKING, Any

from pydantic import PrivateAttr

from graph.providers.oauth import resolve_anthropic_oauth
from graph.providers.usage.headers import anthropic_response_hook, with_anthropic_headers
from graph.upstream_errors import provider_retry_delay

if TYPE_CHECKING:
    from graph.config import LangGraphConfig

log = logging.getLogger("protoagent.providers.anthropic_oauth")

# Beta headers subscription/OAuth traffic requires (matches Claude Code / OpenCode).
_OAUTH_BETAS = "claude-code-20250219,oauth-2025-04-20"
# Anthropic rejects OAuth requests whose spoofed client version is too far behind the
# real release, so we detect the installed Claude Code version and only fall back to a
# recent-enough constant when it can't be found.
_CLAUDE_CODE_VERSION_FALLBACK = "2.1.74"
# The first system block OAuth traffic must carry — see ClaudeCodeIdentityMiddleware.
CLAUDE_CODE_SYSTEM_PREFIX = "You are Claude Code, Anthropic's official CLI for Claude."

_version_cache: str | None = None


def _split_leading_prefix(text: str) -> str | None:
    """The remainder of ``text`` after a leading identity line, or None if absent.

    Handles the merged ``"{prefix}\\n\\n{rest}"`` shape so an already-"prefixed"
    prompt is REPAIRED into the exact-block shape rather than skipped as done. The
    line only counts as a prefix when followed by whitespace or the end of the text
    (``"{prefix}ai ..."`` is some other sentence, not the identity line), and the
    remainder is stripped — "" means nothing is left.
    """
    stripped = text.lstrip()
    if not stripped.startswith(CLAUDE_CODE_SYSTEM_PREFIX):
        return None
    rest = stripped[len(CLAUDE_CODE_SYSTEM_PREFIX) :]
    if rest and not rest[0].isspace():
        return None
    return rest.strip()


def _is_blank_block(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type", "text") == "text" and not str(block.get("text", "")).strip()


def shape_oauth_system(system: Any) -> list[Any]:
    """Return ``system`` (Anthropic wire shape) with the identity line as its exact first block.

    The single source of the OAuth system-prompt shape (ADR 0097, #2763): the FIRST
    block must be byte-exactly :data:`CLAUDE_CODE_SYSTEM_PREFIX`, on its own, with no
    extra keys — anything else (no system at all, a string, a merged first block) is
    refused with a fake 429. Idempotent, never stacks the line, never emits a blank
    text block, and keeps a merged block's other keys (e.g. ``cache_control``) on the
    REMAINDER, not the identity line — or, when nothing remains, moves its
    ``cache_control`` to the last non-blank block so the breakpoint isn't lost.
    """
    prefix_block = {"type": "text", "text": CLAUDE_CODE_SYSTEM_PREFIX}
    if system is None or system == [] or (isinstance(system, str) and not system.strip()):
        return [prefix_block]
    if isinstance(system, str):
        rest = _split_leading_prefix(system)
        body = system if rest is None else rest
        return [prefix_block] + ([{"type": "text", "text": body}] if body else [])
    if isinstance(system, list):
        first = system[0]
        if first == prefix_block:
            return list(system)
        rest = (
            _split_leading_prefix(str(first.get("text", "")))
            if isinstance(first, dict) and first.get("type", "text") == "text"
            else None
        )
        if rest is None:
            return [prefix_block, *system]
        if rest:
            return [prefix_block, {**first, "text": rest}, *system[1:]]
        # Nothing left of the first block (it was the line, maybe with whitespace or
        # extra keys): drop it, carrying a cache breakpoint to the last real block.
        tail = [dict(b) if isinstance(b, dict) else b for b in system[1:]]
        cache = first.get("cache_control")
        if cache is not None:
            for block in reversed(tail):
                if isinstance(block, dict) and not _is_blank_block(block):
                    block.setdefault("cache_control", cache)
                    break
        return [prefix_block, *tail]
    return [prefix_block]


# How long a resolved OAuth token is reused before the credential store is re-read.
# Resolution can shell out to the macOS Keychain (`security find-generic-password`), so
# re-resolving on every model call would add a subprocess spawn to each one — a single turn
# makes tens. A short TTL keeps that off the hot path while bounding staleness to seconds
# instead of the process lifetime it used to be (#2582).
_TOKEN_TTL_S = 30.0
_token_cache: tuple[str, float] | None = None


def _is_empty_text(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") == "text" and not str(block.get("text") or "").strip()


def drop_empty_text_blocks(payload: dict) -> dict:
    """Return ``payload`` without whitespace-only ``text`` blocks in ``messages``.

    Anthropic rejects them (``messages: text content blocks must be non-empty``). One gets
    into the history whenever a Claude 5 reply streams with no tools bound — the
    post-``request_decision`` closing call is one — because langchain-anthropic then coerces
    text deltas to strings while the always-on thinking still arrives as a block, so the
    merged message is ``["", {thinking}, "text"]`` and ``""`` replays as an empty text
    block. Fixing it on the wire also heals sessions already checkpointed with one. A
    message left with no blocks keeps a single placeholder so the turn order stays valid.
    New containers only; the stored history is untouched.
    """
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return payload
    out: list[Any] = []
    changed = False
    for msg in messages:
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list) and any(_is_empty_text(b) for b in content):
            kept = [b for b in content if not _is_empty_text(b)]
            msg = {**msg, "content": kept or [{"type": "text", "text": "(no text)"}]}
            changed = True
        out.append(msg)
    return {**payload, "messages": out} if changed else payload


def current_oauth_token(*, force: bool = False) -> str:
    """The Claude OAuth access token, re-resolved at most every :data:`_TOKEN_TTL_S`.

    ``force=True`` bypasses the cache — for the case where the cached value is precisely
    the one that just failed.
    """
    global _token_cache
    now = time.monotonic()
    if not force and _token_cache is not None and now - _token_cache[1] < _TOKEN_TTL_S:
        return _token_cache[0]
    token = (resolve_anthropic_oauth().access_token or "").strip()
    _token_cache = (token, now)
    return token


def _reset_token_cache() -> None:
    """Drop the cached token (tests, and an explicit sign-in/disconnect)."""
    global _token_cache
    _token_cache = None


_INSTALL_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def _claude_code_version_from_install(cmd: str) -> str | None:
    """The installed Claude Code version read off disk — WITHOUT executing the CLI.

    The native installer symlinks ``~/.local/bin/claude`` → ``…/claude/versions/<version>``;
    an npm install resolves to ``…/@anthropic-ai/claude-code/cli.js`` with its
    ``package.json`` beside it. Executing ``claude --version`` instead stalled every
    anthropic-oauth agent's boot by the full 5s timeout on the first start after Claude Code
    auto-updated: macOS scans a freshly installed ~300 MB binary on its first exec (measured
    ~4s), and that first exec landed inside graph compile (warBoss/threeDee 5.3–6.2s vs ~0.7s).
    None when neither layout matches — the caller then falls back to running the CLI."""
    found = shutil.which(cmd)
    if not found:
        return None
    real = Path(os.path.realpath(found))
    if _INSTALL_VERSION_RE.match(real.name):
        return real.name
    for parent in (real.parent, real.parent.parent):
        try:
            doc = json.loads((parent / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict) or doc.get("name") != "@anthropic-ai/claude-code":
            continue
        version = doc.get("version")
        if isinstance(version, str) and _INSTALL_VERSION_RE.match(version):
            return version
    return None


def _claude_code_version() -> str:
    global _version_cache
    if _version_cache is not None:
        return _version_cache
    for cmd in ("claude", "claude-code"):
        installed = _claude_code_version_from_install(cmd)
        if installed:
            _version_cache = installed
            return installed
    for cmd in ("claude", "claude-code"):
        try:
            out = subprocess.run([cmd, "--version"], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        if out.returncode == 0 and out.stdout.strip():
            token = out.stdout.strip().split()[0]
            if token and token[0].isdigit():
                _version_cache = token
                return token
    _version_cache = _CLAUDE_CODE_VERSION_FALLBACK
    return _version_cache


def oauth_default_headers() -> dict[str, str]:
    """The identity + beta headers every OAuth request must carry."""
    return {
        "anthropic-beta": _OAUTH_BETAS,
        "User-Agent": f"claude-code/{_claude_code_version()} (external, cli)",
    }


def _stream_args_tool_names(tools: Any) -> set[str]:
    """Names of the ``tools`` whose source tool declares ``metadata={"stream_args": …}``.

    ADR 0118 D3: a write tool (show/update/rewrite_artifact) tags the string argument the
    server streams as a live inline preview. Only the source ``BaseTool`` carries that
    metadata — by the time the Anthropic request payload is built the tools are wire-format
    dicts (name + schema) — so we read it off the bound objects and match by name later.
    Resolving from the bound set (not a hard-coded list) keeps any future ``stream_args``
    tool in sync automatically. Mirrors ``server.turn_stream._stream_args_map``.
    """
    names: set[str] = set()
    for tool in tools or []:
        meta = getattr(tool, "metadata", None)
        name = getattr(tool, "name", None)
        if isinstance(meta, dict) and isinstance(name, str) and meta.get("stream_args"):
            names.add(name)
    return names


try:
    import anthropic
    from langchain_anthropic import ChatAnthropic
    from langchain_anthropic.chat_models import (
        _get_default_async_httpx_client,
        _get_default_httpx_client,
    )

    class _InteractiveRetry:
        """Return long provider cooldowns to the operator, never sleep through them.

        Keep the SDK's transient retry/auth policy, but a requested delay over ten
        seconds belongs in the error response. In particular, subscription resets
        must not turn into repeated first-token stalls (#4205).
        """

        def _make_status_error(self, message, *, body, response):
            if response.status_code == 429:
                anthropic_response_hook(response)
            return super()._make_status_error(message, body=body, response=response)

        def _should_retry(self, response):
            delay = provider_retry_delay(response.headers)
            if delay is not None and delay > 10:
                return False
            return super()._should_retry(response)

    class _InteractiveAnthropic(_InteractiveRetry, anthropic.Anthropic):
        pass

    class _AsyncInteractiveAnthropic(_InteractiveRetry, anthropic.AsyncAnthropic):
        pass

    class _OAuthChatAnthropic(ChatAnthropic):
        """``ChatAnthropic`` that authenticates with a Bearer OAuth token.

        Overrides the single ``_client_params`` assembly point to drop ``api_key``
        (which would send ``x-api-key``) and pass the SDK's ``auth_token`` (which
        sends ``Authorization: Bearer``). If a future ``langchain-anthropic`` renames
        or restructures ``_client_params``, ``test_anthropic_oauth`` fails loudly.
        """

        oauth_token: str = ""
        # Names of bound tools that declared ``stream_args`` — captured in ``bind_tools``
        # (where the source tool's metadata is still visible) and consumed in
        # ``_get_request_payload`` to flip on ``eager_input_streaming`` (ADR 0118 D3, #4120).
        _stream_args_tool_names: set[str] = PrivateAttr(default_factory=set)
        # model.strip_prior_turn_thinking (#4415) — set by build_anthropic_oauth_llm.
        _strip_prior_thinking: bool = PrivateAttr(default=False)
        # Ask for thinking text on a model that thinks with no ``thinking`` field (#6017) —
        # set by build_anthropic_oauth_llm.
        _show_default_thinking: bool = PrivateAttr(default=False)

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            """Record which bound tools declare ``stream_args`` before binding.

            Tool metadata lives only on the source ``BaseTool`` objects passed here; the
            request payload sees Anthropic-format dicts, so we remember the names now and
            match by name in ``_get_request_payload`` to enable input streaming on exactly
            those tools (#4120). Otherwise a pass-through to stock ``ChatAnthropic``.
            """
            self._stream_args_tool_names = _stream_args_tool_names(tools)
            return super().bind_tools(tools, **kwargs)

        @cached_property
        def _client_params(self) -> dict[str, Any]:
            params = dict(ChatAnthropic._client_params.func(self))  # type: ignore[attr-defined]
            params.pop("api_key", None)
            params["auth_token"] = self.oauth_token
            return params

        def _http_client_params(self) -> dict[str, Any]:
            # Match ChatAnthropic's transport construction, including its proxy and
            # shared pool. Wire tests pin this private upstream integration seam.
            params = {"base_url": self._client_params["base_url"]}
            if "timeout" in self._client_params:
                params["timeout"] = self._client_params["timeout"]
            if self.anthropic_proxy:
                params["anthropic_proxy"] = self.anthropic_proxy
            return params

        @cached_property
        def _client(self):
            return _InteractiveAnthropic(
                **self._client_params,
                http_client=with_anthropic_headers(_get_default_httpx_client(**self._http_client_params())),
            )

        @cached_property
        def _async_client(self):
            return _AsyncInteractiveAnthropic(
                **self._client_params,
                http_client=with_anthropic_headers(
                    _get_default_async_httpx_client(**self._http_client_params()),
                    asynchronous=True,
                ),
            )

        def _refresh_oauth_token(self) -> None:
            """Push the CURRENT credential into the live SDK clients, before each request.

            The token used to be resolved once, at graph build, and frozen into the client
            for the life of the process — ``_client_params`` is a ``cached_property``, so
            even reassigning ``oauth_token`` wouldn't have moved it. Anything that rotates
            the shared Claude credential then broke the agent permanently, and this setup
            rotates it *by doing its job*: a board agent dispatching its own Claude Code
            coders shares their keychain login, and each of their runs can refresh it,
            invalidating the access token this process is still presenting. Every call then
            401s as "revoked" while ``/api/config/oauth-status`` — which reads the store
            live — kept reporting a healthy sign-in. The introspection surface and the
            running graph disagreeing is what made it so hard to diagnose (#2582).

            The SDK's ``auth_headers`` is a live property over ``client.auth_token``, so
            updating that attribute is enough: no client rebuild, no reconnect, no dropped
            connection pool.
            """
            try:
                token = current_oauth_token()
            except Exception:  # noqa: BLE001 — a transient store read must not kill a live turn
                log.warning(
                    "[anthropic-oauth] could not re-resolve the access token — keeping the current one",
                    exc_info=True,
                )
                return
            if not token or token == self.oauth_token:
                return
            self.oauth_token = token
            for client in (getattr(self, "_client", None), getattr(self, "_async_client", None)):
                if client is not None:
                    client.auth_token = token
            log.info("[anthropic-oauth] the access token rotated — refreshed the live client")

        def _get_request_payload(self, *args: Any, **kwargs: Any) -> dict:
            """Every request this client sends carries the exact identity first block.

            Shaping lives HERE — the one place every Messages call (``invoke``/``stream``,
            sync and async) assembles its body — not only in ``ClaudeCodeIdentityMiddleware``,
            which sees just the agent's main model calls. Anything that calls the model
            directly bypassed it: langchain's ``SummarizationMiddleware`` invokes it with a
            bare string (no system at all), so with ``compaction.trigger`` set the compaction
            call got the OAuth enforcement's fake 429 and killed the turn. Titles, memory
            distill, judges and probes are the same shape; doing it at the client means a
            new call site can't regress. If langchain-anthropic renames this hook,
            ``tests/test_oauth_identity_every_call.py`` fails on the wire body.
            """
            payload = super()._get_request_payload(*args, **kwargs)
            payload["system"] = shape_oauth_system(payload.get("system"))
            # No empty text block ever reaches Anthropic: one in the checkpointed history is a
            # 400 on every later call, so the session silently lives on the fallback model.
            try:
                payload = drop_empty_text_blocks(payload)
            except Exception:  # noqa: BLE001 — a scrub must never be what fails a turn
                log.warning("[anthropic-oauth] empty-text scrub skipped", exc_info=True)
            # Every inline image inside Anthropic's limits (a 400 on one oversized image in
            # the checkpointed history otherwise poisons the session for good). Builds new
            # containers, so the stored history is untouched; never breaks a request.
            try:
                from graph.image_limits import clamp_request_images

                payload = clamp_request_images(payload)
            except Exception:  # noqa: BLE001 — clamping must never be what fails a turn
                log.warning("[anthropic-oauth] image clamping skipped", exc_info=True)
            # Hidden thinking streams nothing, so a long think looked like a stall and was
            # aborted (#6017). Set on the body, not the client's ``thinking`` field: that
            # makes langchain drop a forced ``tool_choice``, which this shape accepts.
            if self._show_default_thinking and "thinking" not in payload:
                payload["thinking"] = {"type": "adaptive", "display": "summarized"}
            # Completed prior turns' thinking blocks are replayed as billed input on the 5.5
            # models; dropping that leading run is accepted by preserved thinking (#4415).
            if self._strip_prior_thinking:
                try:
                    from graph.thinking_history import strip_prior_turn_thinking

                    payload = strip_prior_turn_thinking(payload)
                except Exception:  # noqa: BLE001 — an optimisation, never a failure
                    log.warning("[anthropic-oauth] prior-turn thinking strip skipped", exc_info=True)
            # Stream the arguments of write tools as they arrive so the D3 inline preview
            # streams, instead of landing in one burst at message end (#4120). Scoped to
            # tools whose source tool declared ``stream_args`` (resolved by name from the
            # set captured in ``bind_tools``); a plain tool is left untouched.
            if self._stream_args_tool_names:
                for tool in payload.get("tools") or []:
                    if isinstance(tool, dict) and tool.get("name") in self._stream_args_tool_names:
                        tool["eager_input_streaming"] = True
            return payload

        def _lane_key(self) -> str:
            """The ADR 0115 in-flight lane for this client: ``anthropic-oauth|<model>`` (D1,
            #3760) — the anthropic-oauth path talks to Anthropic directly, not the gateway,
            so its lane is keyed by the provider and model, not a base URL."""
            return f"anthropic-oauth|{self.model}"

        # The four request entry points. Overridden explicitly rather than hooked deeper so
        # that a langchain-anthropic rename fails loudly in test_anthropic_oauth, the same
        # contract `_client_params` above relies on.
        def _generate(self, *args: Any, **kwargs: Any) -> Any:
            self._refresh_oauth_token()
            return super()._generate(*args, **kwargs)

        def _stream(self, *args: Any, **kwargs: Any) -> Any:
            self._refresh_oauth_token()
            yield from super()._stream(*args, **kwargs)

        async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
            self._refresh_oauth_token()
            # Non-streaming generation holds one in-flight slot around the call (ADR 0115
            # D3/D6, #3760). `_held_lane_slot` marks the lane held for the duration, so if
            # `super()._agenerate` hands off to `self._astream` (which also wraps this lane)
            # it reuses THIS slot instead of asking for a second one and deadlocking a
            # `max_inflight: 1` lane. `max_inflight` 0 (the default) keeps it a pass-through.
            from graph.image_limits import aprewarm
            from graph.llm import _held_lane_slot

            await aprewarm(args[0] if args else kwargs.get("messages"))  # off-loop image work
            async with _held_lane_slot(self._lane_key()):
                return await super()._agenerate(*args, **kwargs)

        async def _astream(self, *args: Any, **kwargs: Any) -> Any:
            self._refresh_oauth_token()
            # Enforce request_timeout on the stream ITSELF (#3699). ChatAnthropic's
            # `max_retries` retries the request START, and an httpx read timeout only
            # bounds a single socket read — neither bounds an SSE stream that stays open
            # and silent, which is how a 262K-token lead-agent call hung >17 min under
            # `request_timeout: 120`. The shared guard raises a retryable StreamStallTimeout
            # on the time-to-first-token / inter-chunk idle deadline; a stall before any
            # content reconnects within `max_retries`, then the turn fails with a clear
            # error naming this provider/model. `lane` acquires one ADR 0115 in-flight slot
            # per attempt, outside the guard so wait time never counts toward request_timeout
            # (D4). Imported lazily to keep this module's import off the default gateway path
            # (and clear of any import cycle with graph.llm).
            from graph.image_limits import aprewarm
            from graph.llm import _guarded_reconnecting_stream, _stream_timeout_s

            await aprewarm(args[0] if args else kwargs.get("messages"))  # off-loop image work

            async for chunk in _guarded_reconnecting_stream(
                lambda: super(_OAuthChatAnthropic, self)._astream(*args, **kwargs),
                timeout=_stream_timeout_s(self.default_request_timeout),
                max_retries=self.max_retries or 0,
                label=f"anthropic-oauth model {self.model!r}",
                lane=self._lane_key(),
            ):
                yield chunk

    _IMPORT_ERROR: Exception | None = None
except Exception as exc:  # noqa: BLE001 — surfaced with an actionable message at build time
    _OAuthChatAnthropic = None  # type: ignore[assignment]
    _IMPORT_ERROR = exc


def resolve_claude_model_name(
    config: "LangGraphConfig", model_name: str | list[str] | None = None
) -> str:
    """The concrete Claude model id this native-OAuth call will build against.

    ``model_name`` (a per-slot override, e.g. an aux/subagent tier) wins; an empty/None
    override INHERITS the lead ``config.model_name`` — the coherent pair travels together
    (ADR 0097) — never the ``protolabs/reasoning`` gateway-alias dataclass default via
    some other layer. Raises a clear ``RuntimeError`` when the resolved id is empty or a
    '/'-bearing gateway alias (meaningless to Anthropic).

    Config load reconciles the aux/subagent/fallback slots ahead of this
    (``graph.config._reconcile_slot_providers``), so a raise here now means the LEAD pair
    itself is incoherent — surfaced at load, not discovered here on a live delegation.

    ``model_name`` and ``config.model_name`` may each be a scalar or an ADR 0133 role
    chain (a list): the override's chain wins when non-empty, else the lead chain, and the
    PRIMARY entry is resolved. Normalizing through ``_as_chain`` is what keeps a
    list-valued ``model.name`` from raising on the old ``.strip()``; the '/'-alias guard
    below still fires on that primary entry, so an all-alias lead chain surfaces here
    exactly as a scalar alias lead did.
    """
    from graph.config import _as_chain

    chain = _as_chain(model_name) or _as_chain(config.model_name)
    name = chain[0] if chain else ""
    if not name or "/" in name:
        # A gateway alias like "protolabs/reasoning" is meaningless to Anthropic —
        # anthropic-oauth needs a real Claude model id.
        raise RuntimeError(
            f"model.provider is 'anthropic-oauth' but model.name={name!r} is not a Claude "
            "model id (e.g. 'claude-sonnet-4-5', 'claude-opus-4-1').\n"
            "A '/' in the name means a gateway alias, which usually means the two halves "
            "came from different config layers: set model.provider and model.name TOGETHER "
            "on this agent (they are one decision), or clear both so it inherits a "
            "coherent pair from the host."
        )
    return name


# Manual thinking budgets (``thinking: {type: "enabled", budget_tokens: N}``) per effort —
# only for the models that predate adaptive thinking (see :func:`claude_thinking_kwargs`).
_LEGACY_THINKING_BUDGETS = {"low": 4096, "medium": 8192, "high": 16384, "xhigh": 24576, "max": 24576}
_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
# Effort spellings other providers use that have an obvious Anthropic equivalent.
_EFFORT_ALIASES = {"minimal": "low"}
_CLAUDE_VERSION = re.compile(r"^claude-(?:opus|sonnet|haiku|fable|mythos)-(\d+)(?:-(\d{1,2}))?(?:-|$)")
_CLAUDE_3_FAMILY = re.compile(r"^claude-(?:instant|\d)(?:[-.]|$)")


def _claude_version(model: str) -> tuple[int, int] | None:
    """``(major, minor)`` of a Claude model id, or None when the id doesn't say.

    ``claude-opus-5-5`` → (5, 5); ``claude-sonnet-4-20250514`` → (4, 0) (an 8-digit date
    is not a minor version); ``claude-3-7-sonnet-latest`` → (3, 7).
    """
    m = _CLAUDE_VERSION.match(model)
    if m:
        return int(m.group(1)), int(m.group(2) or 0)
    m = re.match(r"^claude-(\d)(?:-(\d))?-", model)
    if m:
        return int(m.group(1)), int(m.group(2) or 0)
    if _CLAUDE_3_FAMILY.match(model):
        return 3, 0
    return None


def claude_thinking_kwargs(
    model: str, *, thinking: str = "", effort: str | None = None, max_tokens: int | None = None
) -> dict[str, Any]:
    """``ChatAnthropic`` kwargs for ``model.thinking`` / reasoning effort on ``model`` (#4418).

    Anthropic's thinking request shape depends on the model family (checked against the
    platform docs' per-model thinking table, 2026-10-20):

    - **Claude 4.6 and newer** (Opus 4.6/4.7/4.8/5/5.5, Sonnet 4.6/5/5.5, Haiku 5.5,
      Fable/Mythos 5.x) — adaptive thinking: ``thinking: {type: "adaptive"}`` with depth
      set by ``output_config.effort``. ``budget_tokens`` is a 400 on 4.7+ and every 5.x
      model (deprecated on 4.6). ``display: "summarized"`` keeps the thinking text visible
      (the 4.7+ default is ``"omitted"``, which streams empty thinking blocks).
    - **Before 4.6** (Opus/Sonnet/Haiku 4.5, Opus 4.1, Sonnet/Opus 4, Claude 3.x) — the
      manual budget: ``thinking: {type: "enabled", budget_tokens: N}`` scaled by effort.
      Adaptive thinking is a 400 there, and ``effort`` is not sent.

    An unrecognised id is treated as current (adaptive): every model released since 4.6
    rejects ``budget_tokens``, so that is the shape a new model will accept.

    ``thinking == "disabled"`` sends no ``thinking`` field — on 4.6–4.8 that is thinking
    off; on the 5.x family thinking can't be disabled (an explicit ``disabled`` is a 400
    on Opus 5.5), so effort is the only control and still rides ``output_config``.
    """
    raw = (effort or "").strip().lower()
    level = _EFFORT_ALIASES.get(raw, raw) or None
    if level is not None and level not in _EFFORT_LEVELS:
        log.warning("[anthropic-oauth] ignoring unknown reasoning effort %r for %s", effort, model)
        level = None
    wants_thinking = thinking == "enabled" or (level is not None and thinking != "disabled")
    if not wants_thinking and level is None:
        return {}

    version = _claude_version(model)
    if version is not None and version < (4, 6):
        if not wants_thinking:
            return {}
        budget = _LEGACY_THINKING_BUDGETS.get(level or "medium", 8192)
        if max_tokens:
            # budget_tokens must be >= 1024 and < max_tokens, or the request 400s.
            if max_tokens <= 1024:
                return {}
            budget = min(budget, max_tokens - 1)
        return {"thinking": {"type": "enabled", "budget_tokens": budget}}

    out: dict[str, Any] = {}
    if wants_thinking:
        out["thinking"] = {"type": "adaptive", "display": "summarized"}
    if level is not None:
        if level == "xhigh" and version is not None and version < (4, 7):
            level = "high"  # xhigh arrived with Opus 4.7; 4.6 takes low/medium/high/max
        out["output_config"] = {"effort": level}
    return out


def build_anthropic_oauth_llm(
    config: "LangGraphConfig",
    *,
    model_name: str | None = None,
    reasoning_effort: str | None = None,
) -> Any:
    """Build a Bearer-authenticated ``ChatAnthropic`` for ``model.provider: anthropic-oauth``.

    ``model_name`` overrides ``config.model_name`` (used for aux/subagent slots).
    Raises ``OAuthCredentialError`` when no Claude Code token is available, and a
    clear ``RuntimeError`` if ``langchain-anthropic`` isn't installed.
    """
    if _OAuthChatAnthropic is None:
        raise RuntimeError(
            "model.provider is 'anthropic-oauth' but langchain-anthropic is not "
            f"importable ({_IMPORT_ERROR}). Install it: `uv sync` / `pip install langchain-anthropic`."
        )

    creds = resolve_anthropic_oauth()  # raises OAuthCredentialError if none
    name = resolve_claude_model_name(config, model_name)

    token = (creds.access_token or "").strip()
    if not token:
        # resolve_anthropic_oauth raises when there's no credential, so this only guards
        # a malformed store — but an empty token would reach Anthropic as "no api key
        # passed in" (a confusing 401), so fail clearly instead.
        raise RuntimeError("anthropic-oauth resolved an empty access token — sign in again.")

    kwargs: dict[str, Any] = {
        "model": name,
        "oauth_token": token,
        # ChatAnthropic requires *some* api_key value even though we override it away;
        # a sentinel makes an accidental x-api-key leak obvious in a capture.
        "api_key": "oauth-via-auth-token",
        "max_tokens": config.max_tokens,
        # NOTE: we do NOT send `temperature`. The current Claude models (the 5 family and
        # newer) reject it ("`temperature` is deprecated for this model"), and it's not a
        # knob worth breaking every turn over — omit it and let the model default.
        #
        # ChatAnthropic's timeout field is `default_request_timeout` (`timeout` is only its
        # alias); pass the canonical name so the configured request_timeout unambiguously
        # reaches the client and the streaming guard in `_astream` can read it back (#3699).
        "default_request_timeout": config.request_timeout,
        "max_retries": config.llm_max_retries,
        "streaming": True,
        "stream_usage": True,
        "default_headers": oauth_default_headers(),
    }
    effort = reasoning_effort if reasoning_effort is not None else config.reasoning_effort
    kwargs.update(claude_thinking_kwargs(name, thinking=config.thinking, effort=effort, max_tokens=config.max_tokens))

    llm = _OAuthChatAnthropic(**kwargs)
    llm._strip_prior_thinking = bool(getattr(config, "strip_prior_turn_thinking", False))
    # 5.x thinks by default with ``display: "omitted"``; sending adaptive there changes only
    # what we see. 4.x doesn't think unless asked, so it is left alone. ``disabled`` asked for
    # no thinking field and keeps that.
    llm._show_default_thinking = config.thinking != "disabled" and (_claude_version(name) or (0, 0)) >= (5, 0)
    return llm
