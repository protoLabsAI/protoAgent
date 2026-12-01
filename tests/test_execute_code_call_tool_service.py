"""The ``execute_code.call_tool`` plugin service (ADR 0116 seam for ADR 0136 D7 workflow
tool steps): one agent tool, called under the execute_code bridge policy."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.tools import tool

import plugins.execute_code as ec
from graph import plugin_services, sdk
from graph.plugins.registry import PluginRegistry
from plugins.execute_code import engine, register

pytestmark = pytest.mark.platform_sensitive


@tool
def echo_tool(text: str) -> str:
    """Echo the text back."""
    return f"echo:{text}"


@tool
def other_tool(text: str) -> str:
    """Not on the allowlist."""
    return "should never run"


class _FakeRegistry:
    """Captures register_service and the late-tool factory; other seams are no-ops."""

    def __init__(self, config=None):
        self.config = config or {}
        self.services = {}
        self.factory = None

    def live_config(self):
        return self.config

    def register_service(self, name, fn, description=""):
        self.services[name] = fn

    def register_late_tool_factory(self, factory):
        self.factory = factory

    def on(self, _topic, _handler):
        pass

    def register_surface(self, *_a, **_kw):
        pass


@pytest.fixture(autouse=True)
def _fresh_build(monkeypatch):
    # The holder is module-level: isolate each test from earlier factory runs.
    monkeypatch.setattr(ec, "_LATEST_BUILD", {})


@pytest.fixture
def audit_rows(monkeypatch):
    rows = []
    monkeypatch.setattr(engine, "_record_bridged_call", lambda *a, **kw: rows.append((a, kw)))
    return rows


def _service(config=None):
    reg = _FakeRegistry(config if config is not None else {"tools": ["echo_tool"]})
    register(reg)
    return reg, reg.services["call_tool"]


def test_call_tool_resolves_through_sdk():
    reg = PluginRegistry("execute_code", Path("."), config={})
    register(reg)
    assert "execute_code.call_tool" in reg.services
    saved = (dict(plugin_services._SERVICES), dict(plugin_services._SERVICE_META))
    try:
        plugin_services.set_plugin_services(reg.services, reg.service_meta)
        assert callable(sdk.service("execute_code.call_tool"))
    finally:
        plugin_services.set_plugin_services(*saved)


async def test_before_any_build_reports_not_loaded(audit_rows):
    _reg, call_tool = _service()
    r = await call_tool("echo_tool", {"text": "hi"})
    assert r == {"ok": False, "output": "", "error": "execute_code has not loaded its tools yet"}
    assert audit_rows == []


async def test_allowed_tool_runs_and_is_audited(audit_rows):
    reg, call_tool = _service()
    reg.factory([echo_tool, other_tool], None)
    r = await call_tool("echo_tool", {"text": "hi"}, session_id="s1")
    assert r == {"ok": True, "output": "echo:hi", "error": ""}
    assert len(audit_rows) == 1
    (session_id, name, args, result, _ms, success), _kw = audit_rows[0]
    assert (session_id, name, args, result, success) == ("s1", "echo_tool", {"text": "hi"}, "echo:hi", True)


async def test_tool_outside_allowlist_names_extra_tools(audit_rows):
    reg, call_tool = _service()
    reg.factory([echo_tool, other_tool], None)
    r = await call_tool("other_tool", {"text": "x"})
    assert r["ok"] is False and r["output"] == ""
    assert "other_tool" in r["error"] and "extra_tools" in r["error"]
    assert audit_rows == []


async def test_extra_tools_widens_the_allowlist(audit_rows):
    reg, call_tool = _service({"tools": ["echo_tool"], "extra_tools": ["other_tool"]})
    reg.factory([echo_tool, other_tool], None)
    r = await call_tool("other_tool", {"text": "x"})
    assert r == {"ok": True, "output": "should never run", "error": ""}


async def test_execute_code_itself_is_never_callable(audit_rows):
    reg, call_tool = _service({"tools": ["echo_tool", "execute_code"]})
    built = reg.factory([echo_tool], None)
    assert built.name == "execute_code"
    reg.factory([echo_tool, built], None)
    r = await call_tool("execute_code", {"code": "print(1)"})
    assert r["ok"] is False and "extra_tools" in r["error"]


async def test_denylisted_tool_is_blocked_by_policy(audit_rows):
    reg, call_tool = _service()
    cfg = SimpleNamespace(
        enforcement_enabled=True,
        enforcement_disallowed_tools=["echo_tool"],
        enforcement_rate_limits=None,
        plugin_config={},
    )
    reg.factory([echo_tool], cfg)
    r = await call_tool("echo_tool", {"text": "hi"})
    assert r["ok"] is False and r["output"] == ""
    assert r["error"].startswith("Blocked by policy")
    # The denial is a recorded bridged call, like on the script path.
    assert len(audit_rows) == 1 and audit_rows[0][0][5] is False


async def test_rate_limit_window_spans_service_calls(audit_rows):
    reg, call_tool = _service()
    cfg = SimpleNamespace(
        enforcement_enabled=True,
        enforcement_disallowed_tools=None,
        enforcement_rate_limits={"echo_tool": {"max": 1, "window_seconds": 60}},
        plugin_config={},
    )
    reg.factory([echo_tool], cfg)
    assert (await call_tool("echo_tool", {"text": "a"}))["ok"] is True
    second = await call_tool("echo_tool", {"text": "b"})
    assert second["ok"] is False and second["error"].startswith("Blocked by policy")
