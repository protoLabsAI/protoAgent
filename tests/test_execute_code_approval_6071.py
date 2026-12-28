"""execute_code honours run_command's operator-approval gate (#6071, part 1).

``filesystem.run_requires_approval`` pauses every script for approval before it runs; the
per-turn ``/bypass`` (when ``filesystem.bypass_allowed``) skips it with an audit warning; a
caller that can't approve is refused; ``run_auto_approve`` never approves a script.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import langgraph.types
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from typing_extensions import TypedDict

from graph.middleware.request_context import request_metadata_scope
from graph.plugins.host import HOST
from plugins.execute_code import engine, kernel

pytestmark = pytest.mark.platform_sensitive


def _cfg(**over):
    base = {
        "filesystem_run_requires_approval": True,
        "filesystem_bypass_allowed": True,
        "filesystem_run_auto_approve": [],
    }
    base.update(over)
    return SimpleNamespace(**base)


def _script(marker):
    return f"open({str(marker)!r}, 'w').write('ran')\nprint('done')"


@pytest.fixture(autouse=True)
def _no_live_host_config(monkeypatch):
    # The build-time graph_config is the gate's source unless a test installs a live one.
    monkeypatch.setattr(HOST, "config", None)


@pytest.fixture
def noted(monkeypatch):
    calls = []
    monkeypatch.setattr(engine, "_note_unrecorded_writer", lambda state: calls.append("note"))
    monkeypatch.setattr(engine, "_record_script", lambda *a: calls.append("record"))
    monkeypatch.setattr(kernel, "_record_script", engine._record_script)
    return calls


class _S(TypedDict, total=False):
    out: str


def _graph(ec, code, session_id):
    async def node(_state):
        return {"out": await ec.ainvoke({"code": code, "state": {"session_id": session_id}})}

    g = StateGraph(_S)
    g.add_node("run", node)
    g.add_edge(START, "run")
    g.add_edge("run", END)
    return g.compile(checkpointer=InMemorySaver())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session_state", "resume", "runs"),
    [(False, False, False), (False, True, True), (True, "denied", False), (True, "approve", True)],
)
async def test_real_graph_interrupts_before_running_then_resume_decides(tmp_path, noted, session_state, resume, runs):
    marker = tmp_path / "marker.txt"
    sid = "approval-test"
    ec = engine.build_execute_code_tool([], graph_config=_cfg(), session_state=session_state)
    app = _graph(ec, _script(marker), sid)
    cfg = {"configurable": {"thread_id": "t"}}

    try:
        first = await app.ainvoke({}, cfg)
        (intr,) = first["__interrupt__"]
        assert intr.value["kind"] == "approval"
        assert intr.value["title"] == "Approve code execution?"
        assert intr.value["detail"] == _script(marker)
        assert not marker.exists()
        assert sid not in kernel._pool.kernels
        assert noted == []  # the body re-runs on resume

        out = (await app.ainvoke(Command(resume=resume), cfg))["out"]
        assert (sid in kernel._pool.kernels) is (session_state and runs)
    finally:
        await kernel.stop_session(sid)
    assert marker.exists() is runs
    if runs:
        assert "done" in out
        assert noted == ["note", "record"]
    else:
        assert "not run" in out and "Do not re-run" in out
        assert not out.startswith("Error")
        assert noted == []


async def _run(monkeypatch, tmp_path, cfg, *, meta=None, may_approve=True):
    asked = []

    def _interrupt(payload):
        asked.append(payload)
        return "denied"

    monkeypatch.setattr(langgraph.types, "interrupt", _interrupt)
    marker = tmp_path / "marker.txt"
    ec = engine.build_execute_code_tool([], graph_config=cfg)
    with request_metadata_scope(meta or {}, may_approve=may_approve):
        out = await ec.ainvoke({"code": _script(marker)})
    return out, asked, marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cfg", "meta", "asks", "runs"),
    [
        # bypass requested and allowed → runs unasked (audited below)
        (_cfg(), {"bypass_permissions": True}, False, True),
        # bypass requested but the host forbids it → still asks
        (_cfg(filesystem_bypass_allowed=False), {"bypass_permissions": True}, True, False),
        # gate off → nothing changes
        (_cfg(filesystem_run_requires_approval=False), {}, False, True),
        # run_auto_approve is a shell allowlist — never approves a script, even a catch-all
        (_cfg(filesystem_run_auto_approve=["python", "python3", "echo", "open"]), {}, True, False),
    ],
)
async def test_gate_matrix(monkeypatch, tmp_path, caplog, cfg, meta, asks, runs):
    with caplog.at_level(logging.WARNING, logger=engine.log.name):
        out, asked, ran = await _run(monkeypatch, tmp_path, cfg, meta=meta)
    assert bool(asked) is asks
    assert ran is runs
    if meta.get("bypass_permissions") and runs:
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("bypass-permissions" in msg and "sha256=" in msg for msg in warnings)
        assert all("marker.txt" not in msg for msg in warnings)
    if not runs:
        assert "not run" in out


@pytest.mark.asyncio
async def test_caller_that_cannot_approve_is_refused_without_a_card(monkeypatch, tmp_path):
    # may_approve=False also drops the bypass flag, so a bypass can't smuggle it through.
    out, asked, ran = await _run(monkeypatch, tmp_path, _cfg(), meta={"bypass_permissions": True}, may_approve=False)
    assert asked == [] and not ran
    assert out.startswith("Not run") and "can't give it" in out


@pytest.mark.asyncio
async def test_live_config_wins_over_the_build_snapshot(monkeypatch, tmp_path):
    current = _cfg(filesystem_run_requires_approval=False)
    monkeypatch.setattr(HOST, "config", lambda: current)
    ec = engine.build_execute_code_tool([], graph_config=current)
    marker = tmp_path / "marker.txt"
    assert "done" in await ec.ainvoke({"code": "print('done')"})

    # A settings save replaces the config while the same tool is still bound.
    current = _cfg()
    app = _graph(ec, _script(marker), "live-config")
    first = await app.ainvoke({}, {"configurable": {"thread_id": "live"}})
    assert first["__interrupt__"][0].value["kind"] == "approval"
    assert not marker.exists()
