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


async def test_harness_failure_returns_structured_error(monkeypatch):
    async def failed_run_code(*args, **kwargs):
        raise OSError("cannot start child process")

    monkeypatch.setattr("plugins.execute_code.run_code", failed_run_code)
    run = _run_service()
    assert await run("result = 1") == {
        "ok": False,
        "stdout": "",
        "result": None,
        "error": "Error: execute_code harness failed: OSError: cannot start child process",
    }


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

    r = _parse_run_output(_NO_RUNTIME_MESSAGE, "__s__", "__e__")
    assert r["ok"] is False and r["error"] == _NO_RUNTIME_MESSAGE.strip()


async def test_overlong_reply_is_not_a_silent_success(monkeypatch, tmp_path):
    # run_code appends the result after stdout and THEN truncates the whole reply, so the
    # result is lost: the service must say so, not return ok=True with result=None.
    monkeypatch.setattr("graph.sdk.plugin_store", lambda **kwargs: tmp_path)
    run = _run_service({"timeout": 20, "output_truncate": 200})
    r = await run("print('x' * 500)\nresult = {'n': 1}")
    assert r["ok"] is False
    assert r["result"] is None
    assert "output_truncate (200 chars)" in r["error"]
    assert r["stdout"].startswith("xxxx") and len(r["stdout"]) <= 200


async def test_overlong_reply_without_spill_store_is_still_an_error(monkeypatch):
    def _broken(**kwargs):
        raise OSError("read-only store")

    monkeypatch.setattr("graph.sdk.plugin_store", _broken)  # plain-truncation fallback
    run = _run_service({"timeout": 20, "output_truncate": 200})
    r = await run("result = 'y' * 500")
    assert r["ok"] is False and r["result"] is None
    assert "output_truncate (200 chars)" in r["error"]


async def test_reply_within_cap_keeps_result():
    run = _run_service({"timeout": 20, "output_truncate": 200})
    r = await run("print('short')\nresult = 7")
    assert r == {"ok": True, "stdout": "short", "result": 7, "error": ""}


def test_parse_flags_truncation_only_at_the_cut():
    sentinel, key = "__s__", "__k__"
    body = f"{sentinel}\n" + "z" * 50
    cut = body[:20] + "\n\n…[truncated to 20 chars]"
    assert _parse_run_output(cut, sentinel, key, 20)["ok"] is False
    # Same notice text printed by the script itself, within the cap, is plain stdout.
    own = f"{sentinel}\nhi\n\n…[truncated to 20 chars]"
    assert _parse_run_output(own, sentinel, key, 6000)["ok"] is True


def test_parse_normalises_windows_line_endings():
    # A Windows child prints CRLF: the sentinel line and stdout must still split cleanly.
    sentinel, key = "__s__", "__k__"
    wrapped = '{"__k__": "[1]"}'
    ok = _parse_run_output(f"{sentinel}\r\nhi\r\nthere\n--- result ---\n{wrapped}", sentinel, key)
    assert ok == {"ok": True, "stdout": "hi\nthere", "result": [1], "error": ""}
    failed = _parse_run_output(
        f"Error: script exited with code 1\r\nboom\n\n--- stdout before failure ---\n{sentinel}\r\nbefore",
        sentinel,
        key,
    )
    assert failed["ok"] is False and failed["stdout"] == "before"
    assert failed["error"] == "Error: script exited with code 1\nboom"


async def test_printed_result_marker_without_result_is_plain_stdout():
    # The script never sets `result` but prints text shaped like the engine's marker + JSON:
    # that is stdout, not a result.
    run = _run_service()
    r = await run("print('hi')\nprint('--- result ---')\nprint('{\"n\": 5}')")
    assert r == {"ok": True, "stdout": 'hi\n--- result ---\n{"n": 5}', "result": None, "error": ""}


async def test_printed_marker_and_real_result_keeps_the_real_one():
    run = _run_service()
    r = await run("print('--- result ---')\nprint('[9]')\nresult = 'real'")
    assert r == {"ok": True, "stdout": "--- result ---\n[9]", "result": "real", "error": ""}


async def test_placeholder_text_is_kept_as_real_stdout():
    run = _run_service()
    r = await run("print('(script produced no stdout)')")
    assert r == {"ok": True, "stdout": "(script produced no stdout)", "result": None, "error": ""}


async def test_sys_exit_zero_before_end_has_no_result():
    run = _run_service()
    r = await run("import sys\nresult = 1\nprint('--- result ---')\nprint('1')\nsys.exit(0)")
    assert r == {"ok": True, "stdout": "--- result ---\n1", "result": None, "error": ""}


async def test_empty_script_is_empty_stdout():
    run = _run_service()
    assert await run("") == {"ok": True, "stdout": "", "result": None, "error": ""}


async def test_atexit_output_keeps_result_and_shutdown_stdout():
    # atexit output lands AFTER the script's last statement but BEFORE the engine's
    # result marker: both the result and the shutdown stdout must survive.
    run = _run_service()
    r = await run("import atexit\natexit.register(lambda: print('bye'))\nprint('hi')\nresult = {'n': 3}")
    assert r == {"ok": True, "stdout": "hi\nbye", "result": {"n": 3}, "error": ""}


async def test_atexit_printed_marker_without_result_is_plain_stdout():
    run = _run_service()
    r = await run("import atexit\natexit.register(lambda: print('--- result ---\\n[4]'))")
    assert r == {"ok": True, "stdout": "--- result ---\n[4]", "result": None, "error": ""}


async def test_unserialisable_result_falls_back_to_string():
    run = _run_service()
    r = await run("result = {(1, 2): 'tuple key'}")
    assert r["ok"] is True and r["result"] == "{(1, 2): 'tuple key'}"
