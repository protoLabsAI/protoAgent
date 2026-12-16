"""Console read-layer for native OAuth providers (ADR 0097).

Powers the setup wizard + Settings: "is the user signed in?" and "what models can
this subscription run?" — so nobody has to hand-edit YAML or guess a model id. Both
answers are read-only probes; nothing here refreshes or writes a token (the status
check must be a safe, repeatable poll).
"""

from __future__ import annotations

import logging
import os
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

import httpx

from graph.providers import NATIVE_OAUTH_PROVIDERS
from graph.providers import oauth as _oauth

if TYPE_CHECKING:
    from graph.config import LangGraphConfig

log = logging.getLogger("protoagent.providers.discovery")


# How long a credential survives without a human (#2549). `signed_in: true` covers
# three materially different situations, and a fleet dashboard that sees only the
# boolean can't tell "durable" from "decaying".
DURABILITY_MANAGED = "managed"  # our store, our refresh token — refreshed on use
DURABILITY_BORROWED = "borrowed"  # a vendor CLI's login: alive while THAT human uses it
DURABILITY_STATIC = "static"  # an env token: never refreshed, never inspectable


@dataclass(frozen=True)
class OAuthStatus:
    provider: str
    signed_in: bool
    source: str  # where the credential came from ("" when not signed in)
    detail: str  # human context: plan, account, expiry — "" when unknown
    hint: str  # the exact sign-in step when not signed in ("" when signed in)
    # Machine-readable liveness, so a headless operator can ALERT rather than wait for
    # a failed job to be the first signal (#2549). The numbers were always right there
    # — `_anthropic_status` read `expires_at` and `_codex_status` called
    # `_jwt_is_expiring`; both then reduced the answer to a prose fragment and dropped
    # it. `None` means genuinely unknown (an opaque env token), never "fine".
    expires_at: float | None = None  # epoch seconds for the ACCESS token
    refreshable: bool = False  # a refresh token is present and we will use it
    durability: str = ""  # one of DURABILITY_* ("" when signed out)

    def as_dict(self) -> dict:
        return asdict(self)


# Both hints used to lead with the vendor CLI, and the Claude one offered
# CLAUDE_CODE_OAUTH_TOKEN as the co-equal alternative — which is the one path
# protoAgent NEVER refreshes and cannot inspect, so it reads green until it 401s.
# For a container that was the natural-looking option, i.e. the guidance steered
# away from the durable answer toward the brittle one (#2549). The operator-API
# sign-in leads now: it is headless-friendly by construction (Codex is a device
# code; the Claude PKCE flow displays a code rather than needing a redirect
# listener), and the credential lands in our own refreshed store.
_SIGN_IN_HINTS = {
    "anthropic-oauth": 'POST /api/config/oauth/start {"provider":"anthropic-oauth"} and '
    "approve on any device — the credential lands in protoAgent's own refreshed store. "
    "In the console: Settings → Model → Connected account. Signing in with the Claude "
    "Code CLI (`claude`) also works. CLAUDE_CODE_OAUTH_TOKEN is a bootstrap/override "
    "only — it is never refreshed.",
    "openai-codex": 'POST /api/config/oauth/start {"provider":"openai-codex"} and enter '
    "the device code on any device — the credential lands in protoAgent's own refreshed "
    "store. In the console: Settings → Model → Connected account. Signing in with the "
    "Codex CLI (`codex`) also works; protoAgent imports that credential once and keeps "
    "its own refreshed copy.",
}


def _epoch(value: object, *, scale: float = 1.0) -> float | None:
    """A timestamp we can actually publish, or None. Never a guess."""
    return float(value) / scale if isinstance(value, (int, float)) else None


def _jwt_expiry(access_token: str) -> float | None:
    """The ``exp`` claim of a JWT access token, or None if it isn't readable.

    ``_jwt_is_expiring`` already parses this and throws the number away. Read-only and
    total: a malformed token yields None (unknown), never an exception — a status poll
    must never be the thing that breaks."""
    if not isinstance(access_token, str) or access_token.count(".") != 2:
        return None
    try:
        return _epoch(_oauth._b64url_json(access_token.split(".")[1]).get("exp"))
    except Exception:  # noqa: BLE001 — an unparseable token is "unknown", not an error
        return None


def _anthropic_status() -> OAuthStatus:
    if os.environ.get(_oauth._CLAUDE_ENV_VAR, "").strip():
        # An opaque string we cannot inspect and never refresh: no expiry to report,
        # and `static` so a dashboard doesn't read it as equivalent to a live login.
        return OAuthStatus(
            "anthropic-oauth",
            True,
            "env",
            "CLAUDE_CODE_OAUTH_TOKEN (not refreshed — set once, replace by hand)",
            "",
            durability=DURABILITY_STATIC,
        )
    # An expired store that can't refresh doesn't hide a live Claude Code login: the
    # resolver falls through to it (#5967), so status must report what calls will use.
    dead_store: OAuthStatus | None = None
    store = _oauth._read_anthropic_store()
    if store:
        exp = _epoch(store.get("expires_at"))
        refreshable = bool(str(store.get("refresh_token", "") or "").strip())
        detail = "Claude subscription (signed in here)"
        if exp is not None and exp <= _oauth._now():
            if not refreshable:
                dead_store = OAuthStatus(
                    "anthropic-oauth",
                    False,
                    "instance_store",
                    f"{detail} (expired)",
                    "The stored login cannot refresh. Sign in again.",
                    expires_at=exp,
                    refreshable=False,
                    durability=DURABILITY_STATIC,
                )
        if dead_store is None:
            if exp is not None and exp <= _oauth._now():
                detail += " (token will refresh on use)"
            return OAuthStatus(
                "anthropic-oauth",
                True,
                "instance_store",
                detail,
                "",
                expires_at=exp,
                refreshable=refreshable,
                durability=DURABILITY_MANAGED if refreshable else DURABILITY_STATIC,
            )
    # File on Linux/WSL; the Keychain item on macOS — same document shape.
    expired_borrowed: OAuthStatus | None = None
    for source, doc in (
        ("credentials_file", _oauth._read_claude_credentials_file()),
        ("keychain", _oauth._read_claude_keychain()),
    ):
        oauth = (doc or {}).get("claudeAiOauth") if isinstance(doc, dict) else None
        if isinstance(oauth, dict) and str(oauth.get("accessToken", "") or "").strip():
            plan = str(oauth.get("subscriptionType", "") or "").strip()
            detail = f"{plan} plan" if plan else "Claude Code credentials"
            expires_at = _epoch(oauth.get("expiresAt"), scale=1000.0)
            # The CLI's own document, in milliseconds. We read it; we don't refresh it —
            # that stays the CLI's job, which is exactly what makes it `borrowed`.
            if expires_at is not None and expires_at <= _oauth._now():
                expired_borrowed = OAuthStatus(
                    "anthropic-oauth",
                    False,
                    source,
                    f"{detail} (expired)",
                    "Claude Code's borrowed login expired. Sign in here for an independently "
                    "refreshable login, or re-authenticate Claude Code.",
                    expires_at=expires_at,
                    refreshable=False,
                    durability=DURABILITY_BORROWED,
                )
                # A stale credentials file must not mask a newer Keychain login.
                continue
            return OAuthStatus(
                "anthropic-oauth",
                True,
                source,
                detail,
                "",
                expires_at=expires_at,
                refreshable=False,
                durability=DURABILITY_BORROWED,
            )
    if dead_store is not None:
        return dead_store
    if expired_borrowed is not None:
        return expired_borrowed
    return OAuthStatus("anthropic-oauth", False, "", "", _SIGN_IN_HINTS["anthropic-oauth"])


def _codex_status() -> OAuthStatus:
    """Read-only: is a Codex token present (our store or the CLI file), unexpired?
    Never refreshes or writes — a status poll must be side-effect-free."""
    from infra.paths import instance_paths

    # ONLY protoAgent's own store counts as signed in. Reading the Codex CLI's file
    # here reported `signed_in: True` off a credential we do not own and may not be
    # able to use — including a long-dead one, which still rendered as a green
    # "connected" account in the console while every turn 401'd. A CLI login is an
    # offer to import, not a session; `import_available` says so without claiming it.
    store = _oauth._codex_store_path(instance_paths())
    tokens = _oauth._read_codex_tokens(store)
    source = "instance_store"
    if not tokens or not str(tokens.get("access_token", "") or "").strip():
        hint = _SIGN_IN_HINTS["openai-codex"]
        if _oauth._usable_cli_tokens() is not None:
            hint = (
                "The Codex CLI holds a usable login you can import — that transfers it, so "
                "the CLI will need `codex login` afterwards. " + hint
            )
        return OAuthStatus("openai-codex", False, "", "", hint)
    acct = _oauth._codex_account_id(tokens)
    expiring = _oauth._jwt_is_expiring(str(tokens["access_token"]), 0)
    detail = "ChatGPT account" + (f" …{acct[-6:]}" if acct else "")
    if expiring:
        # Token itself is stale but the refresh token is likely still good — we'll
        # refresh transparently on first use, so still "signed in".
        detail += " (token will refresh on use)"
    refreshable = bool(str(tokens.get("refresh_token", "") or "").strip())
    return OAuthStatus(
        "openai-codex",
        True,
        source,
        detail,
        "",
        expires_at=_jwt_expiry(str(tokens["access_token"])),
        refreshable=refreshable,
        durability=(DURABILITY_MANAGED if source == "instance_store" and refreshable else DURABILITY_BORROWED),
    )


def oauth_status(provider: str) -> OAuthStatus:
    """Read-only sign-in status for a native OAuth provider."""
    provider = (provider or "").strip().lower()
    if provider not in ("anthropic-oauth", "openai-codex"):
        raise ValueError(f"not a native OAuth provider: {provider!r}")
    # An explicit disconnect (#2440) reads as signed-out even if a vendor CLI credential
    # is still on disk — otherwise status would say "signed in" while resolution refuses.
    if _oauth.is_disconnected(provider):
        return OAuthStatus(provider, False, "", "disconnected", _SIGN_IN_HINTS[provider])
    return _anthropic_status() if provider == "anthropic-oauth" else _codex_status()


def all_oauth_status() -> list[dict]:
    """Status for every native OAuth provider — the wizard renders all of them."""
    return [oauth_status(p).as_dict() for p in sorted(NATIVE_OAUTH_PROVIDERS)]


# ── model listing ────────────────────────────────────────────────────────────

_MODELS_TIMEOUT_S = 15.0


def _codex_models_once(config: "LangGraphConfig", *, force_refresh: bool) -> tuple[list[str], str, int]:
    """One probe. Returns ``(models, error, status)`` — status 401 means the token was
    rejected, which the caller turns into a refresh-and-retry."""
    try:
        creds = _oauth.resolve_codex_oauth(force_refresh=force_refresh)
    except _oauth.OAuthCredentialError as exc:
        return [], str(exc), 0
    headers = {
        "Authorization": f"Bearer {creds.access_token}",
        "User-Agent": "codex-cli",
        "originator": "codex_cli_rs",
    }
    if creds.account_id:
        headers["ChatGPT-Account-Id"] = creds.account_id
    try:
        resp = httpx.get(
            f"{creds.base_url}/models?client_version=1.0.0",
            headers=headers,
            timeout=_MODELS_TIMEOUT_S,
        )
        if resp.status_code == 401:
            return [], f"Could not list Codex models: {resp.text[:200]}", 401
        resp.raise_for_status()
        models = [str(m.get("slug")) for m in resp.json().get("models", []) if isinstance(m, dict) and m.get("slug")]
        return models, "", resp.status_code
    except httpx.HTTPError as exc:
        return [], f"Could not list Codex models: {exc}", 0


def _list_codex_models(config: "LangGraphConfig") -> tuple[list[str], str]:
    """Probe the account's models, refreshing once if the token is rejected.

    An access token can be invalidated long before its ``exp`` — signing in again on the
    same ChatGPT account ends the previous session — and the backend then answers 401
    while the JWT still looks valid for days. Trusting ``exp`` alone meant that state was
    terminal: nothing refreshed, every call failed the same way, and the refresh token
    was live the whole time. So a 401 is treated as "this token is done" rather than as
    the answer: mark it rejected, refresh, and try once more.
    """
    models, error, status = _codex_models_once(config, force_refresh=False)
    if status != 401:
        return models, error
    if not _oauth.note_codex_auth_rejected():
        return models, error
    retry_models, retry_error, _ = _codex_models_once(config, force_refresh=True)
    return retry_models, retry_error


def _list_anthropic_models() -> tuple[list[str], str]:
    try:
        creds = _oauth.resolve_anthropic_oauth()
    except _oauth.OAuthCredentialError as exc:
        return [], str(exc)
    from graph.providers.anthropic_oauth import oauth_default_headers

    headers = {"Authorization": f"Bearer {creds.access_token}", "anthropic-version": "2023-06-01"}
    headers.update(oauth_default_headers())
    try:
        resp = httpx.get("https://api.anthropic.com/v1/models", headers=headers, timeout=_MODELS_TIMEOUT_S)
        resp.raise_for_status()
        payload = resp.json()
        data = payload.get("data", []) if isinstance(payload, dict) else []
        models = [str(m.get("id")) for m in data if isinstance(m, dict) and m.get("id")]
        if not models:
            return [], "Anthropic returned an empty model list. Enter an exact model ID and test it."
        return models, ""
    except (httpx.HTTPError, ValueError) as exc:
        # Never turn a failed live probe into a fabricated catalog. The setup and
        # settings fields accept an exact model id, and Test connection verifies it.
        return [], f"Could not list Claude subscription models: {exc}. Enter an exact model ID and test it."


def list_provider_models(provider: str, config: "LangGraphConfig") -> tuple[list[str], str]:
    """Return ``(models, error)`` for a native OAuth provider's account.

    Codex is probed live from the account's ``/models`` endpoint; Claude tries the
    Anthropic ``/v1/models`` API. A failed probe returns an honest error; model ids are
    never guessed or served from a hand-maintained catalog.
    """
    provider = (provider or "").strip().lower()
    if provider == "openai-codex":
        return _list_codex_models(config)
    if provider == "anthropic-oauth":
        return _list_anthropic_models()
    raise ValueError(f"not a native OAuth provider: {provider!r}")


def cached_provider_models(provider: str, config: "LangGraphConfig", *, refresh: bool = False):
    """:func:`list_provider_models` through the shared model-list cache.

    Returns a :class:`graph.providers.model_cache.ModelList`. Settings and the pickers
    read through this so a page load doesn't re-probe each subscription, concurrent
    loads share one probe, and a transient probe failure serves the last good list
    (``stale``) instead of dropping the lane's models. ``refresh=True`` is the explicit
    "get models" probe: always live, and it refreshes the cache on success."""
    from graph.providers import model_cache

    provider = (provider or "").strip().lower()
    # Looked up at call time (module global), so a patched lister is honoured.
    return model_cache.get(
        model_cache.native_key(provider),
        lambda: list_provider_models(provider, config),
        refresh=refresh,
    )


def cached_gateway_models(api_base: str, api_key: str = "", *, allow_env_key: bool = True, refresh: bool = False):
    """``graph.config_io.list_gateway_models`` through the shared model-list cache."""
    from graph.providers import model_cache

    def _fetch() -> tuple[list[str], str]:
        from graph.config_io import list_gateway_models

        return list_gateway_models(api_base, api_key, allow_env_key=allow_env_key)

    return model_cache.get(model_cache.gateway_key(api_base, api_key, allow_env_key), _fetch, refresh=refresh)


def _fill_lane(lane: dict, result) -> None:
    lane["models"], lane["error"] = result.models, result.error
    if result.stale:
        # The last good list, kept because the latest probe failed: still selectable,
        # and `error` says why it may be out of date.
        lane["stale"] = True


def _is_auth_rejection(exc: Exception) -> bool:
    """Does this provider error mean "your token is no longer good"?

    Matched on the wire text rather than an exception type: the error arrives wrapped by
    langchain/openai and the discriminating detail is the backend's own code. Kept narrow
    — a 401 or an explicit invalidation, never a generic failure — because the response
    is to spend a single-use refresh token, which must not happen on a timeout.
    """
    text = str(exc).lower()
    if "token_invalidated" in text or "has been invalidated" in text:
        return True
    return "401" in text and ("unauthorized" in text or "authentication" in text or "invalid_request_error" in text)


def validate_oauth_connection(provider: str, model: str, config: "LangGraphConfig") -> tuple[bool, str]:
    """The wizard/Settings "Test connection" for a native OAuth provider.

    Builds the real client and streams a 1-token turn (Codex requires streaming and
    forbids a system message, so it gets a bare user prompt; Anthropic OAuth requires
    the Claude Code identity prefix, so it gets one). Returns ``(ok, error)``.
    """
    provider = (provider or "").strip().lower()
    if provider not in NATIVE_OAUTH_PROVIDERS:
        return False, f"not a native OAuth provider: {provider!r}"
    try:
        from langchain_core.messages import HumanMessage, SystemMessage

        from graph.providers import build_native_oauth_llm
        from graph.providers.anthropic_oauth import CLAUDE_CODE_SYSTEM_PREFIX

        llm = build_native_oauth_llm(provider, config, model_name=(model or "").strip() or None)
        messages = [HumanMessage("Reply with: ok")]
        # Anthropic OAuth requires the Claude Code identity prefix (ClaudeCodeIdentityMiddleware
        # adds it in real turns; this probe bypasses the middleware stack).
        if provider == "anthropic-oauth":
            messages.insert(0, SystemMessage(content=CLAUDE_CODE_SYSTEM_PREFIX))
        got = False
        for _chunk in llm.stream(messages):
            got = True
            break
        if not got:
            return False, "The provider accepted the request but streamed no response."
        return True, ""
    except _oauth.OAuthCredentialError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001 — surface the provider's own error text
        # Same self-heal as the models probe, and this is the surface an operator is
        # most likely to be looking at when a session gets invalidated ("Test connection
        # → 401 token_invalidated"). Marking it here means the NEXT attempt — a retry
        # here, or an ordinary turn — refreshes instead of replaying a dead token.
        if provider == "openai-codex" and _is_auth_rejection(exc):
            if _oauth.note_codex_auth_rejected():
                return False, (
                    f"{exc}\n\nThe stored token was rejected and has been marked for refresh — "
                    "try again and it will mint a fresh one."
                )
        return False, str(exc)


# ── every lane at once (cross-provider model selection) ──────────────────────
# One list spanning the gateway and each signed-in subscription, with each entry
# carrying the qualified slot name that selects it (`graph.llm.split_slot_target`).
# Without this the console could only ever offer ONE provider's models — the
# configured one — so an operator holding a gateway key plus both subscriptions saw
# no way to put Claude on review and Codex on code, even though the runtime routes
# it fine.
_PROVIDER_LABELS = {
    "gateway": "Gateway",
    "anthropic-oauth": "Claude subscription",
    "openai-codex": "ChatGPT subscription",
}


def available_model_lanes(config: "LangGraphConfig") -> list[dict]:
    """Per-connection model lists: ``[{provider, label, configured, models, error}]``.

    One entry per REGISTERED connection (ADR 0106), in config order — so two gateways
    appear as two lanes and the picker can offer both, which the previous fixed triple
    (gateway + the two subscriptions) could not express. ``provider`` carries the
    connection id, which is exactly the prefix that selects it.

    A lane the operator can't use is still returned with ``configured: False`` and a
    reason: "sign in to use Claude" beats silently omitting it. Every probe is network
    I/O and every one is contained — one expired credential must not blank the picker.

    Model lists come through :mod:`graph.providers.model_cache`: a recent list is served
    without a probe, concurrent callers share one probe, and a lane whose probe fails
    keeps its last good list with ``stale: True`` (and the probe's ``error``) rather than
    vanishing from the options.
    """
    lanes: list[dict] = []
    env_key = os.environ.get("OPENAI_API_KEY", "").strip()
    entries = list(getattr(config, "providers", []) or [])
    # An explicitly emptied registry resolves NOTHING (#3128) — zero lanes, no floor. Only
    # a config that never declared one (a bare object) still degrades to the legacy lanes.
    declared_empty = not entries and bool(getattr(config, "providers_declared", False))
    legacy = not entries and not declared_empty
    if legacy:
        # Compatibility floor, the same one `split_slot_target` keeps: a config that
        # never went through `from_dict` (a bare LangGraphConfig, a caller that built one
        # directly) has no registry, and returning ZERO lanes would blank every picker
        # rather than degrade. Fall back to the three lanes this function always
        # reported — gateway plus both subscriptions — so such a caller sees exactly what
        # it saw before. Retires with the legacy fields (no earlier than v0.152.0).
        from graph.config import Provider, note_legacy_registry_floor

        note_legacy_registry_floor("available_model_lanes")
        entries = [Provider(id="gateway", type="openai-compat", label=_PROVIDER_LABELS["gateway"])]
        entries += [Provider(id=t, type=t, label=_PROVIDER_LABELS.get(t, t)) for t in sorted(NATIVE_OAUTH_PROVIDERS)]
    for entry in entries:
        lane: dict = {
            "provider": entry.id,
            "label": entry.display(),
            "configured": False,
            "models": [],
            "error": "",
        }
        if entry.type == "openai-compat":
            if legacy:
                # The synthesized legacy lane IS the old single gateway, so the
                # config-level endpoint and key are its own.
                base = (entry.base_url or getattr(config, "api_base", "") or "").strip()
                key = (entry.api_key or "").strip() or (getattr(config, "api_key", "") or "").strip() or env_key
                lane["configured"] = bool(base and key)
            else:
                # A REGISTERED connection uses only its own endpoint and key. Falling back
                # to `model.api_key`/`OPENAI_API_KEY` would let one connection's credential
                # be sent to another's endpoint — a local vLLM probed with the production
                # gateway's key — which is precisely the coupling the registry removes.
                base = (entry.base_url or "").strip()
                key = (entry.api_key or "").strip()
                # A keyless endpoint is normal (a local vLLM or Ollama wants no auth), so
                # having somewhere to talk to is what "configured" means; the key is passed
                # through when there is one and omitted when there isn't.
                lane["configured"] = bool(base)
            if lane["configured"]:
                try:
                    # No env fallback for a registered connection — a blank key means
                    # this endpoint needs none, not "borrow the global one".
                    _fill_lane(lane, cached_gateway_models(base, key, allow_env_key=legacy))
                except Exception as exc:  # noqa: BLE001 — one lane's outage is not the picker's
                    lane["error"] = str(exc)
            else:
                lane["error"] = (
                    "No API key configured for this connection."
                    if legacy
                    else "No base URL configured for this connection."
                )
        else:
            status = oauth_status(entry.type)
            lane["configured"] = bool(status.signed_in)
            lane["error"] = "" if status.signed_in else (status.hint or "Not signed in.")
            if status.signed_in:
                try:
                    _fill_lane(lane, cached_provider_models(entry.type, config))
                except Exception as exc:  # noqa: BLE001
                    lane["error"] = str(exc)
        lanes.append(lane)
    # A MIGRATED registry only contains the lanes the legacy fields implied — the common
    # `model.provider: openai` + gateway shape yields `[gateway]` alone — so a signed-in
    # Claude or ChatGPT subscription would silently stop being offered, even though the
    # runtime still routes `anthropic-oauth:…` fine (the slot grammar keeps its own floor
    # for exactly that). Append any native lane the registry does not already name, which
    # also honours the rule that an unusable lane is REPORTED with a reason rather than
    # omitted. Retires with the legacy fields (no earlier than v0.152.0).
    # An explicitly emptied registry declines this affordance too (#3128): a config that
    # states it has no connections must not be offered subscription lanes it never named.
    # That is the same "still offering what the operator just deleted" one layer up — and
    # unlike a migrated config, there are no legacy fields here implying anything.
    if declared_empty:
        return lanes
    named = {lane["provider"] for lane in lanes} | {e.type for e in entries}
    for native in sorted(NATIVE_OAUTH_PROVIDERS):
        if native in named:
            continue
        status = oauth_status(native)
        lane = {
            "provider": native,
            "label": _PROVIDER_LABELS.get(native, native),
            "configured": bool(status.signed_in),
            "models": [],
            "error": "" if status.signed_in else (status.hint or "Not signed in."),
        }
        if status.signed_in:
            try:
                _fill_lane(lane, cached_provider_models(native, config))
            except Exception as exc:  # noqa: BLE001 — one lane's outage is not the picker's
                lane["error"] = str(exc)
        lanes.append(lane)
    return lanes


def qualified_model_options(config: "LangGraphConfig") -> list[str]:
    """Flat, deduped ``<provider>:<model>`` options for every usable lane — what a
    per-slot dropdown offers.

    Qualified even when only one lane is configured: an unqualified name silently means
    "whatever model.provider is", so a saved slot value would change meaning the day the
    operator switches providers. Naming the lane makes the choice durable.
    """
    seen: set[str] = set()
    out: list[str] = []
    for lane in available_model_lanes(config):
        if not lane["configured"]:
            continue
        for model in lane["models"]:
            qualified = f"{lane['provider']}:{model}"
            if qualified not in seen:
                seen.add(qualified)
                out.append(qualified)
    return out
