"""Redo of an undone turn (tools.turn_restore.redo, POST /api/fs/undo/redo, ADR 0112 #turn-undo)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage

from graph.config import LangGraphConfig
from operator_api.browse_routes import register_browse_routes
from runtime.state import STATE
from server import turn_control
from tools import turn_restore, turn_undo
from tools.code_workspace import revision, save_document
from tools.fs_tools import _registry_from_config, build_fs_tools

pytestmark = pytest.mark.platform_sensitive


@pytest.fixture(autouse=True)
def _fresh_failure_markers():
    turn_undo._MEMORY.clear()
    yield
    turn_undo._MEMORY.clear()


@pytest.fixture
def published(monkeypatch):
    events = []

    def publish(project, paths, *, source, **_):
        if source != "agent":
            events.append((project, sorted(paths), source))
        return True

    monkeypatch.setattr("graph.fs_changes.publish_fs_changed", publish)
    return events


@pytest.fixture
def ws(tmp_path, monkeypatch, published):
    from graph.plugins.host import HOST

    monkeypatch.setattr(HOST, "config", None)
    root = tmp_path.resolve() / "project"
    root.mkdir()
    other = root.parent / "other"
    other.mkdir()
    cfg = LangGraphConfig(
        filesystem_code_pane=True, filesystem_allow_run=True, filesystem_run_requires_approval=False,
        filesystem_projects=[
            {"name": "p", "path": str(root), "write": True},
            {"name": "q", "path": str(other), "write": True},
        ],
    )
    monkeypatch.setattr(STATE, "graph_config", cfg, raising=False)
    tools = {tool.name: tool for tool in build_fs_tools(cfg)}
    registry = _registry_from_config(cfg)

    def call(tool, path, turn="t", **args):
        state = {"session_id": "s", "messages": [HumanMessage("edit", id=turn)]}
        return tools[tool].invoke({"project": "p", "path": path, "state": state, **args})

    app = FastAPI()
    register_browse_routes(app)
    return SimpleNamespace(
        root=root, other=other, call=call, client=TestClient(app), published=published,
        undo=lambda turns=("t",), paths=None: turn_restore.undo("s", list(turns), paths, registry=registry),
        redo=lambda turns=("t",), paths=None: turn_restore.redo("s", list(turns), paths, registry=registry),
    )


def _three_files(ws):
    """Turn "t" edits a (CRLF, mode 751) and b, and creates c. Returns the turn's result bytes."""
    a, b = ws.root / "a", ws.root / "b"
    a.write_bytes(b"one\r\ntwo\r\n")
    b.write_bytes(b"bee\n")
    if os.name == "posix":
        a.chmod(0o751)
    ws.call("write_file", "a", content="agent one\r\nagent two\r\n")
    ws.call("edit_file", "b", old="bee", new="wasp")
    ws.call("write_file", "c", content="created\r\n")
    return {name: (ws.root / name).read_bytes() for name in "abc"}


def _redoable(ws, turn="t"):
    rows = ws.client.get("/api/fs/undo", params={"session": "s"}).json()["turns"]
    return next(row["redoable"] for row in rows if row["turn"] == turn)


def _redo(ws, **body):
    return ws.client.post("/api/fs/undo/redo", json={"session": "s", **body})


@pytest.mark.parametrize("windows", [True] if os.name == "nt" else [False, True])
def test_undo_then_redo_puts_back_the_turns_bytes_and_mode(ws, monkeypatch, windows):
    monkeypatch.setattr(turn_restore, "_WINDOWS", windows)
    after = _three_files(ws)
    assert _redoable(ws) is False
    undone = ws.client.post("/api/fs/undo", json={"session": "s", "turns": ["t"]})
    assert undone.status_code == 200 and undone.json()["not_redoable"] == []
    assert not (ws.root / "c").exists() and (ws.root / "a").read_bytes() == b"one\r\ntwo\r\n"
    assert _redoable(ws) is True

    done = _redo(ws, turns=["t"])
    assert done.status_code == 200, done.text
    assert set(done.json()) == {"restored", "not_restored", "incomplete", "incomplete_reasons", "message"}
    # Redo recreates c. Windows can preserve a and b's existing modes but cannot
    # apply the recorded permission bits to the new file.
    assert done.json()["incomplete"] is windows
    assert done.json()["incomplete_reasons"] == (
        ["File permissions are not covered by redo on this system: c."] if windows else []
    )
    if windows:
        assert not done.json()["message"].startswith("Restored")
    assert sorted(done.json()["restored"]) == ["a", "b", "c"]
    assert {name: (ws.root / name).read_bytes() for name in "abc"} == after
    if os.name == "posix":
        assert stat.S_IMODE((ws.root / "a").stat().st_mode) == 0o751
    assert ws.published[-1] == ("p", ["a", "b", "c"], "undo")
    row, = ws.client.get("/api/fs/undo", params={"session": "s"}).json()["turns"]
    assert row["undone_paths"] == [] and row["redoable"] is False
    # The record was consumed: its bytes are gone from the journal.
    assert not any(path.name.startswith("redo-") for path in turn_undo._root().rglob("*"))
    again = ws.redo()
    assert again.ok and not again.restored and again.message == "Nothing to redo."


def test_change_after_undo_is_a_conflict_and_paths_subset_redoes_the_rest(ws):
    after = _three_files(ws)
    assert ws.undo().ok
    b = ws.root / "b"
    save_document(ws.root, b, "operator edit\n", revision(b, "bee\n"))
    before = {name: (ws.root / name).read_bytes() if (ws.root / name).exists() else None for name in "abc"}

    refused = _redo(ws, turns=["t"])
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert detail["code"] == "conflict"
    assert detail["conflicts"] == [{"path": "b", "reason": "b changed after the undo."}]
    assert "operator" not in refused.text.lower() and "engineer" not in refused.text.lower()
    assert {name: (ws.root / name).read_bytes() if (ws.root / name).exists() else None for name in "abc"} == before
    assert ws.published[-1][1] == ["a", "b", "c"]  # only the undo announced a change

    only_a = _redo(ws, turns=["t"], paths=["a"])
    assert only_a.status_code == 200, only_a.text
    assert only_a.json()["restored"] == ["a"]
    assert (ws.root / "a").read_bytes() == after["a"]
    assert b.read_bytes() == b"operator edit\n" and not (ws.root / "c").exists()
    assert {row["path"]: row["reason"] for row in only_a.json()["not_restored"]} == {
        "b": "b changed after the undo.", "c": "c was not selected.",
    }


def test_new_message_expires_redo(ws):
    _three_files(ws)
    assert ws.undo().ok
    # Unattended turns and HITL resumes are not a new message.
    turn_control.expire_redo_on_message("s", "scheduler")
    turn_control.expire_redo_on_message("s", "local", resume=True)
    assert _redoable(ws) is True

    turn_control.expire_redo_on_message("s", "local")
    assert _redoable(ws) is False
    expired = _redo(ws, turns=["t"])
    assert expired.status_code == 409
    assert expired.json()["detail"]["code"] == "redo_expired"
    assert not (ws.root / "c").exists()
    assert not any(path.name.startswith("redo-") for path in turn_undo._root().rglob("*"))


def test_expired_group_refuses_a_redo_of_its_older_turn_alone(ws):
    a = ws.root / "a"
    a.write_bytes(b"original\n")
    ws.call("write_file", "a", "3", content="three\n")
    ws.call("write_file", "a", "4", content="four\n")
    assert ws.undo(["4", "3"]).ok
    turn_control.expire_redo_on_message("s", "local")
    for turns in (["3"], ["4", "3"]):
        refused = _redo(ws, turns=turns)
        assert refused.status_code == 409 and refused.json()["detail"]["code"] == "redo_expired"
    assert a.read_bytes() == b"original\n"


def test_fresh_undo_renews_the_offer_for_an_older_expired_turn(ws):
    ws.call("write_file", "a", "3", content="a3\n")
    ws.call("write_file", "b", "3", content="b3\n")
    ws.call("write_file", "c", "4", content="c4\n")
    ws.call("write_file", "d", "4", content="d4\n")
    assert ws.undo(["4", "3"], paths=["c", "a"]).ok
    turn_control.expire_redo_on_message("s", "local")
    assert _redo(ws, turns=["4", "3"]).json()["detail"]["code"] == "redo_expired"
    assert "redo_expired" in json.loads((turn_undo._directory("s", "3") / "manifest.json").read_text())
    # Undoing the rest of the range saves new records on turn 4 that cover turn 3 too.
    assert ws.undo(["4", "3"], paths=["d", "b"]).ok and _redoable(ws, "3") is True
    assert ws.redo(["4", "3"]).ok and (ws.root / "b").read_bytes() == b"b3\n"
    again = ws.redo(["4", "3"])
    assert again.ok and again.message == "Nothing to redo."
    assert "redo_expired" not in json.loads((turn_undo._directory("s", "3") / "manifest.json").read_text())


def test_undo_works_again_after_redo(ws):
    _three_files(ws)
    assert ws.undo().ok
    assert ws.redo().ok
    result = ws.undo()
    assert result.ok and sorted(result.restored) == ["a", "b", "c"]
    assert (ws.root / "a").read_bytes() == b"one\r\ntwo\r\n" and (ws.root / "b").read_bytes() == b"bee\n"
    assert not (ws.root / "c").exists()


def test_secret_paths_are_never_saved_for_redo(ws):
    ws.call("write_file", ".env", content="TOKEN=hunter2\n")
    ws.call("write_file", "a", content="agent\n")
    result = ws.undo()
    assert result.ok and result.restored == ["a"] and result.not_redoable == []
    missed = turn_undo.save_redo("s", "t", [
        {"name": n, "project": "p", "path": n, "wrote": "x", "saved": "y", "text": "TOKEN=hunter2\n", "marks": []}
        for n in (".env", ".git/config")
    ])
    assert missed == {".env": turn_undo.REDO_SECRET, ".git/config": turn_undo.REDO_SECRET}
    for path in turn_undo._root().rglob("*"):
        assert not path.is_file() or b"hunter2" not in path.read_bytes()


def test_file_over_the_size_limit_is_not_redoable_but_undo_succeeds(ws, monkeypatch):
    a, b = ws.root / "a", ws.root / "b"
    a.write_bytes(b"small\n")
    b.write_bytes(b"x\n")
    ws.call("write_file", "a", content="a long agent body\n")
    ws.call("write_file", "b", content="y\n")
    monkeypatch.setattr(turn_undo, "_MAX_REDO_FILE_BYTES", 8)
    result = ws.undo()
    assert result.ok and sorted(result.restored) == ["a", "b"] and a.read_bytes() == b"small\n"
    assert result.not_redoable == [{"path": "a", "reason": turn_undo.REDO_TOO_LARGE}]
    redone = ws.redo()
    assert redone.ok and redone.restored == ["b"] and b.read_bytes() == b"y\n" and a.read_bytes() == b"small\n"
    assert redone.not_restored == [{"path": "a", "reason": "a can't be redone: the undo could not save its bytes."}]


def test_journal_cap_makes_a_file_not_redoable_but_undo_succeeds(ws, monkeypatch):
    a = ws.root / "a"
    a.write_bytes(b"before\n")
    ws.call("write_file", "a", content="agent " * 40 + "\n")
    used = turn_undo._MAX_BYTES - turn_undo._prune(turn_undo._root())
    monkeypatch.setattr(turn_undo, "_MAX_BYTES", used + 100)
    monkeypatch.setattr(turn_undo, "_REDO_MARGIN", 0)
    result = ws.undo()
    assert result.ok and result.restored == ["a"] and a.read_bytes() == b"before\n"
    assert result.not_redoable == [{"path": "a", "reason": turn_undo.REDO_JOURNAL_FULL}]
    assert turn_undo.list_turns("s")[0]["undone_paths"] == ["a"]


def test_write_failure_during_redo_rolls_back(ws, monkeypatch):
    _three_files(ws)
    assert ws.undo().ok
    undone = {name: (ws.root / name).read_bytes() if (ws.root / name).exists() else None for name in "abc"}
    real = turn_restore._write

    def flaky(plan):
        if plan.display == "b":
            raise OSError("disk full")
        real(plan)

    monkeypatch.setattr(turn_restore, "_write", flaky)
    failed = _redo(ws, turns=["t"])
    assert failed.status_code == 500
    detail = failed.json()["detail"]
    assert detail["code"] == "partial_failure" and detail["reason"] == "Could not restore b: disk full"
    assert detail["restored"] == [] and detail["unknown"] == []
    assert detail["rolled_back"] == ["b", "a"]
    assert {"path": "c", "reason": "c was left as it was."} in detail["not_restored"]
    assert {name: (ws.root / name).read_bytes() if (ws.root / name).exists() else None for name in "abc"} == undone
    # Nothing was redone, so the offer stands and a retry succeeds.
    monkeypatch.setattr(turn_restore, "_write", real)
    assert ws.redo().ok and (ws.root / "c").read_bytes() == b"created\r\n"


@pytest.mark.parametrize("limit", [None, 5])
def test_redo_reports_same_named_files_once_across_single_project_turns(ws, monkeypatch, limit):
    ws.call("write_file", "a.txt", "3", content="first")
    ws.call("write_file", "a.txt", "4", project="q", content="second")
    turns = ["4", "3"]
    if limit is not None:
        monkeypatch.setattr(turn_undo, "_MAX_REDO_FILE_BYTES", limit)
    assert ws.undo(turns).ok

    done = _redo(ws, turns=turns)
    assert done.status_code == 200, done.text
    assert (ws.root / "a.txt").read_bytes() == b"first"
    if limit is None:
        assert sorted(done.json()["restored"]) == ["p/a.txt", "q/a.txt"]
        assert done.json()["not_restored"] == []
        assert (ws.other / "a.txt").read_bytes() == b"second"
    else:
        assert done.json()["restored"] == ["p/a.txt"]
        assert done.json()["not_restored"] == [
            {"path": "q/a.txt", "reason": "q/a.txt can't be redone: the undo could not save its bytes."},
        ]
        assert not (ws.other / "a.txt").exists()


def test_redo_order_follows_the_undos(ws):
    a = ws.root / "a"
    a.write_bytes(b"original\n")
    ws.call("write_file", "a", "3", content="three\n")
    ws.call("write_file", "a", "4", content="four\n")
    assert ws.undo(["4"]).ok and ws.undo(["3"]).ok
    with pytest.raises(ValueError, match="reverse order"):
        ws.redo(["4"])
    assert ws.redo(["3"]).ok and a.read_bytes() == b"three\n"
    assert ws.redo(["4"]).ok and a.read_bytes() == b"four\n"

    assert ws.undo(["4", "3"]).ok and a.read_bytes() == b"original\n"
    with pytest.raises(ValueError, match="undone together"):
        ws.redo(["3"])
    assert _redo(ws, turns=["3"]).json()["detail"]["code"] == "bad_range"
    assert ws.redo(["4", "3"]).ok and a.read_bytes() == b"four\n"


def test_redo_route_guards(ws, monkeypatch, tmp_path):
    _three_files(ws)
    assert ws.undo().ok
    assert _redo(ws, turns=["nope"]).json()["detail"]["code"] == "unknown_turn"
    assert ws.client.post("/api/fs/undo/redo", content=b"[]",
                          headers={"content-type": "application/json"}).status_code == 400
    monkeypatch.setattr("runtime.turn_activity.is_active", lambda session: True)
    busy = _redo(ws, turns=["t"])
    assert busy.status_code == 409 and busy.json()["detail"]["code"] == "turn_running"
    monkeypatch.setattr("runtime.turn_activity.is_active", lambda session: False)
    root = Path(ws.root)
    monkeypatch.setattr(STATE, "graph_config", LangGraphConfig(
        filesystem_code_pane=True, filesystem_projects=[{"name": "p", "path": str(root), "write": False}],
    ), raising=False)
    read_only = _redo(ws, turns=["t"])
    assert read_only.status_code == 403 and read_only.json()["detail"]["code"] == "read_only"
    assert not (root / "c").exists()
