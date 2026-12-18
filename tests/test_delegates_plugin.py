"""Tests for the unified delegate registry plugin (ADR 0025, PR1).

Covers adapter parse/validation per type, secret resolution, the registry
(parse + drop bad + dispatch routing), the delegate_to tool, and a2a/openai/acp
dispatch with fakes.
"""

from __future__ import annotations

import pytest

import plugins.delegates as P
from plugins.delegates.adapters import (
    ADAPTERS,
    DelegateError,
    _secret,
    delegate_types,
)
from plugins.delegates.registry import DelegateRegistry


# ── adapter parse / validation ────────────────────────────────────────────────


def test_a2a_parse_ok_and_missing_url():
    d = ADAPTERS["a2a"].parse(
        {"name": "helm", "type": "a2a", "url": "https://h/a2a", "auth": {"scheme": "bearer", "token": "sek"}}
    )
    assert d.name == "helm" and d.url == "https://h/a2a"
    assert d.auth_scheme == "bearer" and d.auth_token == "sek"
    with pytest.raises(DelegateError):
        ADAPTERS["a2a"].parse({"name": "x", "type": "a2a"})  # no url


def test_openai_parse_ok_and_requires_url_model():
    d = ADAPTERS["openai"].parse(
        {
            "name": "opus",
            "type": "openai",
            "url": "https://g/v1",
            "model": "protolabs/reasoning",
            "api_key": "k",
            "max_tokens": "50",
            "temperature": "0.1",
        }
    )
    assert d.model == "protolabs/reasoning" and d.api_key == "k"
    assert d.max_tokens == 50 and d.temperature == pytest.approx(0.1)
    with pytest.raises(DelegateError):
        ADAPTERS["openai"].parse({"name": "x", "type": "openai", "url": "https://g/v1"})  # no model


def test_acp_parse_ok_and_requires_command_workdir():
    d = ADAPTERS["acp"].parse(
        {
            "name": "proto",
            "type": "acp",
            "command": "proto",
            "args": ["--acp"],
            "workdir": "/tmp",
            "permissions": "READONLY",
            "confirm": "true",
        }
    )
    assert d.command == "proto" and d.args == ["--acp"] and d.workdir == "/tmp"
    assert d.permissions == "readonly" and d.confirm is True
    with pytest.raises(DelegateError):
        ADAPTERS["acp"].parse({"name": "x", "type": "acp", "command": "proto"})  # no workdir


def test_acp_parse_manage_git_fields():
    # Managed git (ADR 0076): off by default; fields parse with sane fallbacks.
    d = ADAPTERS["acp"].parse({"name": "c", "type": "acp", "command": "proto", "workdir": "/tmp"})
    assert d.manage_git is False and d.base_branch == "main" and d.branch_prefix == ""
    d = ADAPTERS["acp"].parse(
        {
            "name": "c",
            "type": "acp",
            "command": "proto",
            "workdir": "/tmp",
            "manage_git": "true",
            "base_branch": "  develop ",
            "branch_prefix": "wt-1",
        }
    )
    assert d.manage_git is True and d.base_branch == "develop" and d.branch_prefix == "wt-1"


def test_acp_parse_claude_code_alias():
    # `claude-code` is a convenience alias for the claude-agent-acp adapter (#1116):
    # the operator's intuitive name maps to the real binary, with no launch args.
    d = ADAPTERS["acp"].parse(
        {"name": "cc", "type": "acp", "command": "claude-code", "args": ["--stray"], "workdir": "/tmp"}
    )
    assert d.command == "claude-agent-acp" and d.args == []


def test_acp_parse_env_remove_and_flows_to_spec():
    # Subtractive env seam (#2117): env_remove parses to a clean list (stringified,
    # blanks dropped) and rides the client spec — so a caller that scopes the delegate
    # per-dispatch via dataclasses.replace gets the seam for free.
    d = ADAPTERS["acp"].parse(
        {
            "name": "coder",
            "type": "acp",
            "command": "proto",
            "workdir": "/tmp",
            "env_remove": ["PROTOAGENT_", "A2A_AUTH_TOKEN", 123, ""],
        }
    )
    assert d.env_remove == ["PROTOAGENT_", "A2A_AUTH_TOKEN", "123"]
    assert ADAPTERS["acp"]._spec(d)["env_remove"] == ["PROTOAGENT_", "A2A_AUTH_TOKEN", "123"]
    # A delegate WITHOUT env_remove defaults to [] and carries [] on the spec (no regression).
    d2 = ADAPTERS["acp"].parse({"name": "c", "type": "acp", "command": "proto", "workdir": "/tmp"})
    assert d2.env_remove == [] and ADAPTERS["acp"]._spec(d2)["env_remove"] == []


async def test_acp_probe_bare_claude_hints_the_adapter():
    # `claude` is on PATH but has no native ACP mode — the probe must steer to the
    # adapter rather than show green (the false-green the old PATH check gave, #1116).
    d = ADAPTERS["acp"].parse({"name": "x", "type": "acp", "command": "claude", "workdir": "/tmp"})
    res = await ADAPTERS["acp"].probe(d)
    assert res["ok"] is False and "claude-agent-acp" in res["error"]


async def test_acp_probe_fails_when_handshake_fails(monkeypatch, tmp_path):
    # A command on PATH + valid workdir that does NOT speak ACP must FAIL the probe —
    # the core fix for #1116 (PATH+workdir alone gave false confidence).
    import sys

    from plugins.coding_agent.acp_client import AcpClient, AcpError

    async def _boom(self):
        raise AcpError("agent exited")

    async def _noop(self):
        pass

    monkeypatch.setattr(AcpClient, "handshake", _boom)
    monkeypatch.setattr(AcpClient, "close", _noop)
    d = ADAPTERS["acp"].parse({"name": "x", "type": "acp", "command": sys.executable, "workdir": str(tmp_path)})
    res = await ADAPTERS["acp"].probe(d)
    assert res["ok"] is False and "handshake failed" in res["error"]


async def test_acp_probe_ok_on_successful_handshake(monkeypatch, tmp_path):
    import sys

    from plugins.coding_agent.acp_client import AcpClient

    async def _ok(self):
        self._protocol_version = 1

    async def _noop(self):
        pass

    monkeypatch.setattr(AcpClient, "handshake", _ok)
    monkeypatch.setattr(AcpClient, "close", _noop)
    d = ADAPTERS["acp"].parse({"name": "x", "type": "acp", "command": sys.executable, "workdir": str(tmp_path)})
    res = await ADAPTERS["acp"].probe(d)
    assert res["ok"] is True and "handshake OK" in res["detail"]


async def test_acp_probe_resolves_command_against_delegate_env_path(monkeypatch):
    # The probe must resolve the command against the SAME PATH the real spawn uses —
    # the delegate's env PATH overlaid on the process PATH — so a command reachable
    # only via the delegate env doesn't red-X the Test button while the spawn would
    # actually find it (#1299 probe-vs-spawn disagreement).
    import shutil

    seen: dict = {}

    def fake_which(cmd, path=None):
        seen["path"] = path
        return None  # force the not-on-PATH branch (so we never spawn a real process)

    monkeypatch.setattr(shutil, "which", fake_which)
    d = ADAPTERS["acp"].parse(
        {"name": "x", "type": "acp", "command": "npx", "workdir": "/tmp", "env": {"PATH": "/custom/bin"}}
    )
    res = await ADAPTERS["acp"].probe(d)
    assert res["ok"] is False and "not on PATH" in res["error"]
    assert seen["path"] == "/custom/bin"  # resolved against the delegate's env PATH


def test_secret_value_wins_then_env(monkeypatch):
    assert _secret({"token": "explicit"}, "token", "credentialsEnv") == "explicit"
    monkeypatch.setenv("MY_TOK", "fromenv")
    assert _secret({"credentialsEnv": "MY_TOK"}, "token", "credentialsEnv") == "fromenv"
    assert _secret({}, "token", "credentialsEnv") == ""


def test_delegate_types_schema_shape():
    types = {t["type"]: t for t in delegate_types()}
    assert set(types) == {"a2a", "openai", "acp"}
    # each type advertises a field schema with required keys
    for t in types.values():
        assert t["label"] and isinstance(t["fields"], list) and t["fields"]
        for f in t["fields"]:
            assert {"key", "label", "kind"} <= set(f)


# ── registry ──────────────────────────────────────────────────────────────────


def test_registry_parses_and_drops_bad():
    reg = DelegateRegistry(
        [
            {"name": "helm", "type": "a2a", "url": "https://h/a2a"},
            {"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m"},
            {"name": "bad", "type": "nope"},  # unknown type
            {"name": "helm", "type": "a2a", "url": "https://dup/a2a"},  # duplicate
            {"name": "incomplete", "type": "acp", "command": "proto"},  # no workdir
            "not-a-dict",
        ]
    )
    assert reg.names() == ["helm", "opus"]
    assert reg.get("helm").url == "https://h/a2a"  # first dup wins
    assert "helm" in reg.listing() and "a2a" in reg.listing()


async def test_registry_dispatch_unknown_raises():
    reg = DelegateRegistry([])
    with pytest.raises(DelegateError):
        await reg.dispatch("nope", "hi")


async def test_registry_conversation_key_needs_a_continuable_type_and_does_not_mutate_roster(monkeypatch):
    reg = DelegateRegistry(
        [
            {"name": "coder", "type": "acp", "command": "proto", "workdir": "/tmp"},
            {"name": "model", "type": "openai", "url": "https://g/v1", "model": "m"},
        ]
    )
    before = reg.roster()
    seen = {}

    async def _dispatch(d, query, *, timeout=None, item_id=None, resume_task_id=None):
        seen["delegate"] = d
        return "done"

    monkeypatch.setattr(ADAPTERS["acp"], "dispatch", _dispatch)

    assert await reg.dispatch("coder", "go", conversation_key="thread-1") == "done"
    assert seen["delegate"].conversation_key == "thread-1"
    assert seen["delegate"] is not reg.get("coder")
    assert reg.get("coder").conversation_key == ""
    assert reg.roster() == before
    # A stateless model endpoint has no conversation to select — still refused (#3360
    # widened this to `a2a`, whose peer-assigned contextId IS one; see
    # tests/test_a2a_room_context.py).
    with pytest.raises(DelegateError, match="conversation_key.*stateless"):
        await reg.dispatch("model", "go", conversation_key="thread-1")


async def test_registry_validates_permissions_ceiling_and_refuses_unenforceable_kinds():
    reg = DelegateRegistry(
        [
            {"name": "coder", "type": "acp", "command": "proto", "workdir": "/tmp"},
            {"name": "model", "type": "openai", "url": "https://g/v1", "model": "m"},
        ]
    )
    with pytest.raises(DelegateError, match="permissions.*readonly"):
        await reg.dispatch("coder", "readonly is just prompt text", permissions="auto")
    with pytest.raises(DelegateError, match="cannot enforce.*permissions"):
        await reg.dispatch("model", "readonly", permissions="readonly")


async def test_registry_applies_readonly_as_internal_acp_ceiling(monkeypatch):
    import plugins.coding_agent as CA

    seen = {}

    class _StubClient:
        last_stop_reason = None
        _permission = None

        async def prompt(self, query, timeout=None, **_callbacks):
            seen["query"] = query
            return "done"

    def _client_for(spec):
        seen["spec"] = spec
        return _StubClient()

    monkeypatch.setattr(CA, "_client_for", _client_for)
    reg = DelegateRegistry(
        [{"name": "coder", "type": "acp", "command": "proto", "workdir": "/tmp", "manage_git": True}]
    )

    assert await reg.dispatch("coder", "ordinary prompt", permissions="readonly") == "done"
    assert seen["query"] == "ordinary prompt"
    assert seen["spec"]["permissions_ceiling"] == "readonly"
    assert reg.get("coder").manage_git is True  # per-call copy; configured roster is unchanged


# ── delegate_to tool ──────────────────────────────────────────────────────────


def _register(delegates, monkeypatch):
    monkeypatch.setattr(P, "_load_delegates_config", lambda: delegates)
    from graph.plugins.host import PluginHost

    class _Reg:
        def __init__(self):
            self.config = {}
            self.tools = []
            self.host = PluginHost()

        def register_tool(self, t):
            self.tools.append(t)

    r = _Reg()
    P.register(r)
    return r


async def _invoke_delegate(tool, args):
    """Invoke through the real ToolNode-shaped call so injected ids are available."""
    result = await tool.ainvoke({"name": "delegate_to", "args": args, "id": "test-call", "type": "tool_call"})
    return getattr(result, "content", result)


async def _settle_until(predicate, *, timeout: float = 2.0):
    """Yield the event loop until ``predicate()`` holds, then return (asserting it did).

    A side effect driven by a chain of done-callbacks — an adopted dispatch task's
    ``kill_now`` firing after its tracking job is canceled (#5318) — settles over several
    loop iterations. The Windows proactor loop drains ready callbacks in a different order
    than the macOS/Linux selector loop, so asserting the effect inline assumes a scheduling
    order that doesn't hold cross-platform. Polling removes that assumption without
    weakening what is checked.
    """
    import asyncio

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    assert predicate(), "condition never settled"


def test_register_no_delegates_registers_only_propose(monkeypatch):
    """An empty roster still gets propose_delegate (#2944) — the consent-gated way
    OUT of the empty-roster dead end — and nothing else."""
    r = _register([], monkeypatch)
    assert [t.name for t in r.tools] == ["propose_delegate"]


def test_register_exposes_delegate_to_and_list_agents(monkeypatch):
    r = _register([{"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m"}], monkeypatch)
    assert [t.name for t in r.tools] == ["delegate_to", "list_agents", "propose_delegate"]
    assert "opus" in r.tools[0].description


async def test_register_sets_optional_invoke_delegate_and_forwards_call_options(monkeypatch):
    r = _register([{"name": "coder", "type": "acp", "command": "proto", "workdir": "/tmp"}], monkeypatch)
    seen = {}

    async def _dispatch(self, name, query, **kwargs):
        seen.update(name=name, query=query, **kwargs)
        return "done"

    monkeypatch.setattr(DelegateRegistry, "dispatch", _dispatch)

    assert await r.host.invoke_delegate("coder", "inspect", "review-1") == "done"
    assert seen == {
        "name": "coder",
        "query": "inspect",
        "conversation_key": "review-1",
        "permissions": "readonly",
    }


def test_register_always_clears_stale_invoke_delegate_when_roster_is_empty(monkeypatch):
    r = _register([], monkeypatch)
    r.host.invoke_delegate = lambda *args, **kwargs: None

    monkeypatch.setattr(P, "_load_delegates_config", lambda: [])
    P.register(r)

    assert r.host.invoke_delegate is None


def test_registry_roster_shape():
    reg = DelegateRegistry(
        [{"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m", "description": "a model"}]
    )
    assert reg.roster() == [{"name": "opus", "type": "openai", "description": "a model", "url": "https://g/v1"}]


def test_list_agents_lists_roster_with_health(monkeypatch):
    r = _register(
        [{"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m", "description": "a model"}], monkeypatch
    )
    la = next(t for t in r.tools if t.name == "list_agents")
    monkeypatch.setattr(
        "plugins.delegates.health.health_peek", lambda: {"opus": {"ok": True, "checked_at": H.time.time()}}
    )
    assert "🟢 opus (openai) — a model" in la.invoke({})


def test_list_agents_unknown_health_is_neutral(monkeypatch):
    r = _register([{"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m"}], monkeypatch)
    la = next(t for t in r.tools if t.name == "list_agents")
    monkeypatch.setattr("plugins.delegates.health.health_peek", lambda: {})
    assert "⚪ opus (openai)" in la.invoke({})


async def test_delegate_to_unknown_and_empty(monkeypatch):
    r = _register([{"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m"}], monkeypatch)
    tool = r.tools[0]
    assert "unknown delegate" in await _invoke_delegate(tool, {"target": "nope", "query": "hi"})
    assert "empty" in (await _invoke_delegate(tool, {"target": "opus", "query": "  "})).lower()


# ── delegate_to background=True (ADR 0050) ─────────────────────────────────────


class _FakeBgManager:
    """Records spawn_work calls; returns a fixed job id WITHOUT running the work — so the
    test asserts the detach happened, not the delegate dispatch."""

    def __init__(self):
        self.calls = []

    async def spawn_work(self, **kwargs):
        self.calls.append(kwargs)
        return "job-abc123"


async def test_delegate_to_background_spawns_detached_job(monkeypatch):
    r = _register([{"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m"}], monkeypatch)
    tool = r.tools[0]
    # Wire a fake BackgroundManager onto the runtime state the tool reaches for.
    import runtime.state as rs

    fake = _FakeBgManager()
    monkeypatch.setattr(rs.STATE, "background_mgr", fake, raising=False)
    # dispatch must NOT run inline — the fake spawn_work never calls work.
    monkeypatch.setattr(DelegateRegistry, "dispatch", _unexpected_dispatch)

    out = await _invoke_delegate(tool, {"target": "opus", "query": "build the thing", "background": True})
    assert "job-abc123" in out and "background" in out.lower()
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["kind"] == "delegate"
    assert call["result_author"] == "opus"
    assert "opus" in call["description"] and call["detail"] == "build the thing"
    # The queued work, when awaited, dispatches to the delegate.
    monkeypatch.setattr(DelegateRegistry, "dispatch", _fake_dispatch)
    assert await call["work"]() == "dispatched:build the thing"


async def test_background_job_is_titled_by_the_agents_summary(monkeypatch):
    """The job's description is its title everywhere it's listed (the Background panel,
    the chat's delegation row). The agent's one-line `summary` beats the prompt's opening
    words — a prompt that starts "Repo: …" made every job look the same."""
    r = _register([{"name": "sonnet", "type": "openai", "url": "https://g/v1", "model": "m"}], monkeypatch)
    tool = r.tools[0]
    import runtime.state as rs

    fake = _FakeBgManager()
    monkeypatch.setattr(rs.STATE, "background_mgr", fake, raising=False)
    monkeypatch.setattr(DelegateRegistry, "dispatch", _unexpected_dispatch)
    query = "Repo: protoLabsAI/x at /Users/kj/dev/x (Vite + React 19). THREE PHASES. Do them in order."
    await _invoke_delegate(
        tool, {"target": "sonnet", "query": query, "summary": "Land PR #13, fix the resume dates", "background": True}
    )
    await _invoke_delegate(tool, {"target": "sonnet", "query": query, "background": True})
    titled, untitled = fake.calls
    assert titled["description"] == "delegate → sonnet: Land PR #13, fix the resume dates"
    assert titled["detail"] == query  # the full prompt is still the job's record
    # The fallback is the query's FIRST SENTENCE — the same line the chat row falls back to
    # (infra.text.first_sentence), so a job's title and its row can't read differently.
    assert untitled["description"] == "delegate → sonnet: Repo: protoLabsAI/x at /Users/kj/dev/x (Vite + React 19)."


async def test_delegate_to_background_unknown_fails_fast(monkeypatch):
    r = _register([{"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m"}], monkeypatch)
    tool = r.tools[0]
    import runtime.state as rs

    monkeypatch.setattr(rs.STATE, "background_mgr", _FakeBgManager(), raising=False)
    out = await _invoke_delegate(tool, {"target": "nope", "query": "hi", "background": True})
    assert "unknown delegate" in out  # no orphan job for a bad target


async def test_delegate_to_background_falls_back_inline_without_manager(monkeypatch):
    r = _register([{"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m"}], monkeypatch)
    tool = r.tools[0]
    import runtime.state as rs

    monkeypatch.setattr(rs.STATE, "background_mgr", None, raising=False)
    monkeypatch.setattr(DelegateRegistry, "dispatch", _fake_dispatch)
    # No manager → background degrades to a normal inline dispatch, never worse than sync.
    out = await _invoke_delegate(tool, {"target": "opus", "query": "quick q", "background": True})
    assert out == "dispatched:quick q"


async def test_delegate_to_forwards_timeout_override(monkeypatch):
    """ACP keeps a bounded continuation budget beyond the caller's wait (#5318)."""
    r = _register([{"name": "coder", "type": "acp", "command": "proto", "workdir": "/tmp"}], monkeypatch)
    tool = r.tools[0]
    seen: dict = {}

    async def _dispatch(self, name, query, *, item_id=None, resume_task_id=None, timeout=None):
        seen["timeout"] = timeout
        return "done"

    monkeypatch.setattr(DelegateRegistry, "dispatch", _dispatch)
    assert await _invoke_delegate(tool, {"target": "coder", "query": "build", "timeout": 900}) == "done"
    assert seen["timeout"] == 2700.0


async def test_delegate_to_omitted_timeout_uses_configured_wait_budget(monkeypatch):
    """The configured wait budget also leaves time to collect the original ACP run."""
    r = _register([{"name": "coder", "type": "acp", "command": "proto", "workdir": "/tmp"}], monkeypatch)
    tool = r.tools[0]
    seen: dict = {"timeout": "unset"}

    async def _dispatch(self, name, query, *, item_id=None, resume_task_id=None, timeout=None):
        seen["timeout"] = timeout
        return "done"

    monkeypatch.setattr(DelegateRegistry, "dispatch", _dispatch)
    assert await _invoke_delegate(tool, {"target": "coder", "query": "build"}) == "done"
    assert seen["timeout"] == 3600.0


async def test_delegate_to_background_threads_timeout(monkeypatch):
    """A per-call timeout rides into the DETACHED work too, so a long coding job keeps it."""
    r = _register([{"name": "coder", "type": "acp", "command": "proto", "workdir": "/tmp"}], monkeypatch)
    tool = r.tools[0]
    import runtime.state as rs

    fake = _FakeBgManager()
    monkeypatch.setattr(rs.STATE, "background_mgr", fake, raising=False)
    seen: dict = {}

    async def _dispatch(self, name, query, *, item_id=None, resume_task_id=None, timeout=None, fresh_session=False):
        seen["timeout"] = timeout
        seen["fresh_session"] = fresh_session
        return f"dispatched:{query}"

    monkeypatch.setattr(DelegateRegistry, "dispatch", _dispatch)
    out = await _invoke_delegate(tool, {"target": "coder", "query": "big job", "background": True, "timeout": 1200})
    assert "job-abc123" in out
    # The queued work carries the override down to dispatch.
    assert await fake.calls[0]["work"]() == "dispatched:big job"
    assert seen["timeout"] == 1200.0
    assert seen["fresh_session"] is True


async def _fake_dispatch(self, name, query, *, item_id=None, resume_task_id=None, timeout=None):
    return f"dispatched:{query}"


async def _unexpected_dispatch(self, name, query, *, item_id=None, resume_task_id=None, timeout=None):
    raise AssertionError("dispatch must not run inline when a background job is spawned")


# ── dispatch with fakes ───────────────────────────────────────────────────────


class _FakeResp:
    def __init__(self, payload, status=200):
        self._p = payload
        self.status_code = status
        self.text = str(payload)

    def json(self):
        return self._p


class _FakeClient:
    def __init__(self, payload, **kw):
        self._p = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, **kw):
        return _FakeResp(self._p)


async def test_openai_dispatch(monkeypatch):
    import httpx

    payload = {"choices": [{"message": {"content": "the answer"}}]}
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(payload))
    d = ADAPTERS["openai"].parse({"name": "o", "type": "openai", "url": "https://g/v1", "model": "m"})
    assert await ADAPTERS["openai"].dispatch(d, "q") == "the answer"


def _openai_delegate():
    return ADAPTERS["openai"].parse({"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m"})


async def test_openai_http_error_names_the_delegate(monkeypatch):
    """An unattributed `HTTP 401` tells an agent that fanned out to several delegates
    neither which one failed nor why."""
    import httpx

    class _Failing(_FakeClient):
        async def post(self, url, **kw):
            return _FakeResp({"error": {"message": "invalid api key"}}, status=401)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _Failing(None))
    with pytest.raises(DelegateError) as ei:
        await ADAPTERS["openai"].dispatch(_openai_delegate(), "q")
    msg = str(ei.value)
    assert "opus" in msg and "401" in msg and "invalid api key" in msg


async def test_openai_transport_error_says_unreachable(monkeypatch):
    """Previously a ConnectError escaped the adapter and reached the tool as a raw
    exception type, so `unreachable` and `the model refused` read identically."""
    import httpx

    class _Refusing(_FakeClient):
        async def post(self, url, **kw):
            raise httpx.ConnectError("nope")

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _Refusing(None))
    with pytest.raises(DelegateError) as ei:
        await ADAPTERS["openai"].dispatch(_openai_delegate(), "q")
    assert "opus" in str(ei.value) and "unreachable" in str(ei.value)


async def test_openai_inline_error_object_beats_keyerror(monkeypatch):
    """An OpenAI-compatible endpoint that refuses in-band answers 200 with an `error`
    object and no `choices`; that used to surface as `unexpected response shape:
    'choices'`, hiding the endpoint's own explanation."""
    import httpx

    payload = {"error": {"message": "context length exceeded", "type": "invalid_request_error"}}
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(payload))
    with pytest.raises(DelegateError) as ei:
        await ADAPTERS["openai"].dispatch(_openai_delegate(), "q")
    assert "context length exceeded" in str(ei.value)


async def test_a2a_dispatch_inline_reply(monkeypatch):
    import httpx

    # message/send returns an artifact with text → _extract_text picks it up.
    payload = {"result": {"artifacts": [{"parts": [{"kind": "text", "text": "hi from peer"}]}]}}
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _FakeClient(payload))
    from security import policy

    monkeypatch.setattr(policy, "check_url", lambda url: None)
    d = ADAPTERS["a2a"].parse({"name": "p", "type": "a2a", "url": "https://p/a2a"})
    assert await ADAPTERS["a2a"].dispatch(d, "q") == "hi from peer"


async def test_a2a_dispatch_sends_version_header(monkeypatch):
    """ADR 0051 Slice 3 — the delegate A2A client MUST send A2A-Version: 1.0, else a
    strict 1.0 peer rejects the call with -32009."""
    import httpx

    captured: dict = {}

    class _CapClient(_FakeClient):
        async def post(self, url, **kw):
            captured["headers"] = kw.get("headers") or {}
            return _FakeResp({"result": {"artifacts": [{"parts": [{"kind": "text", "text": "ok"}]}]}})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _CapClient(None))
    from security import policy

    monkeypatch.setattr(policy, "check_url", lambda url: None)
    d = ADAPTERS["a2a"].parse({"name": "p", "type": "a2a", "url": "https://p/a2a"})
    await ADAPTERS["a2a"].dispatch(d, "q")
    assert captured["headers"].get("A2A-Version") == "1.0"


# ── a2a protocol-version negotiation ──────────────────────────────────────────


class _CardClient(_FakeClient):
    """Fake httpx client answering BOTH the agent-card GET (probe / version
    pre-check) and the JSON-RPC POST (dispatch), so the a2a version pre-flight is
    exercised fully offline."""

    def __init__(self, card, rpc=None, **kw):
        self._card = card
        self._rpc = rpc or {"result": {"artifacts": [{"parts": [{"kind": "text", "text": "hi from peer"}]}]}}

    async def get(self, url, **kw):
        return _FakeResp(self._card)

    async def post(self, url, **kw):
        return _FakeResp(self._rpc)


async def test_a2a_probe_returns_peer_protocol_version(monkeypatch):
    """probe() captures the peer's advertised A2A protocol version (the native
    supportedInterfaces field) — distinct from the peer's app `version`."""
    import httpx

    from security import policy

    card = {
        "name": "peer",
        "version": "1.2.3",
        "supportedInterfaces": [{"protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
    }
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _CardClient(card))
    monkeypatch.setattr(policy, "check_url", lambda url: None)
    d = ADAPTERS["a2a"].parse({"name": "p", "type": "a2a", "url": "https://p/a2a"})
    res = await ADAPTERS["a2a"].probe(d)
    assert res["ok"] is True
    assert res["protocol_version"] == "1.0"
    assert res["supported_versions"] == ["1.0"]
    assert res["version"] == "1.2.3"  # peer APP version, distinct from the protocol version


async def test_a2a_probe_reads_proto_free_hint(monkeypatch):
    """probe() also understands the top-level protocolVersion/supportedVersions
    hint a peer may expose without the proto supportedInterfaces list."""
    import httpx

    from security import policy

    card = {"name": "peer", "protocolVersion": "1.0", "supportedVersions": ["1.0"]}
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _CardClient(card))
    monkeypatch.setattr(policy, "check_url", lambda url: None)
    d = ADAPTERS["a2a"].parse({"name": "p", "type": "a2a", "url": "https://p/a2a"})
    res = await ADAPTERS["a2a"].probe(d)
    assert res["protocol_version"] == "1.0" and res["supported_versions"] == ["1.0"]


async def test_a2a_dispatch_rejects_version_mismatch(monkeypatch):
    """A peer that clearly advertises an A2A version we can't speak (e.g. 0.3) must
    fail fast with a legible mismatch — not get a 1.0 call sent and wait for an
    opaque -32009 mid-dispatch."""
    import httpx

    from security import policy

    card = {"name": "old-peer", "supportedInterfaces": [{"protocolVersion": "0.3"}]}
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _CardClient(card))
    monkeypatch.setattr(policy, "check_url", lambda url: None)
    d = ADAPTERS["a2a"].parse({"name": "p", "type": "a2a", "url": "https://p/a2a"})
    with pytest.raises(DelegateError) as ei:
        await ADAPTERS["a2a"].dispatch(d, "q")
    msg = str(ei.value)
    assert "0.3" in msg and "refusing" in msg.lower()


async def test_a2a_dispatch_proceeds_when_card_omits_version(monkeypatch):
    """An older peer / partial card that advertises no protocol version must NOT be
    blocked by the best-effort pre-check — dispatch falls through (the -32009
    mapping still covers a genuine incompatibility)."""
    import httpx

    from security import policy

    card = {"name": "peer"}  # nothing about protocol version anywhere
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _CardClient(card))
    monkeypatch.setattr(policy, "check_url", lambda url: None)
    d = ADAPTERS["a2a"].parse({"name": "p", "type": "a2a", "url": "https://p/a2a"})
    assert await ADAPTERS["a2a"].dispatch(d, "q") == "hi from peer"


async def test_acp_dispatch_reuses_client(monkeypatch):
    import plugins.coding_agent as CA

    class _StubClient:
        _permission = None

        async def prompt(self, query, timeout=600.0, **_callbacks):
            return "coding done"

    monkeypatch.setattr(CA, "_client_for", lambda spec: _StubClient())
    d = ADAPTERS["acp"].parse({"name": "proto", "type": "acp", "command": "proto", "workdir": "/tmp"})
    assert await ADAPTERS["acp"].dispatch(d, "fix the bug") == "coding done"


# ── #3091: ACP delegation timeout — raised default + per-call override ─────────


def test_acp_timeout_field_default_is_1800():
    """The Settings form field mirrors the code default, so the console shows 1800, not 600."""
    field = next(f for f in ADAPTERS["acp"].config_schema() if f.key == "timeout_s")
    assert field.default == 1800


def test_acp_configured_timeout_still_wins():
    """The raised default is only a default — an explicit per-delegate timeout_s overrides it."""
    d = ADAPTERS["acp"].parse({"name": "coder", "type": "acp", "command": "proto", "workdir": "/tmp", "timeout_s": 120})
    assert d.timeout_s == 120.0


def _stub_acp_prompt(monkeypatch, seen):
    """Wire a fake ACP client whose ``prompt`` records the timeout it is enforced with."""
    import plugins.coding_agent as CA

    class _StubClient:
        last_stop_reason = None
        _permission = None

        async def prompt(self, query, timeout=None, **_callbacks):
            seen["timeout"] = timeout
            return "done"

    monkeypatch.setattr(CA, "_client_for", lambda spec: _StubClient())


async def test_acp_dispatch_uses_configured_timeout(monkeypatch):
    """No per-call override ⇒ dispatch enforces the delegate's parsed default timeout_s.
    #3091: implementation-shaped ACP delegates (TDD cycles, venv setup, CI gates) outrun
    the old 600s default, so with no timeout_s configured the default is 1800s (30 min)."""
    seen: dict = {}
    _stub_acp_prompt(monkeypatch, seen)
    d = ADAPTERS["acp"].parse({"name": "coder", "type": "acp", "command": "proto", "workdir": "/tmp"})
    assert await ADAPTERS["acp"].dispatch(d, "go") == "done"
    assert seen["timeout"] == 1800.0


async def test_acp_dispatch_honors_per_call_timeout(monkeypatch):
    """A per-call ``timeout`` overrides the delegate's configured timeout_s for that call
    (enforced at ``client.prompt(query, timeout=timeout or d.timeout_s)``)."""
    seen: dict = {}
    _stub_acp_prompt(monkeypatch, seen)
    d = ADAPTERS["acp"].parse({"name": "coder", "type": "acp", "command": "proto", "workdir": "/tmp", "timeout_s": 300})
    assert await ADAPTERS["acp"].dispatch(d, "go", timeout=120) == "done"
    assert seen["timeout"] == 120


async def test_registry_dispatch_forwards_timeout_to_adapter(monkeypatch):
    """registry.dispatch threads a per-call timeout straight down to the adapter."""
    seen: dict = {}

    async def _capture(d, query, *, timeout=None, item_id=None, resume_task_id=None):
        seen["timeout"] = timeout
        return "ok"

    monkeypatch.setattr(ADAPTERS["acp"], "dispatch", _capture)
    reg = DelegateRegistry([{"name": "coder", "type": "acp", "command": "proto", "workdir": "/tmp"}])
    assert await reg.dispatch("coder", "go", timeout=900) == "ok"
    assert seen["timeout"] == 900


async def test_acp_teardown_evicts_every_conversation_for_the_workdir_scoped_client():
    """teardown reaps the exact cached client dispatch created — proving the
    spec/cache-key (incl. workdir) line up, so a per-call scoped workdir tears
    down its own subprocess."""
    import plugins.coding_agent as CA

    d = ADAPTERS["acp"].parse({"name": "proto", "type": "acp", "command": "proto", "workdir": "/tmp/wt-x"})
    spec = ADAPTERS["acp"]._spec(d)

    class _FakeClient:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    first = _FakeClient()
    second = _FakeClient()
    CA._CLIENTS[CA._cache_key({**spec, "conversation_key": "one"})] = first
    CA._CLIENTS[CA._cache_key({**spec, "conversation_key": "two"})] = second

    assert await ADAPTERS["acp"].teardown(d) is True
    assert first.closed is True and second.closed is True
    base_key = CA._cache_key(spec)
    assert not any(
        key == base_key or (len(key) == len(base_key) + 2 and key[: len(base_key)] == base_key) for key in CA._CLIENTS
    )
    assert await ADAPTERS["acp"].teardown(d) is False  # idempotent


# ── health prober (PR4) ───────────────────────────────────────────────────────

import plugins.delegates.health as H  # noqa: E402

pytestmark = pytest.mark.platform_sensitive


async def test_health_probe_all_populates_and_prunes(monkeypatch):
    H._HEALTH.clear()
    import plugins.delegates.store as store

    monkeypatch.setattr(
        store, "merged_delegates", lambda: [{"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m"}]
    )

    async def fake_probe(d):
        return {"ok": True, "latency_ms": 5, "detail": "ok"}

    monkeypatch.setattr(ADAPTERS["openai"], "probe", fake_probe)
    await H._probe_all()
    assert H._HEALTH["opus"]["ok"] is True
    assert "checked_at" in H._HEALTH["opus"]

    # delegate removed → pruned on the next sweep
    monkeypatch.setattr(store, "merged_delegates", lambda: [])
    await H._probe_all()
    assert "opus" not in H._HEALTH


async def test_health_probe_records_failure(monkeypatch):
    H._HEALTH.clear()
    import plugins.delegates.store as store

    monkeypatch.setattr(
        store, "merged_delegates", lambda: [{"name": "p", "type": "acp", "command": "proto", "workdir": "/tmp"}]
    )

    async def boom(d):
        raise RuntimeError("nope")

    monkeypatch.setattr(ADAPTERS["acp"], "probe", boom)
    await H._probe_all()
    assert H._HEALTH["p"]["ok"] is False and "nope" in H._HEALTH["p"]["error"]


# ── per-delegate backoff (remote-member health robustness) ─────────────────────


def test_backoff_delay_grows_then_caps():
    # healthy → base; each consecutive failure doubles; pinned at the ceiling.
    assert H._backoff_delay(0) == H._BACKOFF_BASE_S
    assert H._backoff_delay(1) == H._BACKOFF_BASE_S * 2
    assert H._backoff_delay(2) == H._BACKOFF_BASE_S * 4
    seq = [H._backoff_delay(i) for i in range(0, 8)]
    assert seq == sorted(seq)  # monotonically non-decreasing
    assert max(seq) == H._BACKOFF_MAX_S  # eventually caps
    assert H._backoff_delay(100) == H._BACKOFF_MAX_S  # stays capped


async def test_health_backoff_skips_until_due_then_resets_on_success(monkeypatch):
    H._HEALTH.clear()
    H._FAILURES.clear()
    H._NEXT_DUE.clear()
    import plugins.delegates.store as store

    monkeypatch.setattr(
        store, "merged_delegates", lambda: [{"name": "p", "type": "acp", "command": "proto", "workdir": "/tmp"}]
    )
    calls = {"n": 0}
    outcome = {"ok": False}

    async def probe(d):
        calls["n"] += 1
        return {"ok": outcome["ok"]}

    monkeypatch.setattr(ADAPTERS["acp"], "probe", probe)

    # t=0: first probe FAILS → backed off to base*2 out.
    await H._probe_all(now=0.0)
    assert calls["n"] == 1 and H._FAILURES["p"] == 1
    assert H._NEXT_DUE["p"] == H._backoff_delay(1)  # 0 + base*2

    # not yet due → skipped (a flaky peer isn't hammered every tick).
    await H._probe_all(now=H._backoff_delay(1) - 1.0)
    assert calls["n"] == 1

    # exactly due → re-probed, fails again → window widens further.
    due1 = H._NEXT_DUE["p"]
    await H._probe_all(now=due1)
    assert calls["n"] == 2 and H._FAILURES["p"] == 2
    assert H._NEXT_DUE["p"] == due1 + H._backoff_delay(2)

    # success resets to the base cadence and clears the failure count.
    outcome["ok"] = True
    due2 = H._NEXT_DUE["p"]
    await H._probe_all(now=due2)
    assert calls["n"] == 3 and "p" not in H._FAILURES
    assert H._NEXT_DUE["p"] == due2 + H._BACKOFF_BASE_S


@pytest.mark.parametrize("streak", [5000, 10**6])
def test_backoff_delay_caps_long_streaks_without_overflow(streak):
    from plugins.delegates import health as H

    healthy = H._backoff_delay(0, streak, observed=False)
    failing = H._backoff_delay(streak)
    assert healthy == H._HEALTHY_MAX_S
    assert failing == H._BACKOFF_MAX_S
    assert isinstance(healthy, float)
    assert isinstance(failing, float)


def test_healthy_cadence_relaxes_only_when_nobody_is_watching():
    """The existing backoff only slowed FAILING delegates; healthy ones paid the base
    cadence forever, which on 7 ACP delegates is ~5,000 subprocess launches a day for a
    status badge (#2542)."""
    # Someone is looking → unchanged, no matter how long it's been healthy.
    assert H._backoff_delay(0, 1, observed=True) == H._BACKOFF_BASE_S
    assert H._backoff_delay(0, 50, observed=True) == H._BACKOFF_BASE_S

    # Nobody looking → the cadence relaxes as the delegate proves itself, then pins.
    relaxed = [H._backoff_delay(0, n, observed=False) for n in range(1, 12)]
    assert relaxed == sorted(relaxed)
    assert relaxed[0] == H._BACKOFF_BASE_S  # first success is still base
    assert max(relaxed) == H._HEALTHY_MAX_S
    # The acceptance criterion: ≥5× fewer probes per hour on an idle instance.
    assert H._HEALTHY_MAX_S / H._BACKOFF_BASE_S >= 5

    # A failure outranks any success streak — it snaps straight back to the fail curve.
    assert H._backoff_delay(1, 50, observed=False) == H._BACKOFF_BASE_S * 2


def test_reading_the_snapshot_counts_as_being_watched(monkeypatch):
    """`health_snapshot` IS the panel rendering the badge, so it doubles as the
    "a human is here" signal — the surface knows, without extra plumbing."""
    H._last_observed = 0.0
    assert H._observed() is False

    H.health_snapshot()

    assert H._observed() is True


async def test_a_steady_delegate_is_probed_less_often_when_unobserved(monkeypatch):
    H._HEALTH.clear()
    H._FAILURES.clear()
    H._SUCCESSES.clear()
    H._NEXT_DUE.clear()
    H._last_observed = 0.0  # nobody has opened the panel
    import plugins.delegates.store as store

    monkeypatch.setattr(
        store, "merged_delegates", lambda: [{"name": "p", "type": "acp", "command": "proto", "workdir": "/tmp"}]
    )
    calls = {"n": 0}

    async def probe(d):
        calls["n"] += 1
        return {"ok": True}

    monkeypatch.setattr(ADAPTERS["acp"], "probe", probe)

    # Walk the delegate forward through repeated successes; each gap is its own cadence.
    now = 0.0
    gaps = []
    for _ in range(6):
        await H._probe_all(now=now)
        gaps.append(H._NEXT_DUE["p"] - now)
        now = H._NEXT_DUE["p"]

    assert calls["n"] == 6
    assert gaps[0] == H._BACKOFF_BASE_S  # unchanged at first
    assert gaps[-1] == H._HEALTHY_MAX_S  # settled at the relaxed steady state
    assert gaps == sorted(gaps)

    # It is still SKIPPED before it's due — the relaxed window is real, not cosmetic.
    await H._probe_all(now=now - 1.0)
    assert calls["n"] == 6


async def test_a_failure_snaps_a_relaxed_delegate_back(monkeypatch):
    """Relaxing must not cost responsiveness where it matters: the moment a steady
    delegate fails, it returns to the tight failure cadence."""
    H._HEALTH.clear()
    H._FAILURES.clear()
    H._SUCCESSES.clear()
    H._NEXT_DUE.clear()
    H._last_observed = 0.0
    import plugins.delegates.store as store

    monkeypatch.setattr(
        store, "merged_delegates", lambda: [{"name": "p", "type": "acp", "command": "proto", "workdir": "/tmp"}]
    )
    outcome = {"ok": True}

    async def probe(d):
        return {"ok": outcome["ok"]}

    monkeypatch.setattr(ADAPTERS["acp"], "probe", probe)

    now = 0.0
    for _ in range(6):
        await H._probe_all(now=now)
        now = H._NEXT_DUE["p"]
    assert H._SUCCESSES["p"] == 6

    outcome["ok"] = False
    await H._probe_all(now=now)

    assert "p" not in H._SUCCESSES and H._FAILURES["p"] == 1
    assert H._NEXT_DUE["p"] - now == H._BACKOFF_BASE_S * 2


async def test_health_backoff_state_pruned_with_delegate(monkeypatch):
    H._HEALTH.clear()
    H._FAILURES.clear()
    H._NEXT_DUE.clear()
    import plugins.delegates.store as store

    monkeypatch.setattr(
        store, "merged_delegates", lambda: [{"name": "p", "type": "acp", "command": "proto", "workdir": "/tmp"}]
    )

    async def boom(d):
        raise RuntimeError("nope")

    monkeypatch.setattr(ADAPTERS["acp"], "probe", boom)
    await H._probe_all(now=0.0)
    assert "p" in H._FAILURES and "p" in H._NEXT_DUE

    monkeypatch.setattr(store, "merged_delegates", lambda: [])
    await H._probe_all(now=1.0)
    assert "p" not in H._HEALTH and "p" not in H._FAILURES and "p" not in H._NEXT_DUE


def test_is_secretish_matches_tokens_not_substrings():
    """Panel on #2150: 'auth' inside 'author' must not classify GIT_AUTHOR_NAME as a
    secret (it was being auto-routed to secrets.yaml); real secret names still match."""
    from plugins.delegates.adapters import is_secretish

    assert not is_secretish("GIT_AUTHOR_NAME")
    assert not is_secretish("AUTHORITATIVE_DNS")
    for good in ("AUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "API_KEY", "MY_PASSWORD", "OAUTH_CLIENT", "GH_BEARER"):
        assert is_secretish(good), good


# ── last-dispatch outcome (item 6: health ≠ "the work went through") ──────────


@pytest.fixture(autouse=True)
def _clean_dispatch_status():
    from plugins.delegates import status

    status.reset()
    yield
    status.reset()


def _stub_registry(monkeypatch, behaviour):
    """A registry with one acp delegate whose adapter dispatch does `behaviour`."""
    from plugins.delegates.adapters import ADAPTERS

    reg = DelegateRegistry([{"name": "codex", "type": "acp", "command": "x", "workdir": "/tmp"}])

    async def _dispatch(d, query, *, timeout=None, item_id=None, resume_task_id=None):
        return behaviour()

    monkeypatch.setattr(ADAPTERS["acp"], "dispatch", _dispatch)
    return reg


async def test_dispatch_failure_is_recorded_for_the_panel(monkeypatch):
    """The reported failure mode: an acp probe only runs the ACP handshake, so a coder
    that launches but fails every session shows a green health dot. The last dispatch is
    the signal that disagrees."""
    from plugins.delegates import status

    def boom():
        raise DelegateError("delegate 'codex' (codex-acp): Internal error (JSON-RPC -32603): 429")

    reg = _stub_registry(monkeypatch, boom)
    with pytest.raises(DelegateError):
        await reg.dispatch("codex", "go")
    last = status.snapshot()["codex"]
    assert last["ok"] is False
    assert "-32603" in last["error"]
    assert last["at"] > 0


async def test_dispatch_success_clears_a_stale_failure(monkeypatch):
    """A failure that never clears reads as current and is worse than showing nothing."""
    from plugins.delegates import status

    status.record_failure("codex", "old news")
    reg = _stub_registry(monkeypatch, lambda: "done")
    assert await reg.dispatch("codex", "go") == "done"
    assert status.snapshot()["codex"]["ok"] is True
    assert "error" not in status.snapshot()["codex"]


async def test_cancelled_dispatch_is_not_a_delegate_failure(monkeypatch):
    """An operator hitting stop says nothing about the delegate — recording it would put
    a red mark on a healthy coder every time a turn is interrupted."""
    import asyncio

    from plugins.delegates import status

    def cancel():
        raise asyncio.CancelledError()

    reg = _stub_registry(monkeypatch, cancel)
    with pytest.raises(asyncio.CancelledError):
        await reg.dispatch("codex", "go")
    assert "codex" not in status.snapshot()


async def test_unknown_delegate_records_nothing(monkeypatch):
    """No delegate to attribute the failure to — a phantom row would be a bug, not a hint."""
    from plugins.delegates import status

    reg = DelegateRegistry([])
    with pytest.raises(DelegateError):
        await reg.dispatch("ghost", "go")
    assert status.snapshot() == {}


def test_status_prunes_deleted_delegates_and_caps_the_error():
    from plugins.delegates import status

    status.record_failure("gone", "x" * 5000)
    status.record_success("stays")
    assert len(status.snapshot()["gone"]["error"]) <= 400
    status.prune({"stays"})
    assert set(status.snapshot()) == {"stays"}


def test_list_payload_exposes_last_dispatch(monkeypatch):
    """The panel reads this off /api/delegates alongside `health`."""
    from plugins.delegates import api, status
    from plugins.delegates import store as S

    monkeypatch.setattr(
        S, "read_delegates_raw", lambda: [{"name": "codex", "type": "acp", "command": "x", "workdir": "/tmp"}]
    )
    monkeypatch.setattr(S, "secret_overlay", lambda *a, **k: {})
    monkeypatch.setattr(S, "env_secret_values", lambda overlay, name: {})
    status.record_failure("codex", "Internal error (JSON-RPC -32603)")
    row = api._list_payload()["delegates"][0]
    assert row["last_dispatch"]["ok"] is False
    assert "-32603" in row["last_dispatch"]["error"]


# ── field tiers: the form asks for what matters first ────────────────────────


def test_every_type_has_a_workable_primary_tier():
    """The console collapses `advanced` fields. The acp form was the complaint — 10 fields
    flat, most of them defaults nobody changes. Assert the split stays sane per type rather
    than pinning exact key lists, which would make adding a field a two-file chore."""
    for typ, adapter in ADAPTERS.items():
        fields = adapter.config_schema()
        primary = [f for f in fields if not f.advanced]
        assert primary, f"{typ}: every type needs at least one primary field"
        assert len(primary) <= 4, f"{typ}: primary tier has grown to {len(primary)} — re-tier it"
        # A required field is by definition not optional-with-a-sane-default.
        assert all(not f.advanced for f in fields if f.required), f"{typ}: a required field is hidden"


def test_env_editor_is_advanced_on_every_type():
    """The env editor is the largest control on the form (rows + secret toggles + the
    removal list) and most delegates never set one."""
    for typ, adapter in ADAPTERS.items():
        env = [f for f in adapter.config_schema() if f.kind == "envmap"]
        assert env, f"{typ}: expected an env field"
        assert all(f.advanced for f in env), f"{typ}: env should be advanced"


def test_acp_keeps_permissions_primary():
    """`permissions` governs whether the coding agent may run shell commands and delete
    files in its workdir. It has a default like the other advanced fields, but hiding a
    security control behind a collapsed section is a different kind of decision."""
    acp = {f.key: f for f in ADAPTERS["acp"].config_schema()}
    assert acp["permissions"].advanced is False
    for key in ("command", "args", "workdir"):
        assert acp[key].advanced is False, f"{key} must stay visible"
    for key in ("timeout_s", "manage_git", "base_branch", "branch_prefix", "confirm"):
        assert acp[key].advanced is True, f"{key} should be advanced"


def test_field_tier_is_serialized_to_the_console():
    """The form reads this off /api/delegate-types; without it in as_dict() the console
    silently renders everything inline."""
    for spec in delegate_types():
        assert all("advanced" in f for f in spec["fields"]), spec["type"]


# ── #2352/#2363: an interrupted coder reply must not look like a finished one ──


class _StopReasonClient:
    """Minimal stand-in for the pooled ``AcpClient``: returns a canned reply and the
    ``stopReason`` the real client records on every turn."""

    def __init__(self, reply: str, stop_reason: str | None):
        self._reply = reply
        self.last_stop_reason = stop_reason
        self._permission = None

    async def prompt(self, query, timeout=None, **_callbacks):
        return self._reply


def _acp_delegate():
    from plugins.delegates.adapters import AcpAdapter

    return AcpAdapter().parse({"name": "andrew", "type": "acp", "command": "claude-code", "workdir": "/tmp"})


async def _dispatch_with(monkeypatch, reply: str, stop_reason: str | None) -> str:
    import plugins.coding_agent as coding_agent
    from plugins.delegates.adapters import AcpAdapter

    monkeypatch.setattr(coding_agent, "_client_for", lambda spec: _StopReasonClient(reply, stop_reason))
    monkeypatch.setattr(coding_agent, "_make_permission", lambda spec: None)
    return await AcpAdapter()._prompt(_acp_delegate(), "do the thing")


async def test_max_tokens_reply_is_marked_incomplete(monkeypatch):
    """The reported failure (#2352): the model stopped at its output-token limit, the
    adapter returned the partial text, and the orchestrator could not tell it apart from
    a finished answer. `AcpClient.last_stop_reason` already knew — nothing read it."""
    out = await _dispatch_with(monkeypatch, "Here is the plan, step 1", "max_tokens")
    assert "Here is the plan, step 1" in out, "the partial work must be preserved"
    assert "incomplete reply" in out
    assert "CUT OFF" in out


async def test_refusal_is_marked_and_says_not_to_retry_verbatim(monkeypatch):
    out = await _dispatch_with(monkeypatch, "I can't help with that.", "refusal")
    assert "incomplete reply" in out
    assert "decline again" in out


async def test_end_turn_reply_is_returned_untouched(monkeypatch):
    """A normal completion must not grow a scary marker — the common path stays clean."""
    out = await _dispatch_with(monkeypatch, "Done: added /healthz and the tests pass.", "end_turn")
    assert out == "Done: added /healthz and the tests pass."


async def test_missing_stop_reason_is_returned_untouched(monkeypatch):
    """An ACP agent that omits stopReason must not be treated as truncated."""
    out = await _dispatch_with(monkeypatch, "fine", None)
    assert out == "fine"


async def test_cancelled_is_not_marked(monkeypatch):
    """An operator who hit stop already knows — mirrors status.py's rule that a
    cancellation is not a delegate failure."""
    out = await _dispatch_with(monkeypatch, "partial", "cancelled")
    assert out == "partial"


async def test_empty_reply_at_the_limit_still_explains_itself(monkeypatch):
    """A coder that produced nothing before hitting the cap would otherwise hand back an
    empty string — the one case where silence is the whole message."""
    out = await _dispatch_with(monkeypatch, "   ", "max_tokens")
    assert out.startswith("[no reply —")
    assert "output-token limit" in out


# ── propose_delegate (#2944): consent-gated registration ─────────────────────────


def _propose_tool():
    return P._build_propose_delegate()


def _acp_entry(name="cc"):
    return {"name": name, "type": "acp", "command": "/abs/claude-agent-acp", "workdir": "/abs/repo"}


async def test_propose_delegate_rejects_bad_entries_without_parking(monkeypatch):
    """Garbage never reaches the operator: shape/type errors return immediately."""
    parked = []
    monkeypatch.setattr("langgraph.types.interrupt", lambda payload: parked.append(payload))
    t = _propose_tool()
    assert (await t.ainvoke({"entry": {"name": "x", "type": "nope"}})).startswith("Error:")
    assert (await t.ainvoke({"entry": {"type": "acp"}})).startswith("Error:")  # no name
    assert parked == []


async def test_propose_delegate_refuses_a_duplicate(monkeypatch):
    from plugins.delegates import store as dstore

    monkeypatch.setattr(dstore, "read_delegates_raw", lambda: [_acp_entry()])
    parked = []
    monkeypatch.setattr("langgraph.types.interrupt", lambda payload: parked.append(payload))
    t = _propose_tool()
    out = await t.ainvoke({"entry": _acp_entry()})
    assert out.startswith("Error:") and "already exists" in out
    assert parked == []


async def test_propose_delegate_declines_unless_approve_is_exactly_true(monkeypatch):
    """Fail-closed: an auto-answered autonomous turn (string), an unchecked box, or
    a truthy-but-not-True value must all decline — nothing is written."""
    from plugins.delegates import store as dstore

    monkeypatch.setattr(dstore, "read_delegates_raw", lambda: [])
    writes = []
    monkeypatch.setattr(dstore, "upsert_delegate", lambda e, **_kw: writes.append(e))

    async def _probe(d):
        return {"ok": True}

    monkeypatch.setattr(ADAPTERS["acp"], "probe", _probe)
    t = _propose_tool()
    for answer in ("ok sure", {"approve": False}, {"approve": "true"}, {}):
        monkeypatch.setattr("langgraph.types.interrupt", lambda payload, _a=answer: _a)
        out = await t.ainvoke({"entry": _acp_entry(), "reason": "board coder"})
        assert "NOT registered" in out, answer
    assert writes == []


async def test_propose_delegate_registers_on_explicit_approval(monkeypatch):
    """The approval path writes through the same store seam as the console CRUD,
    hot-reloads, and reports the new roster. The consent card carries the entry
    (command path visible) and the probe result."""
    from plugins.delegates import store as dstore

    monkeypatch.setattr(dstore, "read_delegates_raw", lambda: [])
    writes = []
    monkeypatch.setattr(dstore, "upsert_delegate", lambda e, **_kw: writes.append(e))

    async def _probe(d):
        return {"ok": True, "detail": "handshake fine"}

    monkeypatch.setattr(ADAPTERS["acp"], "probe", _probe)

    async def _fake_reload():
        return True, "reloaded"

    import plugins.delegates.api as dapi

    monkeypatch.setattr(dapi, "_reload", _fake_reload)
    monkeypatch.setattr(dapi, "_list_payload", lambda: {"delegates": [{"name": "cc"}]})

    seen = {}

    def _interrupt(payload):
        seen.update(payload)
        return {"approve": True, "note": "go"}

    monkeypatch.setattr("langgraph.types.interrupt", _interrupt)
    t = _propose_tool()
    out = await t.ainvoke({"entry": _acp_entry(), "reason": "the board needs a coder"})

    assert writes and writes[0]["name"] == "cc"
    assert "Registered delegate 'cc'" in out and "roster reloaded" in out and "go" in out
    assert seen["kind"] == "form"
    assert "/abs/claude-agent-acp" in seen["description"]  # command path front and center
    assert "handshake fine" in seen["description"]  # probe result shown
    assert "the board needs a coder" in seen["description"]  # the agent's why


async def test_propose_delegate_refuses_a_name_taken_after_the_pre_check(monkeypatch):
    """The pre-check reads the roster before the config lock; a name registered between
    that read and the write is refused by the store (`expect="absent"`, under the lock)
    — the approval never overwrites someone else's delegate, and nothing reloads."""
    from plugins.delegates import store as dstore

    monkeypatch.setattr(dstore, "read_delegates_raw", lambda: [])
    expects = []

    def _taken(e, **kw):
        expects.append(kw.get("expect"))
        raise dstore.DelegateConflictError("taken")

    monkeypatch.setattr(dstore, "upsert_delegate", _taken)

    async def _probe(d):
        return {"ok": True}

    monkeypatch.setattr(ADAPTERS["acp"], "probe", _probe)
    reloads = []

    async def _fake_reload():
        reloads.append(1)
        return True, "reloaded"

    import plugins.delegates.api as dapi

    monkeypatch.setattr(dapi, "_reload", _fake_reload)
    monkeypatch.setattr("langgraph.types.interrupt", lambda _p: {"approve": True})
    out = await _propose_tool().ainvoke({"entry": _acp_entry(), "reason": "r"})

    assert expects == ["absent"]
    assert "registered by someone else while parked" in out and "nothing written" in out
    assert reloads == []


async def test_successful_dispatch_clears_probe_failure_and_backoff(monkeypatch):
    H._HEALTH["codex"] = {"ok": False, "checked_at": 900, "error": "card timeout"}
    H._FAILURES["codex"] = 4
    H._NEXT_DUE["codex"] = 1800
    monkeypatch.setattr(H.time, "time", lambda: 1000)
    reg = _stub_registry(monkeypatch, lambda: "done")
    await reg.dispatch("codex", "go")
    assert H._HEALTH["codex"] == {"ok": True, "checked_at": 1000, "source": "dispatch", "detail": "dispatch succeeded"}
    assert "codex" not in H._FAILURES
    assert H._NEXT_DUE["codex"] == 1000 + H._INTERVAL_S
    tool = P._build_list_agents(reg)
    assert "🟢 codex" in tool.invoke({})
    assert "dispatch succeeded, 0s ago" in tool.invoke({})
    import json

    row = json.loads(tool.invoke({"detail": True}))[0]
    assert row["probe"]["error"] == "card timeout"
    assert row["probe"]["age_seconds"] == 100
    assert row["last_dispatch"]["ok"] is True
    assert row["last_dispatch"]["age_seconds"] == 0


@pytest.mark.parametrize("age,badge", [(0, "🔴"), (360, "🔴"), (361, "⚪")])
def test_list_agents_failure_age_staleness_and_cached_detail(monkeypatch, age, badge):
    import json
    from plugins.delegates import status

    monkeypatch.setattr(H.time, "time", lambda: 1000)
    H._HEALTH["opus"] = {"ok": False, "checked_at": 1000 - age, "error": "ReadTimeout", "detail": "agent-card"}
    H._NEXT_DUE["opus"] = 1300
    status.record_failure("opus", "HTTP 503")
    reg = DelegateRegistry([{"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m"}])
    tool = P._build_list_agents(reg)
    text = tool.invoke({})
    assert text.startswith(f"{badge} opus")
    assert f"{age}s ago" in text and "ReadTimeout" in text
    assert ("stale" in text) == (age > 360)
    row = json.loads(tool.invoke({"detail": True}))[0]
    assert row["probe"] == {**H._HEALTH["opus"], "age_seconds": age}
    assert row["last_dispatch"] == {"ok": False, "at": 1000, "error": "HTTP 503", "age_seconds": 0}
    assert row["next_probe_at"] == 1300
    assert "url" not in row  # connection strings are not health diagnostics


def test_agent_health_reads_do_not_probe_or_change_cadence(monkeypatch):
    import json
    from plugins.delegates import store

    def forbidden(*args, **kwargs):
        pytest.fail("list_agents must only read memory")

    reg = DelegateRegistry([{"name": "opus", "type": "openai", "url": "https://g/v1", "model": "m"}])
    monkeypatch.setattr(store, "merged_delegates", forbidden)
    monkeypatch.setattr(H, "health_snapshot", forbidden)
    for adapter in ADAPTERS.values():
        monkeypatch.setattr(adapter, "probe", forbidden)
    monkeypatch.setattr(H.time, "time", lambda: 1000)
    H._last_observed = 10
    H._NEXT_DUE["opus"] = 1900
    H._SUCCESSES["opus"] = 5
    tool = P._build_list_agents(reg)
    assert "⚪ opus" in tool.invoke({}) and "never probed" in tool.invoke({})
    row = json.loads(tool.invoke({"detail": True}))[0]
    assert row["probe_state"] == "never probed" and row["probe"] is None
    assert row["last_dispatch"] is None
    H._HEALTH["opus"] = {"ok": True, "checked_at": 1000}
    assert "🟢 opus" in tool.invoke({})
    assert "0s ago" in tool.invoke({})
    tool.invoke({"detail": True})
    assert H._last_observed == 10
    assert H._NEXT_DUE["opus"] == 1900 and H._SUCCESSES["opus"] == 5
    assert not H._observed()
    copied = H.health_peek()
    copied["opus"]["probe"]["ok"] = False
    copied["opus"]["ok"] = False
    assert H._HEALTH["opus"]["ok"] is True


async def test_inflight_failed_probe_does_not_undo_new_dispatch(monkeypatch):
    import asyncio
    from plugins.delegates import store

    reg = _stub_registry(monkeypatch, lambda: "done")
    raw = {"name": "codex", "type": "acp", "command": "x", "workdir": "/tmp"}
    monkeypatch.setattr(store, "merged_delegates", lambda: [raw])
    started, finish = asyncio.Event(), asyncio.Event()

    async def probe(d):
        started.set()
        await finish.wait()
        return {"ok": False, "error": "old timeout"}

    monkeypatch.setattr(ADAPTERS["acp"], "probe", probe)
    task = asyncio.create_task(H._probe_all())
    await started.wait()
    await reg.dispatch("codex", "go")
    finish.set()
    await task
    assert H._HEALTH["codex"]["ok"] is True
    assert H._HEALTH["codex"]["source"] == "dispatch"
    assert "codex" not in H._FAILURES
    assert H.health_peek()["codex"]["probe"]["error"] == "old timeout"


async def test_a2a_probe_timeout_has_a_diagnostic_name(monkeypatch):
    import httpx
    from security import policy

    class TimeoutClient(_CardClient):
        async def get(self, url, **kw):
            raise httpx.ReadTimeout("")

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: TimeoutClient({}))
    monkeypatch.setattr(policy, "check_url", lambda url: None)
    d = ADAPTERS["a2a"].parse({"name": "p", "type": "a2a", "url": "https://p/a2a"})
    assert await ADAPTERS["a2a"].probe(d) == {"ok": False, "error": "ReadTimeout"}


@pytest.mark.parametrize("adoption", ["ok", "cancel", "missing", "store_failure"])
async def test_acp_foreground_timeout_collects_original_run(monkeypatch, tmp_path, adoption):
    """#5318: one prompt survives the wait deadline; collection never sends it twice."""
    import asyncio
    import re

    import plugins.coding_agent as pool
    from background.manager import BackgroundManager
    from background.store import BackgroundStore
    from runtime.state import STATE

    release = asyncio.Event()
    calls = []
    killed = []

    class Client:
        async def prompt(self, query, timeout, **kwargs):
            calls.append(query)
            await asyncio.wait_for(release.wait(), timeout)
            return "original result"

        def kill_now(self):
            killed.append(True)

    monkeypatch.setattr(pool, "_client_for", lambda spec: Client())
    monkeypatch.setattr(pool, "_drop_client", lambda spec: None)
    store = BackgroundStore(str(tmp_path / "jobs.db"))
    mgr = BackgroundManager(agent_name="test", invoke_url="http://unused", store=store)
    monkeypatch.setattr(STATE, "background_mgr", None if adoption == "missing" else mgr)
    if adoption == "store_failure":
        def fail(**kwargs):
            raise OSError("store unavailable")
        monkeypatch.setattr(store, "create", fail)
    tool = _register([{
        "name": "coder", "type": "acp", "command": "proto", "workdir": str(tmp_path), "timeout_s": 0.01,
    }], monkeypatch).tools[0]
    try:
        reply = await _invoke_delegate(tool, {"target": "coder", "query": "build once"})
        if adoption in ("missing", "store_failure"):
            assert "could not be kept as a collectable task" in reply
            assert "may still apply side effects" in reply
            assert killed == [True]
            assert not mgr._work_tasks
            return
        task_id = re.search(r"still running .* on task ([^.]+)\.", reply).group(1)
        # A second short wait retains the same task and does not cancel the prompt.
        args = {"target": "coder", "query": "", "resume_task_id": task_id}
        assert task_id in await _invoke_delegate(tool, args)
        assert not killed
        if adoption == "ok":
            # Re-sending after adoption must find the original job, even in the
            # foreground and with equivalent whitespace/case (#5318).
            for background in (False, True):
                duplicate = await _invoke_delegate(tool, {
                    "target": "coder", "query": " BUILD   once ", "background": background,
                })
                assert "Refused:" in duplicate
                assert task_id in duplicate
                assert calls == ["build once"]
        if adoption == "cancel":
            await mgr.cancel(task_id)
            assert "canceled" in await _invoke_delegate(tool, args)
            # cancel() only schedules the tracking job's cancellation; the adopted dispatch
            # task's kill_now fires a few loop hops later via a done-callback chain, and the
            # proactor loop orders that drain differently — so wait for it, don't assume it.
            await _settle_until(lambda: killed == [True])
            return
        # Collect while the prompt is still blocked, then release it: the collector must
        # wake on the run's completion. The 60 s budget is only a deadlock backstop — a
        # 1 s budget raced the dispatch's finalization on a loaded Windows runner and
        # reported "still running" for a run that was finishing fine.
        collecting = asyncio.Event()
        wait_work = mgr.wait_work

        async def wait_collecting(job_id, timeout):
            collecting.set()
            return await wait_work(job_id, timeout)

        monkeypatch.setattr(mgr, "wait_work", wait_collecting)
        collection = asyncio.create_task(_invoke_delegate(tool, {**args, "timeout": 60}))
        await asyncio.wait_for(collecting.wait(), 10)
        release.set()
        assert await collection == "original result"
        # Collection also works from the durable row once the live task is gone.
        mgr.store = BackgroundStore(str(tmp_path / "jobs.db"))
        assert await _invoke_delegate(tool, args) == "original result"
        assert calls == ["build once"]
        assert mgr.store.get(task_id).status == "completed"
        # A settled job must not prevent an intentional new run of the same ask.
        assert await _invoke_delegate(tool, {
            "target": "coder", "query": "build once", "timeout": 60,
        }) == "original result"
        assert calls == ["build once", "build once"]
    finally:
        release.set()
        await asyncio.gather(*mgr._fire_tasks, return_exceptions=True)


@pytest.mark.parametrize("fails", [False, True])
async def test_adopted_acp_preserves_room_exchange_without_blocking_collection(monkeypatch, tmp_path, fails):
    """Late room envelopes survive adoption, even while a collecting turn owns the lock."""
    import asyncio
    import re

    from background.manager import BackgroundManager
    from background.store import BackgroundStore
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import START, END, MessagesState, StateGraph
    from runtime.state import STATE
    from server.turn_control import _thread_lock

    builder = StateGraph(MessagesState)
    builder.add_node("turn", lambda state: {})
    builder.add_edge(START, "turn")
    builder.add_edge("turn", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    monkeypatch.setattr(STATE, "graph", graph)
    monkeypatch.setattr(STATE, "thread_id_resolver", None)
    mgr = BackgroundManager(
        agent_name="test", invoke_url="http://unused",
        store=BackgroundStore(str(tmp_path / "jobs.db")),
    )
    monkeypatch.setattr(STATE, "background_mgr", mgr)
    release = asyncio.Event()
    collecting = asyncio.Event()
    wait_work = mgr.wait_work

    async def wait_collecting(job_id, timeout):
        collecting.set()
        return await wait_work(job_id, timeout)

    monkeypatch.setattr(mgr, "wait_work", wait_collecting)
    calls = []

    async def dispatch(self, target, query, **kwargs):
        calls.append(query)
        await release.wait()
        if fails:
            raise DelegateError("coder failed")
        return "original result"

    monkeypatch.setattr(DelegateRegistry, "dispatch", dispatch)
    tool = _register([{
        "name": "coder", "type": "acp", "command": "proto", "workdir": str(tmp_path), "timeout_s": 0.01,
    }], monkeypatch).tools[0]
    state = {"session_id": "room-test", "messages": []}
    config = {"configurable": {"thread_id": "a2a:room-test"}}
    collection = None
    try:
        async with _thread_lock("a2a:room-test"):
            reply = await _invoke_delegate(tool, {"target": "coder", "query": "build once", "state": state})
            task_id = re.search(r"still running .* on task ([^.]+)\.", reply).group(1)
            # Start collection while the dispatch is still blocked and the turn
            # owns the lock. The timeout is only a deadlock backstop, not a
            # one-second performance requirement on a loaded Windows runner.
            args = {"target": "coder", "query": "", "resume_task_id": task_id, "state": state, "timeout": 60}
            collection = asyncio.create_task(_invoke_delegate(tool, args))
            await asyncio.wait_for(collecting.wait(), 10)
            release.set()
            result = await collection
            reply_text = "coder failed" if fails else "original result"
            assert reply_text in result
            assert not (await graph.aget_state(config)).values
        await asyncio.gather(*mgr._fire_tasks)
        # record_room writes ONLY the lead's question. The delegate's own reply is delivered
        # by the chat drain (result_author=coder) — writing it here too would duplicate the
        # coder's answer in the transcript (#5318), so it must NOT be on the thread yet.
        messages = (await graph.aget_state(config)).values["messages"]
        assert len(messages) == 1
        assert messages[0].type == "human"
        assert "build once" in messages[0].content
        assert messages[0].additional_kwargs["room"]["to"] == "coder"
        assert reply_text not in messages[0].content
        # The drain delivers the reply exactly once, authored by the coder.
        from server.chat import _drain_background

        drained, _ = _drain_background("room-test")
        assert len(drained) == 1
        assert drained[0].additional_kwargs["room"]["from"] == "coder"
        assert reply_text in drained[0].content
        # Collecting again re-sends nothing and writes no further room messages.
        again = await _invoke_delegate(tool, args)
        assert reply_text in again
        assert len((await graph.aget_state(config)).values["messages"]) == 1
        assert len(calls) == 1
    finally:
        release.set()
        if collection is not None:
            await asyncio.gather(collection, return_exceptions=True)
        await asyncio.gather(*mgr._fire_tasks, return_exceptions=True)
