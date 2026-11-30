"""The ``execute_code.run`` plugin service (ADR 0116 seam for ADR 0136 D3 workflow code steps).

Runs real child processes, like tests/test_execute_code.py."""

from pathlib import Path

import pytest

from graph import plugin_services, sdk
from graph.plugins.registry import PluginRegistry
from plugins.execute_code import _parse_run_output, register

pytestmark = pytest.mark.platform_sensitive


class _FakeRegistry:
    """Captures register_service; every other register-time seam is a no-op."""

    def __init__(self, config=None):
        self.config = config or {}
        self.services = {}

    def live_config(self):
        return self.config

    def register_service(self, name, fn, description=""):
        self.services[name] = fn

    def register_late_tool_factory(self, _factory):
        pass

    def on(self, _topic, _handler):
        pass

    def register_surface(self, *_a, **_kw):
        pass


def _run_service(config=None):
    reg = _FakeRegistry(config or {"timeout": 20, "output_truncate": 6000})
    register(reg)
    return reg.services["run"]


def test_service_resolves_through_sdk():
    reg = PluginRegistry("execute_code", Path("."), config={"timeout": 20})
    register(reg)
    assert "execute_code.run" in reg.services
    saved = (dict(plugin_services._SERVICES), dict(plugin_services._SERVICE_META))
    try:
        plugin_services.set_plugin_services(reg.services, reg.service_meta)
        fn = sdk.service("execute_code.run")
        assert callable(fn)
    finally:
        plugin_services.set_plugin_services(*saved)


def test_fake_registry_without_register_service_still_registers():
    reg = _FakeRegistry()
    del reg.services
    reg.register_service = None  # an older host: getattr guard sees None
    register(reg)  # must not raise


async def test_inputs_and_result_round_trip():
    run = _run_service()
    r = await run("result = {'n': inputs['x'] + 1}", inputs={"x": 1})
    assert r == {"ok": True, "stdout": "", "result": {"n": 2}, "error": ""}


async def test_stdout_and_result_are_split():
    run = _run_service()
    r = await run("print('hi')\nprint('--- result ---')\nresult = [1, 2]")
    assert r["ok"] is True
    assert r["stdout"] == "hi\n--- result ---"
    assert r["result"] == [1, 2]


async def test_no_result_is_none_and_inputs_default_empty():
    run = _run_service()
    r = await run("print(len(inputs))")
    assert r == {"ok": True, "stdout": "0", "result": None, "error": ""}


async def test_raising_script_reports_error():
    run = _run_service()
    r = await run("print('before')\nraise ValueError('kaboom-123')")
    assert r["ok"] is False
    assert "kaboom-123" in r["error"]
    assert r["result"] is None
    assert r["stdout"] == "before"


async def test_no_tools_are_bridged():
    run = _run_service()
    r = await run("tools.web_search(query='x')")
    assert r["ok"] is False
    assert "web_search" in r["error"]


async def test_timeout_defaults_to_config_and_reports_error():
    run = _run_service({"timeout": 0.5})
    r = await run("import time\ntime.sleep(10)")
    assert r["ok"] is False
    assert "timed out after 0.5s" in r["error"]


def test_no_runtime_message_is_an_error():
    from plugins.execute_code.engine import _NO_RUNTIME_MESSAGE

    r = _parse_run_output(_NO_RUNTIME_MESSAGE, "__s__")
    assert r["ok"] is False and r["error"] == _NO_RUNTIME_MESSAGE.strip()
