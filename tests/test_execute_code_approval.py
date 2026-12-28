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
from plugins.execute_code import engine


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
    return calls


class _S(TypedDict, total=False):
    out: str


def _graph(ec, code):
    async def node(_state):
        return {"out": await ec.ainvoke({"code": code})}

    g = StateGraph(_S)
    g.add_node("run", node)
    g.add_edge(START, "run")
    g.add_edge("run", END)
    return g.compile(checkpointer=InMemorySaver())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resume", "runs"),
    [(False, False), ("denied", False), (True, True), ("approve", True)],
)
async def test_real_graph_interrupts_before_running_then_resume_decides(tmp_path, noted, resume, runs):
    marker = tmp_path / "marker.txt"
    app = _graph(engine.build_execute_code_tool([], graph_config=_cfg()), _script(marker))
    cfg = {"configurable": {"thread_id": "t"}}

    first = await app.ainvoke({}, cfg)
    (intr,) = first["__interrupt__"]
    assert intr.value["kind"] == "approval"
    assert intr.value["title"] == "Approve code execution?"
    assert str(marker) in intr.value["detail"]
    assert not marker.exists()
    assert noted == []  # no side effect before the interrupt (the body re-runs on resume)

    out = (await app.ainvoke(Command(resume=resume), cfg))["out"]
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
        assert any("bypass-permissions" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    if not runs:
        assert "not run" in out


@pytest.mark.asyncio
async def test_caller_that_cannot_approve_is_refused_without_a_card(monkeypatch, tmp_path):
    # may_approve=False also drops the bypass flag, so a bypass can't smuggle it through.
    out, asked, ran = await _run(monkeypatch, tmp_path, _cfg(), meta={"bypass_permissions": True}, may_approve=False)
    assert asked == [] and not ran
    assert out.startswith("Not run") and "can't give it" in out


@pytest.mark.asyncio
async def test_kernel_path_is_gated_too(monkeypatch, tmp_path):
    called = []

    async def _kernel(*a, **k):
        called.append(1)
        return "ran"

    from plugins.execute_code import kernel

    monkeypatch.setattr(kernel, "run_in_kernel", _kernel)
    monkeypatch.setattr(langgraph.types, "interrupt", lambda payload: "denied")
    ec = engine.build_execute_code_tool([], graph_config=_cfg(), session_state=True)
    out = await ec.ainvoke({"code": "print(1)", "state": {"session_id": "s1"}})
    assert called == [] and "not run" in out
    monkeypatch.setattr(langgraph.types, "interrupt", lambda payload: "approve")
    assert await ec.ainvoke({"code": "print(1)", "state": {"session_id": "s1"}}) == "ran"


@pytest.mark.asyncio
async def test_live_config_wins_over_the_build_snapshot(monkeypatch, tmp_path):
    # A settings save that turns the gate on applies without rebuilding the tool.
    monkeypatch.setattr(HOST, "config", lambda: _cfg())
    out, asked, ran = await _run(monkeypatch, tmp_path, _cfg(filesystem_run_requires_approval=False))
    assert asked and not ran
