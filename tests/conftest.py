"""Ensure deterministic import resolution for the protoagent test suite.

Moves site-packages to the front of sys.path so installed packages
(langchain_core, langchain, etc.) are never shadowed by local directories
that pytest inserts during collection.
"""

from __future__ import annotations

import asyncio
import os
import site
import sys

import pytest


# Every env var that can steer instance-path resolution. Cleared per test — see
# `_isolate_instance_roots`.
_INSTANCE_ROOT_ENV = (
    "PROTOAGENT_HOME",
    "PROTOAGENT_INSTANCE",
    "PROTOAGENT_BOX_ROOT",
    "PROTOAGENT_AUTO_SCOPE",
    "PROTOAGENT_WORKSPACE",
    "PROTOAGENT_PLUGINS_DIR",
    "PROTOAGENT_PLUGINS_LOCK",
)


@pytest.fixture(autouse=True)
def _isolate_instance_roots(tmp_path, monkeypatch):
    """Make the suite hermetic against AMBIENT instance env, whoever spawned it (#2543).

    Running the suite from inside a live agent — a board gate, a coder verifying a
    feature in a worktree — hands pytest that agent's environment. Store fixtures then
    resolved their target from it and read and WROTE the live agent's data: 17 test
    sessions (``hold-2``..``hold-6``, ``g1``, ``sess-BB``, ``s1``, ``iso1``…) appeared in
    a running fleet member's session store on 2026-08-10, visible to its operator as a
    flood of junk chats, and the same fixture ids had already landed there on 07-24. The
    store-pollution sibling of the ADR-0096 incident where a coder's test run deleted
    live data.

    Two things have to be true, and neither alone is enough:

    * the inherited vars are cleared — ``PROTOAGENT_HOME`` is TERMINAL (the dir it names
      IS the instance root), so an exported one points every store straight at the live
      instance no matter what the fallback says; and
    * the fallback is pinned — with the vars gone, resolution lands on ``data_home()``,
      i.e. the developer's real ``~/.protoagent``.

    A test that wants its own roots still wins: its ``monkeypatch`` runs after this one.
    That is how the ~41 tests that set these vars, and the handful that patch
    ``data_home`` directly, keep working unchanged."""
    from infra import paths as _paths

    for var in _INSTANCE_ROOT_ENV:
        monkeypatch.delenv(var, raising=False)
    box = tmp_path / "box-root"
    monkeypatch.setattr(_paths, "data_home", lambda: box)
    # The desktop app's box root is found by platform path, not by env — pin it too, or a
    # developer's real desktop fleet (its members' recorded ports) leaks into every test
    # that allocates a port. A test that wants one patches it back.
    monkeypatch.setattr(_paths, "desktop_box_roots", lambda: [])
    # Never probe the developer's real Tailscale (#4336 S4): an empty override disables the
    # CLI lookup, so pairing answers are deterministic. Tailscale tests patch `_run` instead.
    monkeypatch.setenv("PROTOAGENT_TAILSCALE_BIN", "")
    from infra import tailscale as _tailscale

    _tailscale.clear_cache()


@pytest.fixture(autouse=True)
def _reset_instance_paths(_isolate_instance_roots):
    """Re-resolve ``infra.paths.instance_paths()`` cleanly for every test.

    The frozen ``InstancePaths`` singleton is resolved-once-and-cached from the
    environment (PROTOAGENT_HOME / PROTOAGENT_INSTANCE / PROTOAGENT_BOX_ROOT), so a
    test that sets one of those vars (or monkeypatches ``data_home``) needs the
    cache cleared or it'd read a stale path. Reset BEFORE (so a test's env is seen
    on the first ``instance_paths()`` call) and AFTER (so a stale cache never leaks
    into the next test).

    Depends on ``_isolate_instance_roots`` for ORDER, not data: the ambient env has to
    be gone before the first resolution, or the cache is seeded from the live agent."""
    from infra.paths import reset_instance_paths

    reset_instance_paths()
    yield
    reset_instance_paths()


@pytest.fixture(autouse=True)
def _reset_host_teardown_flag(monkeypatch):
    """``infra.proc`` latches "this process is tearing its trees down" for good (#5267).
    A test that drives the teardown must not leave every later ACP exit in the run
    labelled a host shutdown."""
    monkeypatch.setattr("infra.proc._host_teardown", False)


@pytest.fixture(autouse=True)
def _reset_delegate_conversations():
    """The a2a conversation map (``plugins.delegates.conversations``) is process-wide. Since
    #5939 every background delegation from a chat learns its peer context there too, so one
    test's conversation would otherwise be continued by the next test's "fresh" request."""
    try:
        from plugins.delegates import conversations
    except ImportError:  # a lean install without the delegates plugin
        yield
        return
    conversations.reset()
    yield
    conversations.reset()


@pytest.fixture(autouse=True)
def _reset_model_list_cache():
    """Provider model lists are cached process-wide (graph.providers.model_cache), so
    one test's stubbed `/models` answer would otherwise be served to the next test."""
    from graph.providers import model_cache

    model_cache.clear()
    yield
    model_cache.clear()


@pytest.fixture(autouse=True)
def _reset_inbox_now_retry_state():
    """Reset the inbox now-recovery/retry process globals (server.stores) after each test.

    Any test that drives ``_start_inbox_now_recovery_once`` (server startup, the
    lifecycle tests) flips the boot latch and the sweep-loop latch and parks the
    never-finishing sweep task on THAT test's event loop. Left behind, the sweep
    silently never starts again in this worker, a later test's task drain would
    await a loop bound to a closed event loop, and a stuck single-flight latch
    would turn every later retry pass into a no-op. Lazy via ``sys.modules`` so
    tests that never import the server pay nothing."""
    yield
    stores = sys.modules.get("server.stores")
    if stores is None:
        return
    stores._INBOX_NOW_RECOVERY_STARTED = False
    stores._INBOX_NOW_RETRY_LOOP_STARTED = False
    stores._INBOX_NOW_RETRY_ACTIVE = False
    task = stores._INBOX_NOW_RETRY_LOOP_TASK
    stores._INBOX_NOW_RETRY_LOOP_TASK = None
    if task is not None:
        try:
            task.cancel()
        except Exception:
            pass  # its event loop may already be closed; dropping the ref is enough
    stores._INBOX_NOW_RETRY_TASKS.clear()


@pytest.fixture(autouse=True)
def _reset_session_state():
    """Reset the ADR 0130 S2 server-held session state (``server.session_state``) around
    every test.

    Its ``_LAST`` (per-session ``(status, live_task_id)`` dedupe), ``_EPOCH`` settle
    counters, ``_SEQS`` ``last_change_seq`` map and the ``_WIRED``/``_SEEDED`` latches are
    module-level process globals. One test that drives a ``session.changed`` transition
    (a turn bracket, a park, a consumed steer, a delete) would otherwise leak a deduped
    status or a stale ``last_change_seq`` into the next test's exact-body or exact-event
    assertions — nondeterministically, because xdist fixes neither the order nor which
    worker runs which file. Owning the reset here (not in each session-touching test
    file) keeps every test isolated.

    Lazy via ``sys.modules``: a test that never imports the server pays nothing, and a
    freshly imported module starts empty anyway, so there is nothing to clear until some
    test has used it."""

    def _reset():
        mod = sys.modules.get("server.session_state")
        if mod is not None:
            mod._reset_for_tests()

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _cancel_pending_session_gists():
    """A turn that persists a session with four or more messages arms a session-gist timer
    (``graph.session_gist.schedule``). Left armed, it fires a second or more later, in the
    same xdist worker, inside whichever test is running by then: it builds a real model
    client from the default config and calls it, with the client's own retry sleeps. That
    stray call is what added a `gateway:4000` build to the subagent profile test, a
    `time.sleep` to the goal-store retry test, and a model call under the in-flight
    limiter's queue-timeout test. Cancel whatever the test armed before the next one starts."""
    yield
    mod = sys.modules.get("graph.session_gist")
    if mod is None:
        return
    with mod.card_lock:
        timers = list(mod._pending.values())
        mod._pending.clear()
    for timer in timers:
        timer.cancel()


@pytest.fixture(autouse=True)
async def _reset_recovered_private_turns(monkeypatch):
    """Drain detached steers before their loop closes and STATE patches are undone.

    A fake successful loopback (e.g. private_retry_and_concurrent_delivery) leaves
    an expected runner in _PRIVATE_RUNS. Startup recovery can also leave a dispatch
    in _STEER_RESTARTS. Clearing ownership alone does not stop that dispatch from
    using the next test's STATE. Keep monkeypatch alive until cancellation finishes.
    Lazy via sys.modules so this fixture does not import the server.
    """
    mod = sys.modules.get("server.chat")
    if mod is not None:
        mod._RECOVERED_PRIVATE_TURNS.clear()
    yield
    mod = sys.modules.get("server.chat")
    if mod is None:
        return
    # Cancellation cleanup can schedule another restart, so drain to quiescence.
    while mod._STEER_RESTARTS:
        tasks = tuple(mod._STEER_RESTARTS)
        pending = [task for task in tasks if not task.done()]
        for task in pending:
            assert task.get_loop() is asyncio.get_running_loop(), (
                "A private-steering task outlived its owning test loop"
            )
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for task in tasks:
            if not task.cancelled():
                task.exception()  # retrieve failures, including already-finished tasks
        mod._STEER_RESTARTS.difference_update(tasks)
    mod._PRIVATE_RUNS.clear()
    mod._RECOVERED_PRIVATE_TURNS.clear()


@pytest.fixture(autouse=True)
def _reset_resolver_metadata():
    """Reset the per-session resolver-input cache (``graph.thread_ids._RESOLVER_METADATA``,
    ADR 0131 P1b.2) around every test.

    It is a process global: metadata a turn persists so a later idle start / parked resume
    resolves the ORIGINAL checkpointer thread (#571) would otherwise leak into the next test's
    ``_session_turn_idle`` thread resolution, nondeterministically under xdist. Lazy via
    ``sys.modules``: a test that never imports the module pays nothing and starts empty."""

    def _reset():
        mod = sys.modules.get("graph.thread_ids")
        if mod is not None:
            mod._RESOLVER_METADATA.clear()

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _isolate_injection_log(tmp_path, monkeypatch):
    """Point the per-turn injection log (ADR 0069 D6) at a per-test temp DB.

    ``KnowledgeMiddleware.before_model`` appends an injection row whenever it
    injects memory — which many unrelated tests drive — so without this every
    local/CI test run would write rows into the developer's REAL instance
    store. Lazy: only tests that actually trigger a record create the DB."""
    from observability.injection_log import reset_injection_log

    monkeypatch.setenv("PROTOAGENT_INJECTION_LOG", str(tmp_path / "injection-log.db"))
    reset_injection_log()
    yield
    reset_injection_log()


@pytest.fixture(autouse=True)
def _reset_surface_reconcile_state(monkeypatch):
    """A surface reconcile leaves its task (bound to that test's loop) and any stuck
    surfaces on STATE; the plugin routes read both to answer ``restart_recommended``.
    Start every test with neither, so one test's reconcile can't flip another's flag."""
    from runtime.state import STATE

    monkeypatch.setattr(STATE, "plugin_surface_reconcile", None, raising=False)
    monkeypatch.setattr(STATE, "plugin_surfaces_stuck", {}, raising=False)


@pytest.fixture(autouse=True)
def _reset_claim_throttle():
    """The pairing-claim buckets (ADR 0121 D3) are process-global, and every TestClient is
    the same "testclient" peer: one test's misses must not throttle the next test's claims.
    Trusted proxies and the public origin are reset with them (loopback only, unset)."""
    from security import claim_throttle, public_console

    claim_throttle.reset()
    claim_throttle.set_trusted_proxies(None)
    public_console.set_public_console_url(None)  # clears the throttle's public origin too
    yield
    claim_throttle.reset()
    claim_throttle.set_trusted_proxies(None)
    public_console.set_public_console_url(None)


@pytest.fixture(autouse=True)
def _isolate_prompt_snapshots(tmp_path, monkeypatch):
    """Point the prompt snapshot store (#2243) at a per-test temp DB.

    ``PromptCaptureMiddleware`` records a snapshot on every wrapped model call
    and capture is default-ON — so, like the injection log above, any test that
    drives the middleware stack would otherwise write into the developer's REAL
    instance store. Lazy: only tests that actually record create the DB."""
    from observability.prompt_snapshots import reset_prompt_snapshots

    monkeypatch.setenv("PROTOAGENT_PROMPT_SNAPSHOTS", str(tmp_path / "prompt-snapshots.db"))
    reset_prompt_snapshots()
    yield
    reset_prompt_snapshots()


@pytest.fixture
def delegation_env(monkeypatch):
    """One deterministic hub keypair + a clean ledger/revocation generation for the P1a.2
    human-operator delegation (ADR 0131). Shared by test_fleet_proxy and test_a2a_auth so the
    reset of ``graph.fleet.delegation``'s process-global state (signing key, redemption ledger,
    revocation generation) lives in ONE place rather than a near-verbatim copy in each file.

    The ``PROTOAGENT_FLEET_DELEGATION_SEED`` env pins the Ed25519 private key so mint and verify
    agree without touching disk; no ``…_PUBKEY`` is set, so the owner derives the public key from
    that same local key (hub / standalone, which is what the tests model). Not autouse: only the
    delegation tests opt in, so every other test's key cache stays untouched."""
    import base64

    from graph.fleet import delegation

    monkeypatch.setenv(
        "PROTOAGENT_FLEET_DELEGATION_SEED",
        base64.urlsafe_b64encode(b"p1a2-delegation-test-seed-32byte").decode().rstrip("="),
    )
    monkeypatch.delenv("PROTOAGENT_FLEET_DELEGATION_PUBKEY", raising=False)
    delegation.reset_signing_keys()
    delegation._revocation_generation[0] = 0
    delegation.reset_ledger()
    yield delegation
    delegation.reset_signing_keys()
    delegation.reset_ledger()


@pytest.fixture(autouse=True)
def _isolate_host_config(tmp_path, monkeypatch):
    """Point the ADR-0047 Host layer at a per-test ABSENT tmp file.

    The session-level setdefault in pytest_configure was enough while nothing ever
    WROTE host-config.yaml — but #2533's host model-layer mirror writes it at the
    reload commit, and the old '/nonexistent/…' sentinel is only unwritable on
    POSIX: on Windows it resolves to a creatable path under the drive root, so one
    test's mirror write polluted every later cascade read (the v0.132.0 release-PR
    Windows failure). Per-test tmp keeps mirror writes real AND isolated; a test
    that wants its own layer still wins with monkeypatch.setenv."""
    monkeypatch.setenv("PROTOAGENT_HOST_CONFIG", str(tmp_path / "host-config.yaml"))


@pytest.fixture(autouse=True)
def _isolate_goal_verifier_registry(monkeypatch):
    """Snapshot/restore the process-global plugin goal-verifier registry.

    Any test that runs plugin wiring calls ``set_plugin_verifiers``, which REBINDS the
    module globals — and nothing rebinds them back. Serially that leak was invisible
    only because of file order; under pytest-xdist a later test on the same worker
    (e.g. "no verifiers registered → set_goal absent") saw a stranger's verifiers.
    monkeypatch restores the original bindings at teardown."""
    from graph.goals import verifiers

    monkeypatch.setattr(verifiers, "_PLUGIN_VERIFIERS", verifiers._PLUGIN_VERIFIERS)
    monkeypatch.setattr(verifiers, "_PLUGIN_VERIFIER_META", verifiers._PLUGIN_VERIFIER_META)


@pytest.fixture(autouse=True)
def _isolate_subagent_registry():
    """Plugin wiring must not grow a later test's prompt roster on an xdist worker."""
    from copy import deepcopy
    from graph.subagents.config import DISABLED_SUBAGENT_DEFAULTS, SUBAGENT_REGISTRY

    original = deepcopy(SUBAGENT_REGISTRY)
    disabled = deepcopy(DISABLED_SUBAGENT_DEFAULTS)
    yield
    SUBAGENT_REGISTRY.clear()
    SUBAGENT_REGISTRY.update(original)
    DISABLED_SUBAGENT_DEFAULTS.clear()
    DISABLED_SUBAGENT_DEFAULTS.update(disabled)


@pytest.fixture(autouse=True)
def _isolate_plugin_service_registry(monkeypatch):
    """The same snapshot/restore for the plugin-service table (ADR 0116): plugin wiring
    rebinds it with ``set_plugin_services``, so a test that wires plugins (or sets fakes)
    would otherwise hand its services to whichever test runs next on that xdist worker."""
    from graph import plugin_services

    monkeypatch.setattr(plugin_services, "_SERVICES", plugin_services._SERVICES)
    monkeypatch.setattr(plugin_services, "_SERVICE_META", plugin_services._SERVICE_META)


@pytest.fixture(autouse=True)
def _isolate_work_provider_registry(monkeypatch):
    """The same snapshot/restore for the plugin work-provider table (ADR 0079): plugin
    wiring rebinds it with ``set_plugin_work_providers`` inside ``_apply_plugin_registries``,
    so a boot test that enables a plugin owning a work provider (e.g. friction's
    ``friction:backlog``) would otherwise leave it registered. ``working_state_block`` then
    renders that leaked section into EVERY later turn, which is what reddened the
    ``test_projection.py`` characterization tests (an extra ``working_state`` source) when
    they ran after such a boot test in the same process."""
    from graph import work_providers

    monkeypatch.setattr(work_providers, "_PROVIDERS", work_providers._PROVIDERS)
    monkeypatch.setattr(work_providers, "_PROVIDER_META", work_providers._PROVIDER_META)


@pytest.fixture(autouse=True)
def _trust_testclient_host(monkeypatch):
    """Trust Starlette ``TestClient``'s ``Host: testserver`` in the open-mode Host allowlist.

    ``auth.install`` fronts an OPEN app with ``a2a_impl.hosts.HostGuardMiddleware`` (#3668),
    which only answers names the instance is served under — and ``testserver`` is not one.
    Declared the way an operator would (``PROTOAGENT_TRUSTED_HOSTS``) so the real code path
    runs; tests of the allowlist itself delete or override it."""
    monkeypatch.setenv("PROTOAGENT_TRUSTED_HOSTS", "testserver")


def pytest_configure(config):  # noqa: ARG001
    """Prepend site-packages to sys.path before any test imports occur."""
    site_dirs = site.getsitepackages()
    for sp in reversed(site_dirs):
        if sp in sys.path:
            sys.path.remove(sp)
        sys.path.insert(0, sp)

    # Default-on context compaction builds a summarizer LLM whenever the
    # middleware stack is assembled, and ChatOpenAI requires a key at
    # construction. Production always has one at graph-build time; provide a
    # dummy so middleware-wiring tests don't each need to set it.
    # `setdefault` never overrides a real key, and no test asserts key-absence.
    os.environ.setdefault("OPENAI_API_KEY", "test-key")

    # Isolate the ADR-0047 Host layer for IMPORT-TIME reads only — the autouse
    # `_isolate_host_config` fixture owns per-test isolation (a per-test tmp path,
    # writable so the #2533 mirror works but never shared between tests). This
    # setdefault just keeps any pre-fixture read off the dev/CI machine's real file.
    os.environ.setdefault("PROTOAGENT_HOST_CONFIG", "/nonexistent/protoagent-host-config.test.yaml")

    # A dead-man's switch for every real `agent-browser` daemon a test starts. The live
    # browser tests close their session in a fixture teardown, but a KILLED run (a gate
    # timeout, a stopped coder, Ctrl-C twice) never reaches it, and the daemon then keeps its
    # Chrome alive until the machine reboots: 21 of them, up to 10 days old, were holding
    # most of this machine's swap on 2026-11-10. The daemon reads this once at spawn and
    # exits, closing Chrome, after that long with no command. The plugin's `cli_env` copies
    # the process env, so setting it here covers every live module, present and future,
    # with no per-fixture opt-in. `setdefault`, so a deliberate value still wins.
    os.environ.setdefault("AGENT_BROWSER_IDLE_TIMEOUT_MS", "180000")


@pytest.fixture(autouse=True)
def _reset_a2a_auth_guard():
    """Reset the A2A auth guard between tests — it is process-global by design.

    ``a2a_impl.auth`` holds the active credentials in module-level slots so a wizard/drawer
    reload can rotate them live without re-registering routes. That makes them shared state
    across a pytest session: a suite that configures a bearer and returns leaves it set for
    everything after it.

    It only started to bite once the self-invocation paths (scheduler, background manager)
    began resolving credentials from the guard at call time instead of capturing them at
    construction — which is what fixes the boot-order regression in #2620, and what makes
    a leaked bearer show up as a mystery Authorization header in an unrelated test. Reset
    after each test so the leak can't travel; tests that configure the guard are unaffected.
    """
    yield
    from a2a_impl import auth

    auth._BEARER[0] = None
    auth._FEDERATION[0] = None
    auth._FLEET[0] = None
    auth._API_KEY[0] = ""
    auth._API_KEY_DEPRECATION_LOGGED[0] = False


@pytest.fixture(autouse=True)
def _reset_sse_shutdown_flag():
    """Clear sse-starlette's process-global shutdown flag after each test.

    Importing ``sse_starlette`` (a2a-sdk's SSE response) rebinds ``uvicorn.Server.handle_exit``
    to ``AppStatus.handle_exit``, which sets ``AppStatus.should_exit = True`` — and nothing
    ever sets it back. From then on every ``EventSourceResponse`` in the process cancels
    itself on start, before its final ``more_body: False`` body message, so httpx's
    ``ASGITransport`` fails with a bare ``assert response_complete.is_set()``. One test that
    calls the real ``handle_exit`` (the production server's exit-signal wiring) therefore
    broke whichever A2A streaming test the xdist scheduler put after it on the same worker.
    Not imported here: it is only reset if some test already loaded it."""
    yield
    sse = sys.modules.get("sse_starlette.sse")
    if sse is not None:
        sse.AppStatus.should_exit = False


@pytest.fixture(autouse=True)
def _reset_delegate_health_caches():
    """Dispatch now updates health too; no delegate evidence may leak between tests."""
    import sys

    def clear():
        health = sys.modules.get("plugins.delegates.health")
        if health is not None:
            for name in ("_HEALTH", "_PROBES", "_FAILURES", "_SUCCESSES", "_NEXT_DUE"):
                getattr(health, name).clear()
            health._last_observed = 0.0

    clear()
    yield
    clear()


@pytest.fixture(autouse=True)
def _reset_primary_breakers():
    """The fallback middleware's primary breaker is process-wide (#5257): a test whose primary
    raises a timeout would otherwise route later tests' primaries straight to fallbacks."""
    from graph.agent import reset_primary_breakers

    reset_primary_breakers()
    yield
    reset_primary_breakers()


@pytest.fixture(autouse=True)
def _reset_fleet_seen_alive(monkeypatch):
    """Member adoption belongs to one hub run, never a previous test's run."""
    monkeypatch.setattr("graph.fleet.supervisor._seen_alive", set())
