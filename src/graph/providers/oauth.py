"""OAuth-subscription credential resolution for the native providers (ADR 0097).

Two providers authenticate protoAgent's native pipeline with a coding-agent OAuth
subscription instead of a gateway API key. Their credential stories differ, mirroring
what Hermes does (the reference implementation):

- ``anthropic-oauth`` — use an environment override first, then protoAgent's console
  login (box-scoped by default; a legacy instance override remains until promotion),
  then borrow Claude Code's live credentials from ``~/.claude/.credentials.json`` /
  keychain. Anthropic's Agent SDK (2026-06)
  explicitly licenses a third-party app authenticating with a user's Claude subscription,
  so this is sanctioned.

- ``openai-codex`` — OWN one protoAgent credential in the box-scoped store shared by
  every sister by default; an existing legacy instance override remains the resolved
  owner until fleet promotion. The console device flow mints it independently. An operator may instead
  import the Codex CLI's store explicitly; that immediately rotates the single-use
  refresh token and hands the live credential to protoAgent, so the CLI must sign in
  again. The imported store keeps vendor-origin provenance so disconnect will not remotely
  revoke it. Resolution never silently bootstraps a missing store. A rejected store can
  narrowly recover from a different, still-live CLI login. Using
  ChatGPT/Codex OAuth from a third-party app is a grayer ToS area than the Claude path;
  see ADR 0097.

This module resolves *credentials only* — the ``BaseChatModel`` builders live in
:mod:`graph.providers.anthropic_oauth` and :mod:`graph.providers.openai_codex`.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from infra.paths import InstancePaths, atomic_write, box_root, harden_private_file, instance_paths

if TYPE_CHECKING:
    from collections.abc import Iterator

log = logging.getLogger("protoagent.providers.oauth")


# ── Credential lifecycle: per-store lock + explicit-disconnect marker ─────────
#
# ``create_llm`` resolves credentials per turn AND for aux/subagent slots, so two
# consumers in the SAME process can race the read→refresh→write on a single-use refresh
# token (#2441). A per-store ``threading.Lock`` serializes refresh/import writes;
# the stable provider-scope lock also covers warm resolution and disconnect so the resolved
# path cannot change mid-operation. Store locks are keyed by path so overrides remain distinct.
_STORE_LOCKS: dict[str, threading.Lock] = {}
_STORE_LOCKS_GUARD = threading.Lock()

# Explicit disconnect (#2440): a provider listed here must NOT auto-resolve (no Codex-CLI
# re-bootstrap, no stored/CLI Claude token) until an in-console sign-in reconnects it. The
# marker is a tiny owner-only file next to the credential stores.
_DISCONNECT_MARKER = "oauth-disconnected.json"


def _store_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(key)
        if lock is None:
            lock = _STORE_LOCKS[key] = threading.Lock()
        return lock


@contextmanager
def _file_lock(path: Path) -> "Iterator[None]":
    """Best-effort EXCLUSIVE cross-process lock on ``path``'s sidecar, or a no-op.

    ``_store_lock`` is a ``threading.Lock`` — it serializes consumers inside ONE
    process. Once a credential store is shared by every instance on the machine, the
    racers are separate SERVER PROCESSES (the desktop app alone runs several), and a
    single-use refresh token spent twice is a 401 for whoever loses. This closes that
    window.

    Deliberately best-effort: correctness does not depend on it. A refusal that slips
    through is still recovered by re-reading the store and adopting whatever the winner
    wrote (see ``resolve_codex_oauth``), so an unlockable filesystem — a network mount,
    an exotic platform — degrades to the pre-existing behaviour rather than failing the
    turn."""
    lock_path = path.with_suffix(path.suffix + ".lock")
    fh = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+", encoding="utf-8")  # noqa: SIM115 — released in the finally below
        harden_private_file(lock_path)
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    except Exception:  # noqa: BLE001 — a lock we cannot take must not break auth
        log.debug("[oauth] cross-process lock unavailable for %s", lock_path, exc_info=True)
    try:
        yield
    finally:
        if fh is not None:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except Exception:  # noqa: BLE001
                pass
            fh.close()


@contextmanager
def _oauth_scope_lock(provider: str) -> "Iterator[None]":
    """Stable box-level mutation lock acquired before credential path resolution.

    A store may move from an instance override to the box during fleet creation, so a
    lock keyed by the resolved store path is not sufficient: disconnect could resolve
    the old path, wait, and then delete the wrong owner.  Every refresh/sign-in,
    disconnect, and scope transfer takes this provider lock first; per-store locks remain
    the inner serialization for the actual document.
    """
    scope = box_root() / f".{provider}-oauth-scope"
    with _store_lock(scope), _file_lock(scope):
        yield


def _disconnect_marker_path(paths: InstancePaths) -> Path:
    return paths.config_dir / _DISCONNECT_MARKER


def _disconnected_providers(paths: InstancePaths) -> set[str]:
    try:
        doc = json.loads(_disconnect_marker_path(paths).read_text())
    except (OSError, ValueError, json.JSONDecodeError):
        return set()
    return set(doc) if isinstance(doc, list) else set()


def is_disconnected(provider: str, paths: InstancePaths | None = None) -> bool:
    return provider in _disconnected_providers(paths or instance_paths())


def _write_disconnected(paths: InstancePaths, providers: set[str]) -> None:
    path = _disconnect_marker_path(paths)
    if not providers:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(sorted(providers)), mode=0o600)


def _forget_cached_models(provider: str) -> None:
    # A sign-in or disconnect may change which account answers `/models`, so the cached
    # list (graph.providers.model_cache) must not outlive it.
    from graph.providers import model_cache

    model_cache.invalidate(provider)


def _mark_disconnected(paths: InstancePaths, provider: str) -> None:
    _write_disconnected(paths, _disconnected_providers(paths) | {provider})
    _forget_cached_models(provider)


def clear_disconnected(provider: str, paths: InstancePaths | None = None) -> None:
    """An explicit in-console sign-in clears the disconnect intent for ``provider``."""
    paths = paths or instance_paths()
    _write_disconnected(paths, _disconnected_providers(paths) - {provider})
    _forget_cached_models(provider)


class OAuthCredentialError(RuntimeError):
    """No usable OAuth credential could be resolved for a native provider.

    Carries a ``provider`` and a ``relogin`` hint so the caller (create_llm /
    a startup check) can surface an actionable message instead of a bare 401.
    """

    def __init__(self, message: str, *, provider: str, relogin: bool = True) -> None:
        super().__init__(message)
        self.provider = provider
        self.relogin = relogin


# ── Anthropic (Claude Code) — read-live, no store ─────────────────────────────

# The env var Claude Code sets for embedding hosts, and the two credential files
# it writes. ``CLAUDE_CODE_OAUTH_TOKEN`` also holds a `sk-ant-oat…` *setup token*
# a user can paste for a headless box.
_CLAUDE_ENV_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
_CLAUDE_CREDS_FILE = Path.home() / ".claude" / ".credentials.json"
# Refresh 60s early so a token that expires mid-turn isn't handed out.
_ANTHROPIC_REFRESH_SKEW_S = 60
# Claude Code's OAuth endpoints + public client id — used to REFRESH tokens that
# protoAgent's own in-console sign-in minted (graph/providers/oauth_login.py). See the
# ToS note there: minting via this client is opt-in and the operator's call.
_ANTHROPIC_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"  # noqa: S105 — public OAuth endpoint
_ANTHROPIC_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"


@dataclass(frozen=True)
class AnthropicOAuthCreds:
    access_token: str
    source: str  # "env" | "credentials_file" | "keychain" | "instance_store"
    expires_at: float | None = None  # epoch seconds, when known


def _read_claude_credentials_file() -> dict[str, Any] | None:
    try:
        raw = _CLAUDE_CREDS_FILE.read_text()
    except (OSError, ValueError):
        return None
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError:
        log.debug("~/.claude/.credentials.json is not valid JSON")
        return None
    return doc if isinstance(doc, dict) else None


def _read_claude_keychain() -> dict[str, Any] | None:
    """Claude Code's macOS credential store. On macOS the CLI writes the login to
    the Keychain (a "Claude Code-credentials" generic password), NOT
    ``~/.claude/.credentials.json`` — so the file-only read made the borrow-the-CLI-login
    story silently dead on the primary desktop platform (a live provider switch to
    anthropic-oauth failed "No Claude OAuth credential found" with Claude Code signed
    in right there). Same JSON document shape as the credentials file. Returns None
    off-macOS, when the item is absent, or on any error — never raises, bounded wait."""
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:  # absent item exits 44; locked keychain errors similarly
        return None
    try:
        doc = json.loads(proc.stdout.strip())
    except json.JSONDecodeError:
        return None
    return doc if isinstance(doc, dict) else None


def _creds_from_claude_doc(doc: dict[str, Any], source: str) -> AnthropicOAuthCreds | None:
    """The ``claudeAiOauth`` document (credentials file / Keychain item) → creds.
    None when the shape/token is missing or the borrowed token is expired. Claude Code
    owns refresh for its login; handing its known-dead token to every caller only turns
    a local, actionable state into a remote 401."""
    oauth = doc.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return None
    token = str(oauth.get("accessToken", "") or "").strip()
    if not token:
        return None
    exp_ms = oauth.get("expiresAt")
    expires_at = float(exp_ms) / 1000.0 if isinstance(exp_ms, (int, float)) else None
    if expires_at is not None and expires_at <= time.time() + _ANTHROPIC_REFRESH_SKEW_S:
        log.info(
            "[anthropic-oauth] ignoring expired borrowed Claude Code token from %s",
            source,
        )
        return None
    return AnthropicOAuthCreds(access_token=token, source=source, expires_at=expires_at)


def _anthropic_box_store() -> Path:
    return box_root() / "anthropic-oauth.json"


def _anthropic_store_path(paths: InstancePaths | None = None) -> Path:
    """protoAgent's own Claude token copy: an instance override if one exists, else box.

    Same scope rule as the Codex store above, for the same reason — one console sign-in
    should serve every instance on the machine, not just the one you happened to open."""
    instance = (paths or instance_paths()).config_dir / "anthropic-oauth.json"
    return instance if instance.exists() else _anthropic_box_store()


def _read_anthropic_store() -> dict[str, Any] | None:
    try:
        doc = json.loads(_anthropic_store_path().read_text())
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return doc if isinstance(doc, dict) and doc.get("access_token") else None


def _anthropic_account_uuid(doc: dict[str, Any]) -> str | None:
    """The Claude account a token response — or an already-written store — belongs to.

    An ``sk-ant-…`` pair is opaque: unlike a Codex JWT there is nothing to decode after
    the fact, so the token RESPONSE is the only place the account is ever named. Reading
    it there and keeping it is what lets the box-tier promotion tell "the same login,
    refreshed" from "a different person's login" instead of having to defer both (see
    :func:`_oauth_store_account`). Already-stamped stores win, so re-writing one never
    loses the id; otherwise take the response's ``account.uuid``, falling back to the
    organization when a response names only that.
    """
    explicit = doc.get("account_uuid")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    for key in ("account", "organization"):
        node = doc.get(key)
        if isinstance(node, dict):
            uuid = node.get("uuid")
            if isinstance(uuid, str) and uuid.strip():
                return uuid.strip()
    return None


def _write_anthropic_store(tokens: dict[str, Any]) -> None:
    """Persist a freshly minted/refreshed Claude token set. Stamps ``expires_at`` from
    the response's ``expires_in`` so the resolver can refresh proactively, and
    ``account_uuid`` so two copies of this store can later be matched to one login."""
    access = str(tokens.get("access_token", "") or "").strip()
    if not access:
        return
    expires_in = tokens.get("expires_in")
    expires_at = _now() + float(expires_in) if isinstance(expires_in, (int, float)) else None
    path = _anthropic_store_path()
    account = _anthropic_account_uuid(tokens)
    if account is None:
        # A refresh response need not repeat the account block. Carry forward what the
        # store already knows rather than dropping back to an unidentifiable file —
        # the Codex path preserves ``account_id`` across a refresh for the same reason.
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            previous = None
        account = _anthropic_account_uuid(previous) if isinstance(previous, dict) else None
    doc: dict[str, Any] = {
        "access_token": access,
        "refresh_token": str(tokens.get("refresh_token", "") or ""),
        "expires_at": expires_at,
    }
    if account:
        doc["account_uuid"] = account
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(doc), mode=0o600)


def _now() -> float:
    return time.time()


def _refresh_anthropic_tokens(refresh_token: str, *, timeout_s: float = 20.0) -> dict[str, Any]:
    resp = httpx.post(
        _ANTHROPIC_TOKEN_URL,
        json={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": _ANTHROPIC_CLIENT_ID},
        headers={"Content-Type": "application/json"},
        timeout=httpx.Timeout(max(5.0, float(timeout_s))),
    )
    if resp.status_code != 200:
        raise OAuthCredentialError(
            f"Claude token refresh failed (HTTP {resp.status_code}). Sign in again.",
            provider="anthropic-oauth",
            relogin=resp.status_code in {400, 401, 403},
        )
    tokens = resp.json()
    if not str(tokens.get("access_token", "") or ""):
        raise OAuthCredentialError("Claude token refresh returned no access_token.", provider="anthropic-oauth")
    return tokens


@dataclass(frozen=True)
class OAuthAccessToken:
    """Read-only snapshot for usage polling; never contains a refresh token."""

    access_token: str
    account_id: str | None
    source: str


def peek_anthropic_access_token() -> OAuthAccessToken | None:
    """Read the current token, even near expiry, without locks, refreshes or writes.

    Usage respects explicit disconnect even when an environment override exists.
    Account identity is absent for opaque environment tokens; never borrow an id
    from a different credential source.
    """
    try:
        if is_disconnected("anthropic-oauth"):
            return None
        token = os.environ.get(_CLAUDE_ENV_VAR, "").strip()
        if token:
            return OAuthAccessToken(token, None, "env")
        store = _read_anthropic_store()
        if store:
            token = store.get("access_token")
            if isinstance(token, str) and token.strip():
                return OAuthAccessToken(token.strip(), _anthropic_account_uuid(store), "instance_store")
        for source, read in (
            ("credentials_file", _read_claude_credentials_file),
            ("keychain", _read_claude_keychain),
        ):
            doc = read()
            node = doc.get("claudeAiOauth") if isinstance(doc, dict) else None
            token = node.get("accessToken") if isinstance(node, dict) else None
            if isinstance(token, str) and token.strip():
                account = _anthropic_account_uuid(node) or _anthropic_account_uuid(doc)
                return OAuthAccessToken(token.strip(), account, source)
    except Exception:  # Best-effort read; usage must never disturb authentication.
        return None
    return None


def peek_codex_access_token() -> OAuthAccessToken | None:
    """Read our owned store only, following Codex's no-silent-CLI-import rule."""
    try:
        if is_disconnected("openai-codex"):
            return None
        tokens = _read_codex_tokens(_codex_store_path(instance_paths()))
        token = tokens.get("access_token") if tokens else None
        if isinstance(token, str) and token.strip():
            return OAuthAccessToken(token.strip(), _codex_account_id(tokens), "instance_store")
    except Exception:
        return None
    return None


def resolve_anthropic_oauth() -> AnthropicOAuthCreds:
    """Resolve Claude OAuth while holding the stable credential-scope lock."""
    with _oauth_scope_lock("anthropic-oauth"):
        return _resolve_anthropic_oauth_locked()


def _resolve_anthropic_oauth_locked() -> AnthropicOAuthCreds:
    """Return a live Claude OAuth access token, or raise OAuthCredentialError.

    Order (explicit intent first): ``$CLAUDE_CODE_OAUTH_TOKEN`` env → protoAgent's own
    store from in-console sign-in (refreshed when expiring) → ``~/.claude/.credentials.json``
    → the macOS Keychain item Claude Code writes on darwin (same document shape).
    Only our own store is refreshed here; Claude Code owns refresh for its file, and a
    truly-dead CLI token surfaces as a clean 401 the caller maps to a relogin hint.
    """
    env_token = os.environ.get(_CLAUDE_ENV_VAR, "").strip()
    if env_token:
        return AnthropicOAuthCreds(access_token=env_token, source="env")

    # Explicit disconnect (#2440): once disconnected in the console, don't auto-resolve from
    # our store or Claude Code's credentials until an in-console sign-in reconnects. (An
    # explicit CLAUDE_CODE_OAUTH_TOKEN env above still wins — it's deliberate config.)
    if is_disconnected("anthropic-oauth"):
        raise OAuthCredentialError(
            "Claude is disconnected in protoAgent. Sign in again to reconnect.",
            provider="anthropic-oauth",
        )

    # A store that can no longer be refreshed must not strand the agent while Claude Code
    # holds a live login: the caller keeps presenting the dead token, every call 401s as
    # "revoked", and the agent runs on its fallback model for days (desktop fleet, 2026-12-12
    # to 2026-12-15, #5967). Fall through to the borrowed login; raise the store's error only when
    # there is nothing else to use. The store is left in place for an explicit re-sign-in.
    store_error: OAuthCredentialError | None = None
    store = _read_anthropic_store()
    if store:
        access = str(store["access_token"]).strip()
        expires_at = store.get("expires_at")
        expiring = isinstance(expires_at, (int, float)) and expires_at <= _now() + _ANTHROPIC_REFRESH_SKEW_S
        if not expiring:
            return AnthropicOAuthCreds(
                access_token=access,
                source="instance_store",
                expires_at=expires_at if isinstance(expires_at, (int, float)) else None,
            )
        refresh_token = str(store.get("refresh_token", "") or "").strip()
        if not refresh_token:
            store_error = OAuthCredentialError(
                "protoAgent's stored Claude OAuth token has expired and cannot be refreshed. Sign in again.",
                provider="anthropic-oauth",
            )
        else:
            try:
                refreshed = _refresh_anthropic_tokens(refresh_token)
            except OAuthCredentialError as exc:
                if not exc.relogin:
                    # A 429/5xx on the refresh is transient: the stored login is still
                    # the operator's choice, so don't switch accounts over an outage.
                    raise
                store_error = exc
            else:
                # A refresh may not return a new refresh_token — keep the old one.
                refreshed.setdefault("refresh_token", refresh_token)
                _write_anthropic_store(refreshed)
                return AnthropicOAuthCreds(access_token=str(refreshed["access_token"]).strip(), source="instance_store")

    borrowed_expired = False
    for source, doc in (
        ("credentials_file", _read_claude_credentials_file()),
        # macOS: Claude Code's login lives in the Keychain, not the credentials file.
        ("keychain", _read_claude_keychain()),
    ):
        if doc:
            oauth = doc.get("claudeAiOauth")
            exp_ms = oauth.get("expiresAt") if isinstance(oauth, dict) else None
            token = str(oauth.get("accessToken", "") or "").strip() if isinstance(oauth, dict) else ""
            borrowed_expired = borrowed_expired or (
                bool(token)
                and isinstance(exp_ms, (int, float))
                and float(exp_ms) / 1000.0 <= time.time() + _ANTHROPIC_REFRESH_SKEW_S
            )
            creds = _creds_from_claude_doc(doc, source)
        else:
            creds = None
        if creds:
            if store_error is not None:
                log.warning(
                    "[anthropic-oauth] protoAgent's stored Claude login is dead (%s) — using Claude Code's "
                    "%s login instead; sign in again from the console to replace the stored one",
                    store_error,
                    source,
                )
            return creds

    if store_error is not None:
        raise store_error

    if borrowed_expired:
        raise OAuthCredentialError(
            "Claude Code's borrowed OAuth token has expired. Sign in from protoAgent to "
            "create an independently refreshable login, or re-authenticate Claude Code.",
            provider="anthropic-oauth",
        )

    raise OAuthCredentialError(
        "No Claude OAuth credential found. Sign in from the console, the Claude Code CLI "
        "(`claude`), or set CLAUDE_CODE_OAUTH_TOKEN to a setup token (`claude setup-token`).",
        provider="anthropic-oauth",
    )


# ── OpenAI Codex — explicit protoAgent store, with refresh ────────────────────

_CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
_CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"  # noqa: S105 — public OAuth endpoint
_CODEX_DEFAULT_BASE_URL = "https://chatgpt.com/backend-api/codex"
_CODEX_CLI_AUTH_FILE = Path.home() / ".codex" / "auth.json"
_CODEX_REFRESH_SKEW_S = 120
_CODEX_USER_AGENT = "protoAgent-codex/0.1 (+https://github.com/protoLabsAI/protoAgent)"


@dataclass(frozen=True)
class CodexOAuthCreds:
    access_token: str
    account_id: str | None
    base_url: str
    source: str  # "instance_store" | "codex_cli_bootstrap"


# A ChatGPT or Claude login belongs to the PERSON at this machine, not to one agent
# instance. Keeping the copy per-instance meant a console sign-in on `default` did
# nothing for the desktop app's other servers, the dev sandbox, or any other instance:
# each one fell back to importing the vendor CLI's single-use token and burning it for
# the rest (#3112). So the store lives at the BOX tier — beside `host-config.yaml` and
# the other things every instance on this machine already shares — and an instance-local
# file, when one exists, overrides it.
#
# Mirrors Hermes's credential pool (profile entries win, the global root is the fallback
# "so workers spawned in a profile can see providers that were only authenticated at
# global scope"), with the default flipped to box: Hermes profiles are deliberate
# isolation, whereas protoAgent instances are mostly incidental.


def _codex_box_store() -> Path:
    return box_root() / "codex-oauth.json"


def _codex_store_path(paths: InstancePaths) -> Path:
    """The Codex store to read AND write: an instance override if one exists, else box.

    Existence is the whole switch, which is what keeps this a no-op upgrade — every
    instance that already has its own file keeps using it, and only instances that never
    had one start sharing. Writing back to whichever we read means a per-instance account
    stays per-instance rather than silently migrating to the shared one on first refresh.
    """
    instance = paths.config_dir / "codex-oauth.json"
    return instance if instance.exists() else _codex_box_store()


class OAuthStoreTransferError(RuntimeError):
    """A legacy instance OAuth store could not safely join the shared box tier."""


@dataclass(frozen=True)
class OAuthPromotion:
    """Outcome of the legacy-store transfer: the filenames that joined the box tier,
    and the ones deliberately left alone with the reason the operator needs to hear."""

    promoted: list[str]
    deferred: list[str]


def _oauth_store_account(provider: str, payload: str) -> str | None:
    """The account a store belongs to, or ``None`` when its format carries no identity.

    Bytes answer "is this the same FILE"; the promotion guard has to ask "is this the
    same ACCOUNT", and those are not the same question. Every refresh rewrites both
    tokens, so two copies of ONE login stop matching byte-for-byte the first time
    either side refreshes — minutes, not months. Codex tokens carry the ChatGPT account
    id (an explicit field, else the ``chatgpt_account_id`` JWT claim); Anthropic's
    opaque ``sk-ant-…`` pair carries none of its own, so we stamp ``account_uuid`` from
    the token response at write time instead.

    ``None`` means unknown, which the caller must not read as "different" — a store
    written before that stamp existed simply cannot be matched, and the honest answer
    there is to leave both copies alone.
    """
    try:
        doc = json.loads(payload)
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(doc, dict):
        return None
    if provider != "openai-codex":
        return _anthropic_account_uuid(doc)
    tokens = doc.get("tokens")
    return _codex_account_id(tokens) if isinstance(tokens, dict) else None


def _oauth_store_freshness(provider: str, payload: str, path: Path) -> tuple[int, float]:
    """How recent a store is, for picking the survivor when two copies of one account
    disagree. A Codex refresh token is single-use, so keeping the older copy can strand
    the account outright — the newest write holds the only refresh token that is
    certainly unburned.

    Ranked so the two halves are never compared across kinds: a store whose own token
    carries a timestamp (rank 1) always outranks one we can only date by file mtime
    (rank 0), which a copy or a restore can carry over from somewhere else entirely.
    """
    try:
        doc = json.loads(payload)
    except (ValueError, json.JSONDecodeError):
        doc = None
    if isinstance(doc, dict):
        if provider == "openai-codex":
            tokens = doc.get("tokens")
            access = tokens.get("access_token") if isinstance(tokens, dict) else None
            if isinstance(access, str) and access.count(".") == 2:
                exp = _b64url_json(access.split(".")[1]).get("exp")
                if isinstance(exp, (int, float)):
                    return (1, float(exp))
        elif isinstance(doc.get("expires_at"), (int, float)):
            return (1, float(doc["expires_at"]))
    try:
        return (0, path.stat().st_mtime)
    except OSError:
        return (0, 0.0)


def _restore_oauth_destinations(changed: list[tuple[Path, str | None]]) -> None:
    """Put every box store this transaction touched back exactly as it was — removing
    the ones it created, rewriting the ones it replaced. A half-replaced machine-wide
    login is worse than either outcome, so rollback is never partial."""
    for destination, prior in changed:
        if prior is None:
            destination.unlink(missing_ok=True)
        else:
            atomic_write(destination, prior, mode=0o600)


def promote_instance_oauth_to_box(config_dir: Path) -> OAuthPromotion:
    """Transfer legacy instance stores while holding both stable scope locks."""
    with ExitStack() as scopes:
        for provider in ("anthropic-oauth", "openai-codex"):
            scopes.enter_context(_oauth_scope_lock(provider))
        return _promote_instance_oauth_to_box_locked(config_dir)


def _promote_instance_oauth_to_box_locked(config_dir: Path) -> OAuthPromotion:
    """Move legacy instance-local OAuth stores into the shared box tier.

    Fleet sisters must resolve one credential store, not receive independent copies:
    both OAuth refresh tokens are mutable and Codex refresh tokens are single-use.  A
    copy would let two member processes rotate the same token independently and strand
    whichever loses the race.  New sign-ins already write to the box tier (#3112); this
    helper is only the upgrade bridge for an older instance override encountered while
    creating a sister.

    Sameness is decided on the ACCOUNT, never on the bytes.  Every refresh rewrites both
    tokens, so two copies of one login diverge byte-for-byte within minutes of being
    made — the old byte comparison therefore reported "a different login" for very
    nearly every override it exists to serve, and killed the create outright.  Two
    stores for one account are deduplicated onto the FRESHER of the two, because a
    single-use Codex refresh token means the older copy may already be burned.

    A genuinely different account — or one that cannot be identified at all, as with
    Anthropic's opaque token pair — is DEFERRED rather than fatal.  The override stays
    exactly where it is, nothing at box scope is overwritten, and the new sister simply
    resolves the machine-wide login it would have used anyway; the caller surfaces the
    reason.  Refusing the whole create was a dead end, because the remedy it named
    (delete a hidden override, then re-run a device login) is not reachable from the
    console.  An explicit disconnect stays a refusal: that one is a statement the
    operator actually made, not an inference, and Settings can undo it.
    """
    candidates = [
        (Path(config_dir) / filename, destination, filename, provider)
        for filename, destination, provider in (
            ("codex-oauth.json", _codex_box_store(), "openai-codex"),
            ("anthropic-oauth.json", _anthropic_box_store(), "anthropic-oauth"),
        )
        if (Path(config_dir) / filename).exists() and (Path(config_dir) / filename) != destination
    ]
    if not candidates:
        return OAuthPromotion(promoted=[], deferred=[])

    promoted: list[str] = []
    deferred: list[str] = []
    try:
        # Lock every candidate before the conflict preflight, then mutate.  No other
        # runtime path takes two stores, so this stable order cannot deadlock with a
        # provider refresh/disconnect and prevents a TOCTOU overwrite of either side.
        with ExitStack() as locks:
            for source, destination, _filename, _provider in candidates:
                locks.enter_context(_store_lock(source))
                locks.enter_context(_file_lock(source))
                locks.enter_context(_store_lock(destination))
                locks.enter_context(_file_lock(destination))

            # (source, destination, filename, source payload, payload to install at
            # box scope or None to keep what is there, the destination's prior payload)
            payloads: list[tuple[Path, Path, str, str, str | None, str | None]] = []
            try:
                marker_doc = json.loads((Path(config_dir) / _DISCONNECT_MARKER).read_text(encoding="utf-8"))
            except (OSError, ValueError, json.JSONDecodeError):
                marker_doc = []
            disconnected = set(marker_doc) if isinstance(marker_doc, list) else set()
            blocked = [
                provider for _source, _destination, _filename, provider in candidates if provider in disconnected
            ]
            if blocked:
                raise OAuthStoreTransferError(
                    "cannot share legacy instance OAuth for "
                    + ", ".join(blocked)
                    + ": this instance explicitly disconnected it. Reconnect first, then create the sister again."
                )

            for source, destination, filename, provider in candidates:
                if not source.exists():
                    continue
                payload = source.read_text(encoding="utf-8")
                prior = destination.read_text(encoding="utf-8") if destination.exists() else None
                # Absent destination: install the override.  Identical: nothing to write,
                # just drop the duplicate.  Divergent: decide on the account below.
                write: str | None = payload if prior is None else None
                if prior is not None and prior != payload:
                    mine = _oauth_store_account(provider, payload)
                    box = _oauth_store_account(provider, prior)
                    if mine is None or box is None or mine != box:
                        deferred.append(
                            f"{filename}: left this agent's own {provider} login in place — "
                            + (
                                "the machine-wide store holds a different account"
                                if mine and box
                                else "the two stores carry no account id to match on"
                            )
                            + ". The new agent uses the machine-wide login; neither store was changed."
                        )
                        continue
                    if _oauth_store_freshness(provider, payload, source) > _oauth_store_freshness(
                        provider, prior, destination
                    ):
                        write = payload
                payloads.append((source, destination, filename, payload, write, prior))
            if not payloads:
                return OAuthPromotion(promoted=[], deferred=deferred)

            # Phase 1 installs every winning payload at box scope while every source
            # remains the authoritative store.  If any write fails, put each destination
            # back exactly as it was; no source ownership has changed.
            changed: list[tuple[Path, str | None]] = []
            try:
                for _source, destination, _filename, _payload, write, prior in payloads:
                    if write is None:
                        continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write(destination, write, mode=0o600)
                    changed.append((destination, prior))
            except OSError:
                _restore_oauth_destinations(changed)
                raise

            # Phase 2 commits ownership by removing the overrides only after every box
            # store is durable.  Roll back removed sources + newly-created destinations
            # if a later removal fails, so a two-provider transfer cannot half-complete.
            removed: list[tuple[Path, str]] = []
            try:
                for source, _destination, filename, payload, _write, _prior in payloads:
                    source.unlink()
                    removed.append((source, payload))
                    promoted.append(filename)
            except OSError:
                for source, payload in removed:
                    source.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write(source, payload, mode=0o600)
                _restore_oauth_destinations(changed)
                raise
    except OAuthStoreTransferError:
        raise
    except OSError as exc:
        raise OAuthStoreTransferError(
            "could not transfer the legacy instance OAuth login into the shared box store"
        ) from exc
    return OAuthPromotion(promoted=promoted, deferred=deferred)


def _b64url_json(segment: str) -> dict[str, Any]:
    """Decode one base64url JWT segment to a JSON object (no signature check —
    we only read the account-id claim, never trust it for auth)."""
    pad = "=" * (-len(segment) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(segment + pad))
    except (binascii.Error, ValueError, json.JSONDecodeError):
        return {}


def _codex_account_id(tokens: dict[str, Any]) -> str | None:
    """The ChatGPT account id for the ``ChatGPT-Account-Id`` header.

    Prefer an explicit ``account_id`` field; otherwise pull the
    ``chatgpt_account_id`` claim out of the id_token (or access_token) JWT.
    """
    explicit = tokens.get("account_id")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    for key in ("id_token", "access_token"):
        jwt = tokens.get(key)
        if not isinstance(jwt, str) or jwt.count(".") != 2:
            continue
        claims = _b64url_json(jwt.split(".")[1])
        auth = claims.get("https://api.openai.com/auth")
        if isinstance(auth, dict):
            acct = auth.get("chatgpt_account_id") or auth.get("chatgpt_user_id")
            if isinstance(acct, str) and acct.strip():
                return acct.strip()
    return None


def _jwt_is_expiring(access_token: str, skew_s: int) -> bool:
    """True if the access-token JWT's ``exp`` is within ``skew_s`` (or unreadable)."""
    if not isinstance(access_token, str) or access_token.count(".") != 2:
        return True
    exp = _b64url_json(access_token.split(".")[1]).get("exp")
    if not isinstance(exp, (int, float)):
        return True
    return float(exp) <= time.time() + skew_s


def _codex_needs_refresh(tokens: dict[str, Any], skew_s: int) -> bool:
    """Should we spend the refresh token now?

    Two signals, and the provider's wins while the access token is still usable:
    OpenAI's ``earliest_refresh_at`` says the soonest it wants to hear from us, so a
    token that is live and before that mark is simply used. Once the access token is
    genuinely within ``skew_s`` of expiry we refresh regardless — a stale
    ``earliest_refresh_at`` must never strand a caller.
    """
    access = str(tokens.get("access_token", "") or "").strip()
    if not access or _jwt_is_expiring(access, skew_s):
        return True
    earliest = tokens.get("earliest_refresh_at")
    if isinstance(earliest, (int, float)):
        return time.time() >= float(earliest)
    return False


def _read_codex_tokens(path: Path) -> dict[str, Any] | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(doc, dict):
        return None
    tokens = doc.get("tokens")
    return tokens if isinstance(tokens, dict) else None


def _refresh_codex_tokens(tokens: dict[str, Any], *, timeout_s: float = 20.0) -> dict[str, Any]:
    """POST the refresh grant to OpenAI's token endpoint; return updated tokens.

    Mirrors Hermes ``refresh_codex_oauth_pure`` — same client_id and endpoint.
    Preserves ``refresh_token`` when the response rotates it (falls back to the old
    one) and the ``account_id`` we already resolved.
    """
    refresh_token = str(tokens.get("refresh_token", "") or "").strip()
    if not refresh_token:
        raise OAuthCredentialError(
            "Codex credentials are missing a refresh_token. Re-run `codex` to sign in.",
            provider="openai-codex",
        )
    try:
        resp = httpx.post(
            _CODEX_TOKEN_URL,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": _CODEX_USER_AGENT,
            },
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": _CODEX_CLIENT_ID,
            },
            timeout=httpx.Timeout(max(5.0, float(timeout_s))),
        )
    except httpx.HTTPError as exc:
        raise OAuthCredentialError(
            f"Codex token refresh could not reach OpenAI: {exc}",
            provider="openai-codex",
            relogin=False,
        ) from exc

    if resp.status_code != 200:
        relogin = resp.status_code in {400, 401, 403}
        raise OAuthCredentialError(
            f"Codex token refresh failed (HTTP {resp.status_code}) — OpenAI rejected the "
            "refresh token, usually because it had already been spent. Run `codex login` "
            "to mint a fresh credential; protoAgent re-imports it on the next attempt.",
            provider="openai-codex",
            relogin=relogin,
        )
    try:
        payload = resp.json()
    except ValueError as exc:
        raise OAuthCredentialError("Codex token refresh returned invalid JSON.", provider="openai-codex") from exc

    new_access = str(payload.get("access_token", "") or "").strip()
    if not new_access:
        raise OAuthCredentialError(
            "Codex token refresh response was missing access_token.",
            provider="openai-codex",
        )
    updated = dict(tokens)
    updated["access_token"] = new_access
    # OpenAI returns `earliest_refresh_at` — an explicit "do not refresh before this",
    # about a day ahead of a 10-day access token. Honouring it turns refresh from a
    # per-boot expiry check into a roughly once-per-nine-days event, which is the real
    # reason concurrent refreshes were ever common enough to notice. Kept alongside the
    # tokens so every process on the box sees the same answer.
    if isinstance(payload.get("earliest_refresh_at"), (int, float)):
        updated["earliest_refresh_at"] = float(payload["earliest_refresh_at"])
    if isinstance(payload.get("refresh_token"), str) and payload["refresh_token"].strip():
        updated["refresh_token"] = payload["refresh_token"].strip()
    if isinstance(payload.get("id_token"), str) and payload["id_token"].strip():
        updated["id_token"] = payload["id_token"].strip()
    return updated


# Credential provenance (#2461): who minted the token set this store holds.
# "cli_bootstrap" — legacy field name for a store imported from the Codex CLI.
# Import rotates the live credential away from the CLI, but we conservatively retain
# vendor-origin provenance so protoAgent never remotely revokes it.
# "device_login" — minted by protoAgent's own in-console device sign-in; ours to
# revoke. Stores written before this field exist ("" on read) and are treated as
# borrowed: with ownership unproven, deleting our copy is the only safe scope.
PROVENANCE_CLI_BOOTSTRAP = "cli_bootstrap"
PROVENANCE_DEVICE_LOGIN = "device_login"


def _read_codex_provenance(path: Path) -> str:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return ""
    return str(doc.get("provenance", "") or "") if isinstance(doc, dict) else ""


def _write_codex_store(path: Path, tokens: dict[str, Any], provenance: str | None = None) -> None:
    """Persist the token set. ``provenance=None`` (the refresh path) preserves
    whatever the store already recorded — a refresh rotates tokens, it does not
    change who minted the login."""
    if provenance is None:
        provenance = _read_codex_provenance(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc: dict[str, Any] = {"tokens": tokens, "last_refresh": time.time()}
    if provenance:
        doc["provenance"] = provenance
    atomic_write(path, json.dumps(doc), mode=0o600)


def _usable_cli_tokens() -> dict[str, Any] | None:
    """The Codex CLI's tokens, but ONLY when they can actually still be used.

    Importing is a one-way copy of a SINGLE-USE refresh token. If the CLI's own access
    token has already expired, its refresh token is almost certainly the one that was
    already spent — by us, by a sibling instance, or by the CLI itself — so importing the
    pair buys a 401 on the very next call and an error that blames a refresh instead of
    naming the missing login. Hermes rejects a stale pair for exactly this reason:
    "importing stale tokens from ~/.codex/ that can't be refreshed leaves the user stuck
    with 'Login successful!' but no working credentials."

    Both halves are required: adopting an access token with no refresh token would only
    move the failure to the next refresh cycle.
    """
    tokens = _read_codex_tokens(_CODEX_CLI_AUTH_FILE)
    if not tokens:
        return None
    access = str(tokens.get("access_token", "") or "").strip()
    refresh = str(tokens.get("refresh_token", "") or "").strip()
    if not access or not refresh:
        return None
    # Skew 0 deliberately: this asks "is it dead yet", not "should we refresh soon" —
    # a live-but-expiring CLI token is still worth adopting, we just refresh it after.
    if _jwt_is_expiring(access, 0):
        log.info(
            "[codex] %s holds an expired login; not importing it — a stale refresh token "
            "would 401 rather than sign in.",
            _CODEX_CLI_AUTH_FILE,
        )
        return None
    return tokens


def _peer_rotated_tokens(store: Path, spent: dict[str, Any]) -> dict[str, Any] | None:
    """The store's CURRENT tokens when a peer process rotated them under us, else None.

    With a box-level store the racers are separate processes, so the losing one's 401 is
    routinely not "the login is dead" but "someone else just refreshed". Re-reading costs
    a file read and turns that into a success."""
    current = _read_codex_tokens(store)
    if not current:
        return None
    if not str(current.get("access_token", "") or "").strip():
        return None
    ours = str(spent.get("refresh_token", "") or "").strip()
    theirs = str(current.get("refresh_token", "") or "").strip()
    return current if theirs and theirs != ours else None


def _cli_recovery_tokens(
    exc: OAuthCredentialError,
    source: str,
    tokens: dict[str, Any],
    paths: InstancePaths,
) -> dict[str, Any] | None:
    """The Codex CLI's tokens when they can rescue a *rejected* refresh, else ``None``.

    A legacy/imported store can still hold a refresh token the Codex CLI later replaced.
    Recovery is deliberately narrow — it applies only when

    * OpenAI *rejected* the token (``exc.relogin``); a network blip must not re-import,
    * we were spending protoAgent's existing store,
    * the provider is not explicitly disconnected (#2440) — that intent outranks repair,
    * and the CLI holds a genuinely DIFFERENT refresh token. Re-spending the identical
      dead token would just 401 again, and could burn a token someone else still holds.
    """
    if not exc.relogin or source != "instance_store":
        return None
    if is_disconnected("openai-codex", paths):
        return None
    # Require a live CLI token pair as well as a different refresh token. Difference
    # alone proves no ordering, but it prevents re-spending the identical rejected token.
    cli = _usable_cli_tokens()
    if cli is None:
        return None
    theirs = str(cli.get("refresh_token", "") or "").strip()
    ours = str(tokens.get("refresh_token", "") or "").strip()
    return cli if theirs and theirs != ours else None


def note_codex_auth_rejected(paths: InstancePaths | None = None) -> bool:
    """Invalidate Codex access under the stable credential-scope lock."""
    with _oauth_scope_lock("openai-codex"):
        return _note_codex_auth_rejected_locked(paths)


def _note_codex_auth_rejected_locked(paths: InstancePaths | None = None) -> bool:
    """Record that the stored ACCESS token was rejected, so the next resolve refreshes.

    An access token can stop working long before its ``exp``: signing in again on the
    same ChatGPT account invalidates the previous session, and the backend then answers
    ``401 token_invalidated`` while the JWT still claims to be valid for days. Resolution
    decides "is this good?" from ``exp`` alone, so nothing ever refreshed and every call
    failed identically until a human intervened — even though the refresh token was live
    the whole time and one refresh would have fixed it.

    Blanking the access token (keeping the refresh token) is the smallest durable way to
    say "don't trust this one again": the next resolve takes the refresh path by its
    existing rules, no new state and no network call here. Returns whether anything
    changed, so a caller can tell a real invalidation from a repeat.
    """
    paths = paths or instance_paths()
    store = _codex_store_path(paths)
    with _store_lock(store), _file_lock(store):
        tokens = _read_codex_tokens(store)
        if not tokens or not str(tokens.get("access_token", "") or "").strip():
            return False
        cleared = dict(tokens)
        cleared["access_token"] = ""
        # `earliest_refresh_at` is the provider's "don't refresh before this" hint; an
        # invalidated token must not be pinned behind it, so it goes too.
        cleared.pop("earliest_refresh_at", None)
        _write_codex_store(store, cleared)
    log.warning("[codex] the stored access token was rejected; the next call will refresh it.")
    return True


def resolve_codex_oauth(paths: InstancePaths | None = None, *, force_refresh: bool = False) -> CodexOAuthCreds:
    """Resolve Codex OAuth while holding the stable credential-scope lock."""
    with _oauth_scope_lock("openai-codex"):
        return _resolve_codex_oauth_locked(paths, force_refresh=force_refresh)


def _resolve_codex_oauth_locked(paths: InstancePaths | None = None, *, force_refresh: bool = False) -> CodexOAuthCreds:
    """Return a fresh Codex access token + account id from protoAgent's shared store.

    A missing store is a sign-in error: only the console device flow or the explicit
    ``import_codex_cli_credential`` ownership transfer may create one. Expiring tokens
    refresh in place without writing the CLI file. If a refresh is rejected, resolution
    first adopts a token another protoAgent process just rotated; the legacy recovery path
    may then adopt only a different, still-live CLI credential.

    The caller holds the stable provider-scope lock. The inner store lock and re-read
    serialize the refresh write, so every process and fleet sister shares one owner.
    """
    paths = paths or instance_paths()
    store = _codex_store_path(paths)

    def _creds(tokens: dict[str, Any], access: str, source: str) -> CodexOAuthCreds:
        base_url = os.environ.get("PROTOAGENT_CODEX_BASE_URL", "").strip().rstrip("/") or _CODEX_DEFAULT_BASE_URL
        return CodexOAuthCreds(
            access_token=access, account_id=_codex_account_id(tokens), base_url=base_url, source=source
        )

    # Fast path: a warm, unexpired store read needs neither the lock nor a write.
    tokens = _read_codex_tokens(store)
    if tokens and not force_refresh and not _codex_needs_refresh(tokens, _CODEX_REFRESH_SKEW_S):
        return _creds(tokens, str(tokens["access_token"]).strip(), "instance_store")

    # Slow path: refresh or missing-store refusal — serialized so the token is spent once.
    with _store_lock(store), _file_lock(store):
        tokens = _read_codex_tokens(store)  # re-read: a peer may have refreshed while we waited
        source = "instance_store"
        if tokens is None:
            if is_disconnected("openai-codex", paths):
                raise OAuthCredentialError(
                    "Codex is disconnected in protoAgent. Sign in again to reconnect.",
                    provider="openai-codex",
                )
            # NO silent import. A refresh token is single-use, so reading the Codex
            # CLI's file makes two applications hold one secret with no way to
            # coordinate — we cannot lock the CLI, and whichever refreshes first
            # silently kills the other. Every 401 this module has had to survive came
            # from that, so ownership is now explicit: protoAgent uses a credential it
            # minted (console device sign-in) or one the operator deliberately handed
            # over (`import_codex_cli_credential`, which takes ownership immediately).
            raise OAuthCredentialError(
                "Not signed in to ChatGPT. Sign in from the console — Settings ▸ Model ▸ "
                "Connected account — which mints protoAgent's own credential and never "
                "touches the Codex CLI's. If you would rather hand over the login the "
                "Codex CLI already holds, import it explicitly; that transfers ownership, "
                "so the CLI itself will need `codex login` afterwards.",
                provider="openai-codex",
            )

        access = str(tokens.get("access_token", "") or "").strip()
        refreshed = False
        if force_refresh or _codex_needs_refresh(tokens, _CODEX_REFRESH_SKEW_S):
            try:
                tokens = _refresh_codex_tokens(tokens)
            except OAuthCredentialError as exc:
                # A peer PROCESS sharing the box store may have rotated the token
                # between our read and our spend — the file on disk is then already the
                # answer. Cheaper and more likely than the CLI path below, so try it
                # first; unlike the CLI it needs no freshness test, because whatever a
                # peer just wrote is by construction newer than what we spent.
                peer = _peer_rotated_tokens(store, tokens) if exc.relogin else None
                if peer is not None:
                    log.info("[codex] refresh token was rotated by a peer process; adopting its result.")
                    tokens = peer
                    access = str(tokens["access_token"]).strip()
                    if not access or _jwt_is_expiring(access, _CODEX_REFRESH_SKEW_S):
                        tokens = _refresh_codex_tokens(tokens)
                        access = str(tokens["access_token"]).strip()
                    return _creds(tokens, access, "instance_store")
                recovered = _cli_recovery_tokens(exc, source, tokens, paths)
                if recovered is None:
                    raise
                log.warning(
                    "Codex refresh token was rejected (already spent by the CLI or a "
                    "sibling instance); adopting a different live credential from %s.",
                    _CODEX_CLI_AUTH_FILE,
                )
                tokens, source = recovered, "codex_cli_bootstrap"
                cli_access = str(tokens.get("access_token", "") or "").strip()
                if not cli_access or _jwt_is_expiring(cli_access, _CODEX_REFRESH_SKEW_S):
                    tokens = _refresh_codex_tokens(tokens)
            access = str(tokens["access_token"]).strip()
            refreshed = True

        if source == "codex_cli_bootstrap":
            # Stamp the vendor origin (#2461) — disconnect then deletes our store
            # without remotely revoking a credential minted through another app.
            _write_codex_store(store, tokens, provenance=PROVENANCE_CLI_BOOTSTRAP)
        elif refreshed:
            _write_codex_store(store, tokens)
        return _creds(tokens, access, "instance_store" if refreshed else source)


def import_codex_cli_credential(paths: InstancePaths | None = None) -> dict[str, Any]:
    """Transfer the CLI login while holding the stable credential-scope lock."""
    with _oauth_scope_lock("openai-codex"):
        return _import_codex_cli_credential_locked(paths)


def _import_codex_cli_credential_locked(paths: InstancePaths | None = None) -> dict[str, Any]:
    """Take over the login the Codex CLI holds. Explicit, operator-initiated only.

    An OAuth refresh token is single-use, so two applications cannot both hold one
    live. Importing therefore *transfers* the login rather than copying it: we refresh
    immediately, which rotates the token to one only protoAgent knows, and the Codex
    CLI's own copy is dead from that moment. That consequence is real and is why this
    is never automatic — silently breaking another application the operator relies on
    is not ours to do. The caller is expected to have said so in the UI.

    Returns ``{"account_id": …, "cli_needs_relogin": True}``.
    """
    paths = paths or instance_paths()
    store = _codex_store_path(paths)
    tokens = _usable_cli_tokens()
    if tokens is None:
        raise OAuthCredentialError(
            "The Codex CLI has no usable login to import — its stored token is missing or "
            "already expired. Sign in from the console instead (that mints protoAgent's own "
            "credential), or run `codex login` first if you specifically want to hand that "
            "login over. Note `codex login status` reports a long-dead login as healthy.",
            provider="openai-codex",
        )
    with _store_lock(store), _file_lock(store):
        # Refresh AS PART OF the import, not later: until we have rotated, both
        # applications believe they hold a live token and the first to refresh kills the
        # other. Rotating here makes the handover atomic from the operator's point of view.
        tokens = _refresh_codex_tokens(tokens)
        _write_codex_store(store, tokens, provenance=PROVENANCE_CLI_BOOTSTRAP)
    clear_disconnected("openai-codex", paths)
    log.info("[codex] imported the Codex CLI login and rotated it; the CLI now needs `codex login`.")
    return {"account_id": _codex_account_id(tokens) or "", "cli_needs_relogin": True}


# ── Disconnect / revoke lifecycle (#2440) ─────────────────────────────────────

_CODEX_REVOKE_URL = "https://auth.openai.com/oauth/revoke"  # noqa: S105 — public OAuth endpoint


@dataclass(frozen=True)
class DisconnectResult:
    provider: str
    removed: bool  # protoAgent's own credential store was deleted
    revoked: bool  # remote revocation succeeded (best-effort; OpenAI only)
    note: str

    def as_dict(self) -> dict[str, Any]:
        return {"provider": self.provider, "removed": self.removed, "revoked": self.revoked, "note": self.note}


def _revoke_codex_token(tokens: dict[str, Any], *, timeout_s: float = 8.0) -> bool:
    """Best-effort revoke of protoAgent's OpenAI token (refresh first, then access). Never
    raises — a failed/unreachable revoke must not block local deletion."""
    for hint in ("refresh_token", "access_token"):
        tok = str(tokens.get(hint, "") or "").strip()
        if not tok:
            continue
        try:
            resp = httpx.post(
                _CODEX_REVOKE_URL,
                data={"client_id": _CODEX_CLIENT_ID, "token": tok, "token_type_hint": hint},
                headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": _CODEX_USER_AGENT},
                timeout=httpx.Timeout(max(3.0, float(timeout_s))),
            )
            if resp.status_code in (200, 204):
                return True
        except httpx.HTTPError:
            continue
    return False


def disconnect(provider: str, paths: InstancePaths | None = None) -> DisconnectResult:
    """Disconnect under the stable provider-scope lock, before resolving its store."""
    provider = (provider or "").strip().lower()
    if provider not in ("anthropic-oauth", "openai-codex"):
        raise OAuthCredentialError(f"not a native OAuth provider: {provider!r}", provider=provider)
    with _oauth_scope_lock(provider):
        return _disconnect_locked(provider, paths)


def _disconnect_locked(provider: str, paths: InstancePaths | None = None) -> DisconnectResult:
    """Idempotent disconnect for a native OAuth provider (#2440).

    Attempts best-effort remote revocation for protoAgent-owned tokens, ALWAYS deletes
    protoAgent's own credential store (even when revocation fails), and
    marks the provider disconnected so it won't auto-resolve until an in-console sign-in
    reconnects it. The vendor CLI's own auth file (``~/.codex/auth.json`` /
    ``~/.claude/.credentials.json``) is never modified. Takes the same per-store lock as
    resolution, so it can't race a refresh that would rewrite the store after deletion.

    **Scope note:** the store deleted is whichever one resolution reads — an instance
    override when that instance has its own file, otherwise the BOX store shared by every
    instance on this machine. Disconnecting a shared login therefore disconnects it
    everywhere, which is the honest reading of "disconnect my ChatGPT account" but is not
    what a per-instance mental model expects; ``DisconnectResult.note`` says which
    happened so the console can too. The *marker* that suppresses re-import stays
    per-instance either way.
    """
    paths = paths or instance_paths()
    if provider == "openai-codex":
        store = _codex_store_path(paths)
        with _store_lock(store):
            tokens = _read_codex_tokens(store)  # our copy only — never ~/.codex/auth.json
            # Ownership gate (#2461): remotely revoke only a credential our device
            # sign-in minted. An explicit CLI import rotates the live token away from
            # the CLI, but retains vendor-origin provenance; legacy stores with no
            # provenance are also treated conservatively (ownership unproven).
            owned = _read_codex_provenance(store) == PROVENANCE_DEVICE_LOGIN
            revoked = _revoke_codex_token(tokens) if (tokens and owned) else False
            existed = store.exists()
            store.unlink(missing_ok=True)
            _mark_disconnected(paths, provider)
        if not existed:
            note = "already disconnected"
        elif revoked:
            note = "revoked at OpenAI and removed protoAgent's local copy"
        elif not owned:
            note = (
                "removed protoAgent's credential without remote revocation "
                "(it was not minted by protoAgent's device login)"
            )
        else:
            note = "removed protoAgent's local copy (remote revoke did not confirm)"
        if existed and store == _codex_box_store():
            note += " (the shared login for every instance on this machine)"
        return DisconnectResult(provider, removed=existed, revoked=revoked, note=note)
    if provider == "anthropic-oauth":
        store = _anthropic_store_path(paths)
        with _store_lock(store):
            existed = store.exists()
            store.unlink(missing_ok=True)
            _mark_disconnected(paths, provider)
        # Anthropic has no token-revoke endpoint for these tokens; local removal +
        # suppression is the contract. Claude Code's own credentials are untouched.
        return DisconnectResult(
            provider,
            removed=existed,
            revoked=False,
            note="removed protoAgent's Claude token; sign in again to reconnect",
        )
    raise OAuthCredentialError(f"not a native OAuth provider: {provider!r}", provider=provider)
