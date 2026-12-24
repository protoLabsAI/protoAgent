"""Optional design advice on Preview picks, using the scripted Vite page."""

import asyncio
import json
import os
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
    assert _content(await session.pick(20, 15))["design_system"] == "r" * 2048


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
    assert _content(await session.pick(20, 15))["design_system"] == "report"
    local.write_text("{")
    assert _content(await session.pick(20, 15))["design_system"] is None
    local.unlink()
    assert _content(await session.pick(20, 15))["design_system"] == "report"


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
    assert _content(await session.pick(20, 15))["design_system"] == ("retried" if fails else "late report")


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
