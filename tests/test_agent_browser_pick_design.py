"""Optional design advice on Preview picks, using the scripted Vite page."""

import asyncio
import json
import os
import shutil
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.test_agent_browser_pick import (
    _content,
    page as page,
    pick,
    pick_socket as pick_socket,
    session as session,
)

pytestmark = pytest.mark.platform_sensitive
UI = "@example/ui"
PREFIX = ("Nearest design tokens for the computed styles. "
          "The source may already use them; read it before changing anything.\n")


@pytest.fixture
def tool(monkeypatch):
    check = SimpleNamespace(name="ds_check", metadata={"packages": ["other", UI]},
                            ainvoke=AsyncMock(return_value="report"))
    monkeypatch.setattr(pick, "_ds_check", None)
    pick.bind_design_tools([check], None)
    return check


def manifest(directory, package=UI, section="dependencies"):
    path = directory / "package.json"
    path.write_text(json.dumps({section: {package: "^1"}}))
    return path


@pytest.mark.parametrize("case", ["unrelated", "absent", "old plugin", "missing packages", "peer only"])
async def test_no_design_call_without_a_declared_dependency(session, tool, tmp_path, case):
    if case != "absent":
        manifest(tmp_path, "react" if case == "unrelated" else UI,
                 "peerDependencies" if case == "peer only" else "dependencies")
    if case == "old plugin":
        del tool.metadata
    elif case == "missing packages":
        tool.metadata = {}
    assert _content(await session.pick(20, 15))["design_system"] is None
    tool.ainvoke.assert_not_called()


@pytest.mark.parametrize("where", ["dependencies", "devDependencies", "root"])
async def test_nearest_package_or_project_root_can_opt_in(page, session, tool, tmp_path, where):
    if where == "root":
        manifest(page.path.parent, "react")
        manifest(tmp_path)
    else:
        manifest(page.path.parent, section=where)
    tool.ainvoke.return_value = "r" * 2100
    assert _content(await session.pick(20, 15))["design_system"] == (PREFIX + "r" * 2100)[:2048]


@pytest.mark.parametrize("background", [
    "rgba(0, 0, 0, 0)", "transparent", "hsla(240, 60%, 50%, 0.0)",
    "rgb(40 50 60 / 0%)", "color(display-p3 1 0 0 / 0)", "var(--pl-color-bg, red)",
])
async def test_design_check_ignores_defaults_but_pick_keeps_computed_styles(page, session, tool, tmp_path, background):
    manifest(tmp_path)
    page.chrome.styles = {
        "background-color": background, "gap": "0", "margin": "0px", "line-height": "normal",
        "box-shadow": "none", "width": "auto", "padding": "", "font-size": "var(--size)",
        "color": "rgba(10, 20, 0, 0.5)", "border": "rgb(1, 2, 0)",
    }
    data = _content(await session.pick(20, 15))
    assert data["styles"] == page.chrome.styles
    assert tool.ainvoke.await_args.args[0]["code"] == (
        "<a />\nconst style = `color: rgba(10, 20, 0, 0.5); border: rgb(1, 2, 0)`")

    del page.chrome.styles["color"], page.chrome.styles["border"]
    assert _content(await session.pick(20, 15))["design_system"] is None
    assert tool.ainvoke.await_count == 1


async def test_inline_variable_keeps_its_computed_color_out_of_design_check(session, tool, tmp_path, monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    manifest(tmp_path)
    script = """
    const innerWidth = 200, innerHeight = 100, window = {};
    const el = {nodeType: 1, localName: 'a', getAttribute: () => null,
      style: {getPropertyValue: name => name === 'background-color' ? 'var(--pl-color-bg)' : ''},
      getBoundingClientRect: () => ({top: 10, left: 5, bottom: 30, right: 100})};
    const getComputedStyle = () => ({getPropertyValue: name =>
      ({'background-color': 'rgb(243, 244, 246)', 'font-size': '16px'})[name] || ''});
    """
    call = session.cdp.call

    async def evaluate(method, **params):
        if method != "Runtime.callFunctionOn":
            return await call(method, **params)
        props = json.dumps(params["arguments"][0]["value"])
        js = script + f"console.log(JSON.stringify(({params['functionDeclaration']}).call(el, {props})))"
        return {"result": {"value": json.loads(subprocess.check_output([node, "-e", js], timeout=10))}}

    monkeypatch.setattr(session.cdp, "call", evaluate)
    data = _content(await session.pick(20, 15))
    assert data["styles"]["background-color"] == "rgb(243, 244, 246)"
    assert tool.ainvoke.await_args.args[0]["code"] == "<a />\nconst style = `font-size: 16px`"


async def test_only_nearest_manifest_and_root_count_and_edits_take_effect(page, session, tool, tmp_path):
    page.chrome.source = "app/components/Link.jsx"
    source = page.path.parent / page.chrome.source
    source.parent.mkdir(parents=True)
    source.write_bytes(page.path.read_bytes())
    manifest(page.path.parent)
    local = manifest(source.parent.parent, "react")
    assert _content(await session.pick(20, 15))["design_system"] is None
    tool.ainvoke.assert_not_called()

    manifest(local.parent)
    os.utime(local, (1_700_000_000, 1_700_000_000))
    assert _content(await session.pick(20, 15))["design_system"] == PREFIX + "report"
    local.write_text("{")
    assert _content(await session.pick(20, 15))["design_system"] is None
    local.unlink()
    assert _content(await session.pick(20, 15))["design_system"] == PREFIX + "report"


@pytest.mark.parametrize("fails", [False, True])
async def test_slow_check_outlives_picks_and_allows_cached_result_or_retry(session, tool, tmp_path, fails):
    manifest(tmp_path)
    release = asyncio.Event()
    finished = asyncio.Event()
    cache = {}

    async def slow_check(args):
        if not finished.is_set():
            await release.wait()
            finished.set()
            if fails:
                raise RuntimeError("plugin unavailable")
            cache[args["code"]] = "late report"
        return cache.get(args["code"], "retried")

    tool.ainvoke.side_effect = slow_check
    try:
        async with asyncio.timeout(0.3):
            assert _content(await session.pick(20, 15))["design_system"] is None
        assert _content(await session.pick(20, 15))["design_system"] is None
        assert tool.ainvoke.await_count == 1
    finally:
        release.set()
    await asyncio.wait_for(finished.wait(), 1)
    assert _content(await session.pick(20, 15))["design_system"] == PREFIX + ("retried" if fails else "late report")


@pytest.mark.parametrize("matching", [True, False])
def test_pick_mode_warms_only_matching_project_without_holding_stream(pick_socket, tmp_path, tool, matching):
    manifest(tmp_path, UI if matching else "react")
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    async def warm_up(args):
        started.set()
        await asyncio.to_thread(release.wait, 2)
        finished.set()

    tool.ainvoke.side_effect = warm_up
    with pick_socket as ws:
        try:
            ws.send_json({"t": "pick-mode", "enabled": True})
            if matching:
                assert started.wait(1)
            ws.send_json({"t": "pick-hover", "x": 20, "y": 15})
            assert ws.receive_json()["t"] == "pick-hover"
            assert not finished.is_set()
            assert tool.ainvoke.await_count == int(matching)
        finally:
            release.set()
