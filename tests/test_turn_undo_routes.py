"""``GET/POST /api/fs/undo`` — per-turn undo of agent edits over the operator API (ADR 0112).

Real agent file tools write real temp files into the real journal; the routes list and
restore them through a real FastAPI app.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage

from graph.config import LangGraphConfig
from operator_api.browse_routes import register_browse_routes
from runtime.state import STATE
from tools import turn_undo
from tools.code_workspace import revision, save_document
from tools.fs_tools import build_fs_tools

pytestmark = pytest.mark.platform_sensitive


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    from graph.plugins.host import HOST

    monkeypatch.setattr(HOST, "config", None)
    monkeypatch.setattr("graph.fs_changes.publish_fs_changed", lambda *a, **k: True)
    turn_undo._MEMORY.clear()
    yield
    turn_undo._MEMORY.clear()


def _cfg(root: Path, *, write: bool = True, pane: bool = True) -> LangGraphConfig:
    return LangGraphConfig(
        filesystem_code_pane=pane,
        filesystem_allow_run=True,
        filesystem_run_requires_approval=False,
        filesystem_projects=[{"name": "p", "path": str(root), "write": write}],
    )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path.resolve() / "project"
    path.mkdir()
    return path


@pytest.fixture
def ws(monkeypatch, root):
    cfg = _cfg(root)
    monkeypatch.setattr(STATE, "graph_config", cfg, raising=False)
    tools = {tool.name: tool for tool in build_fs_tools(cfg)}

    def call(tool, path, turn="t", **args):
        state = {"session_id": "s", "messages": [HumanMessage("edit", id=turn)]}
        return tools[tool].invoke({"project": "p", "path": path, "state": state, **args})

    app = FastAPI()
    register_browse_routes(app)
    client = TestClient(app)
    client.call = call
    return client


def _undo(client, **body):
    return client.post("/api/fs/undo", json={"session": "s", **body})


def test_list_has_no_content_and_post_restores(ws, root):
    a = root / "a.txt"
    a.write_bytes(b"secret original body\n")
    ws.call("write_file", "a.txt", content="agent text\n")

    listed = ws.get("/api/fs/undo", params={"session": "s"})
    assert listed.status_code == 200
    row, = listed.json()["turns"]
    assert set(row) == {
        "turn", "at", "project", "paths", "not_undoable", "changed_during_turn", "unrecorded", "undone_paths",
    }
    assert (row["turn"], row["project"], row["paths"], row["undone_paths"]) == ("t", "p", ["a.txt"], [])
    assert "secret original body" not in listed.text and "agent text" not in listed.text

    done = _undo(ws, turns=["t"])
    assert done.status_code == 200, done.text
    body = done.json()
    assert body["restored"] == ["a.txt"] and body["incomplete"] is False and body["incomplete_reasons"] == []
    assert a.read_bytes() == b"secret original body\n"
    assert ws.get("/api/fs/undo", params={"session": "s"}).json()["turns"][0]["undone_paths"] == ["a.txt"]


def test_two_contiguous_turns_restore_oldest_prior_and_gaps_are_400(ws, root):
    a = root / "a"
    a.write_bytes(b"original\n")
    ws.call("write_file", "a", "1", content="one\n")
    ws.call("write_file", "a", "2", content="two\n")
    ws.call("write_file", "a", "3", content="three\n")

    skip = _undo(ws, turns=["3", "1"])
    assert skip.status_code == 400 and skip.json()["detail"]["code"] == "bad_range"
    assert a.read_bytes() == b"three\n"

    ok = _undo(ws, turns=["3", "2"])
    assert ok.status_code == 200 and ok.json()["restored"] == ["a"]
    assert a.read_bytes() == b"one\n"


def test_later_change_is_409_and_writes_nothing(ws, root):
    a, b = root / "a", root / "b"
    a.write_bytes(b"a before\n")
    b.write_bytes(b"b before\n")
    ws.call("write_file", "a", content="a agent\n")
    ws.call("write_file", "b", content="b agent\n")
    save_document(root, a, "a later\n", revision(a, "a agent\n"))

    r = _undo(ws, turns=["t"])
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["conflicts"] == [{"path": "a", "reason": "a changed after the turn."}]
    assert "operator" not in r.text.lower()
    assert a.read_bytes() == b"a later\n" and b.read_bytes() == b"b agent\n"

    subset = _undo(ws, turns=["t"], paths=["b"])
    assert subset.status_code == 200
    body = subset.json()
    assert body["restored"] == ["b"] and [row["path"] for row in body["not_restored"]] == ["a"]
    assert b.read_bytes() == b"b before\n" and a.read_bytes() == b"a later\n"


def test_unknown_turn_is_404(ws, root):
    ws.call("write_file", "a", content="x\n")
    r = _undo(ws, turns=["nope"])
    assert r.status_code == 404 and r.json()["detail"]["code"] == "unknown_turn"
    assert (root / "a").read_text() == "x\n"


def test_read_only_project_is_403_with_nothing_written(ws, root, monkeypatch):
    a = root / "a"
    a.write_bytes(b"before\n")
    ws.call("write_file", "a", content="agent\n")
    monkeypatch.setattr(STATE, "graph_config", _cfg(root, write=False), raising=False)

    r = _undo(ws, turns=["t"])
    assert r.status_code == 403 and r.json()["detail"]["code"] == "read_only"
    assert a.read_bytes() == b"agent\n"
    assert ws.get("/api/fs/undo", params={"session": "s"}).json()["turns"][0]["undone_paths"] == []


def test_run_command_turn_is_incomplete_with_reason(ws, root):
    ws.call("write_file", "a", content="agent\n")
    turn_undo.note_unrecorded({"session_id": "s", "messages": [HumanMessage("edit", id="t")]}, "run_command", "p")

    row, = ws.get("/api/fs/undo", params={"session": "s"}).json()["turns"]
    assert [w["tool"] for w in row["unrecorded"]] == ["run_command"]
    body = _undo(ws, turns=["t"]).json()
    assert body["restored"] == ["a"] and body["incomplete"] is True
    assert body["incomplete_reasons"] == [turn_undo._REASONS["run_command"]]


@pytest.mark.parametrize("payload", [
    {"session": "s"},
    {"session": "", "turns": ["t"]},
    {"session": "s", "turns": "t"},
    {"session": "s", "turns": []},
    {"session": "s", "turns": ["t"], "paths": "a"},
    {"session": "s", "turns": ["t", "t"]},
    ["not", "an", "object"],
])
def test_malformed_body_is_400(ws, payload):
    r = ws.post("/api/fs/undo", json=payload)
    assert r.status_code == 400 and r.json()["detail"]["code"] in {"bad_request", "bad_range"}


def test_partial_failure_reports_per_file_state(ws, root, monkeypatch):
    a, b = root / "a", root / "b"
    a.write_bytes(b"a before\n")
    b.write_bytes(b"b before\n")
    ws.call("write_file", "a", content="a agent\n")
    ws.call("write_file", "b", content="b agent\n")
    from tools import turn_restore

    real = turn_restore._write

    def flaky(plan):
        if plan.rel == "b":
            raise OSError("disk full")
        real(plan)

    monkeypatch.setattr(turn_restore, "_write", flaky)
    r = _undo(ws, turns=["t"])
    assert r.status_code == 500
    detail = r.json()["detail"]
    assert detail["code"] == "partial_failure" and detail["restored"] == []
    assert sorted(detail["rolled_back"]) == ["a", "b"] and detail["unknown"] == []
    assert a.read_bytes() == b"a agent\n" and b.read_bytes() == b"b agent\n"


def test_both_routes_404_when_code_pane_is_off(ws, root, monkeypatch):
    ws.call("write_file", "a", content="agent\n")
    monkeypatch.setattr(STATE, "graph_config", _cfg(root, pane=False), raising=False)
    got = ws.get("/api/fs/undo", params={"session": "s"})
    posted = _undo(ws, turns=["t"])
    assert got.status_code == posted.status_code == 404
    assert got.json()["detail"]["code"] == posted.json()["detail"]["code"] == "disabled"
    assert (root / "a").read_text() == "agent\n"


def _two_projects(monkeypatch, root: Path, other: Path, *, q_write: bool):
    cfg = LangGraphConfig(
        filesystem_code_pane=True,
        filesystem_projects=[
            {"name": "p", "path": str(root), "write": True},
            {"name": "q", "path": str(other), "write": True},
        ],
    )
    monkeypatch.setattr(STATE, "graph_config", cfg, raising=False)
    tools = {tool.name: tool for tool in build_fs_tools(cfg)}

    def call(project, path, turn, content):
        state = {"session_id": "s", "messages": [HumanMessage("edit", id=turn)]}
        tools["write_file"].invoke({"project": project, "path": path, "state": state, "content": content})

    def lock_q():
        frozen = LangGraphConfig(
            filesystem_code_pane=True,
            filesystem_projects=[
                {"name": "p", "path": str(root), "write": True},
                {"name": "q", "path": str(other), "write": q_write},
            ],
        )
        monkeypatch.setattr(STATE, "graph_config", frozen, raising=False)

    return call, lock_q


def test_read_only_check_follows_the_paths_selection(ws, root, tmp_path, monkeypatch):
    other = tmp_path.resolve() / "other"
    other.mkdir()
    (root / "a").write_bytes(b"a before\n")
    (other / "b").write_bytes(b"b before\n")
    call, lock_q = _two_projects(monkeypatch, root, other, q_write=False)
    call("p", "a", "t", "a agent\n")
    call("q", "b", "t", "b agent\n")
    lock_q()

    whole = _undo(ws, turns=["t"])
    assert whole.status_code == 403 and whole.json()["detail"]["code"] == "read_only"
    assert (root / "a").read_bytes() == b"a agent\n" and (other / "b").read_bytes() == b"b agent\n"

    only_p = _undo(ws, turns=["t"], paths=["p/a"])
    assert only_p.status_code == 200, only_p.text
    assert only_p.json()["restored"] == ["p/a"]
    assert (root / "a").read_bytes() == b"a before\n" and (other / "b").read_bytes() == b"b agent\n"


def test_non_contiguous_range_is_400_even_when_read_only(ws, root, tmp_path, monkeypatch):
    other = tmp_path.resolve() / "other"
    other.mkdir()
    call, lock_q = _two_projects(monkeypatch, root, other, q_write=False)
    call("q", "b", "1", "one\n")
    call("q", "b", "2", "two\n")
    call("q", "b", "3", "three\n")
    lock_q()

    r = _undo(ws, turns=["3", "1"])
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_range"
    assert (other / "b").read_bytes() == b"three\n"


def test_corrupt_snapshot_is_404(ws, root):
    from tools.fs_view import MAX_RESPONSE_BYTES

    (root / "a").write_bytes(b"before\n")
    ws.call("write_file", "a", content="agent\n")
    snapshot = turn_undo._directory("s", "t") / turn_undo._safe("p\0a")
    assert snapshot.is_file()
    snapshot.write_bytes(b"x" * (MAX_RESPONSE_BYTES + 1))

    r = _undo(ws, turns=["t"])
    assert r.status_code == 404 and r.json()["detail"]["code"] == "unknown_turn"
    assert (root / "a").read_bytes() == b"agent\n"
