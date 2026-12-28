"""``GET/POST /api/fs/undo`` (ADR 0112): real file tools journal real files; a real app lists and restores them."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage

from graph.config import LangGraphConfig
from operator_api.browse_routes import register_browse_routes
from runtime.state import STATE
from tools import turn_restore, turn_undo
from tools.code_workspace import revision, save_document
from tools.fs_tools import build_fs_tools, live_project_registry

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
    assert set(row) == {"turn", "task", "at", "project", "paths", "not_undoable", "changed_during_turn",
                        "captured_during_command", "unrecorded", "undone_paths", "redoable", "preview"}
    assert row["task"] is None and row["preview"] is False
    assert row["captured_during_command"] == []
    assert (row["turn"], row["project"], row["paths"], row["undone_paths"]) == ("t", "p", ["a.txt"], [])
    assert "secret original body" not in listed.text and "agent text" not in listed.text

    missing = _undo(ws, turns=["nope"])
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "unknown_turn"
    assert a.read_bytes() == b"agent text\n"
    done = _undo(ws, turns=["t"])
    assert done.status_code == 200, done.text
    body = done.json()
    assert body["captured_during_command"] == []
    assert body["restored"] == ["a.txt"] and body["incomplete"] is False and body["incomplete_reasons"] == []
    assert a.read_bytes() == b"secret original body\n"
    assert ws.get("/api/fs/undo", params={"session": "s"}).json()["turns"][0]["undone_paths"] == ["a.txt"]


def test_list_shows_all_command_captures_and_undo_reports_only_pending_selection(ws, root):
    ws.call("write_file", "direct", content="agent\n")
    changes = {}
    for name in ("a", "b"):
        target = root / name
        target.write_bytes(b"generated\n")
        changes[name] = {"prior_revision": turn_undo._ABSENT, "last_revision": revision(target, "generated\n")}
    turn_undo.record_command(("s", "t"), live_project_registry(STATE.graph_config), "p", changes, [])

    row, = ws.get("/api/fs/undo", params={"session": "s"}).json()["turns"]
    assert sorted(row["captured_during_command"]) == ["a", "b"]
    subset = _undo(ws, turns=["t"], paths=["b"]).json()
    assert subset["captured_during_command"] == ["b"]
    remaining = _undo(ws, turns=["t"]).json()
    assert remaining["captured_during_command"] == ["a"]
    assert remaining["already_undone"] == ["b"]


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
    assert r.json()["detail"]["conflicts"] == [{"path": "a", "reason": "a changed after the turn."}]
    assert "operator" not in r.text.lower()
    assert a.read_bytes() == b"a later\n" and b.read_bytes() == b"b agent\n"

    subset = _undo(ws, turns=["t"], paths=["b"])
    assert subset.status_code == 200
    body = subset.json()
    assert body["restored"] == ["b"] and [row["path"] for row in body["not_restored"]] == ["a"]
    assert b.read_bytes() == b"b before\n" and a.read_bytes() == b"a later\n"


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
    {"session": "s"}, {"session": "", "turns": ["t"]}, {"session": "s", "turns": "t"}, {"session": "s", "turns": []},
    {"session": "s", "turns": ["t"], "paths": "a"}, {"session": "s", "turns": ["t", "t"]}, ["not", "an", "object"],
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
    real = turn_restore._write

    def flaky(plan):
        if plan.rel == "b":
            raise OSError("disk full")
        real(plan)

    monkeypatch.setattr(turn_restore, "_write", flaky)
    r = _undo(ws, turns=["t"])
    detail = r.json()["detail"]
    assert r.status_code == 500 and detail["code"] == "partial_failure" and detail["restored"] == []
    assert sorted(detail["rolled_back"]) == ["a", "b"] and detail["unknown"] == []
    assert a.read_bytes() == b"a agent\n" and b.read_bytes() == b"b agent\n"


def test_undo_list_undo_and_redo_work_with_the_code_pane_off(ws, root, monkeypatch):
    """#6070: per-turn undo needs only the filesystem tools, not ``filesystem.code_pane``."""
    a = root / "a"
    a.write_bytes(b"original\n")
    ws.call("write_file", "a", content="agent\n")
    monkeypatch.setattr(STATE, "graph_config", _cfg(root, pane=False), raising=False)

    listed = ws.get("/api/fs/undo", params={"session": "s"})
    assert listed.status_code == 200, listed.text
    assert [(r["turn"], r["paths"]) for r in listed.json()["turns"]] == [("t", ["a"])]
    done = _undo(ws, turns=["t"])
    assert done.status_code == 200, done.text
    assert done.json()["restored"] == ["a"]
    assert a.read_bytes() == b"original\n"
    redone = ws.post("/api/fs/undo/redo", json={"session": "s", "turns": ["t"]})
    assert redone.status_code == 200, redone.text
    assert redone.json()["restored"] == ["a"]
    assert a.read_bytes() == b"agent\n"


def test_code_pane_routes_still_404_with_the_pane_off(ws, root, monkeypatch):
    ws.call("write_file", "a", content="agent\n")
    monkeypatch.setattr(STATE, "graph_config", _cfg(root, pane=False), raising=False)
    params = {"session": "s", "turn": "t"}
    for r in (
        ws.get("/api/fs/undo/preview", params=params),
        ws.get("/api/fs/undo/variants", params=params),
        ws.post("/api/fs/undo/variants", json=params),
    ):
        assert r.status_code == 404 and r.json()["detail"]["code"] == "disabled", r.text


def test_undo_routes_404_when_the_filesystem_tools_are_off(ws, root, monkeypatch):
    ws.call("write_file", "a", content="agent\n")
    cfg = _cfg(root)
    cfg.filesystem_enabled = False
    monkeypatch.setattr(STATE, "graph_config", cfg, raising=False)
    got = ws.get("/api/fs/undo", params={"session": "s"})
    posted = _undo(ws, turns=["t"])
    redo = ws.post("/api/fs/undo/redo", json={"session": "s", "turns": ["t"]})
    assert got.status_code == posted.status_code == redo.status_code == 404
    assert {r.json()["detail"]["code"] for r in (got, posted, redo)} == {"disabled"}
    assert (root / "a").read_text() == "agent\n"


def _two_projects(monkeypatch, root: Path, tmp_path: Path):
    """Projects p (root) and q (``other``); returns (other, write_file call, make-q-read-only)."""
    other = tmp_path.resolve() / "other"
    other.mkdir()

    def configure(q_write: bool) -> LangGraphConfig:
        cfg = LangGraphConfig(filesystem_code_pane=True, filesystem_projects=[
            {"name": "p", "path": str(root), "write": True}, {"name": "q", "path": str(other), "write": q_write},
        ])
        monkeypatch.setattr(STATE, "graph_config", cfg, raising=False)
        return cfg

    write = {tool.name: tool for tool in build_fs_tools(configure(True))}["write_file"]

    def call(project, path, turn, content):
        state = {"session_id": "s", "messages": [HumanMessage("edit", id=turn)]}
        write.invoke({"project": project, "path": path, "state": state, "content": content})

    return other, call, lambda: configure(False)


def test_read_only_check_follows_the_paths_selection(ws, root, tmp_path, monkeypatch):
    other, call, lock_q = _two_projects(monkeypatch, root, tmp_path)
    (root / "a").write_bytes(b"a before\n")
    (other / "b").write_bytes(b"b before\n")
    call("p", "a", "t", "a agent\n")
    call("q", "b", "t", "b agent\n")
    lock_q()

    whole = _undo(ws, turns=["t"])
    assert whole.status_code == 403 and whole.json()["detail"]["code"] == "read_only"
    assert (root / "a").read_bytes() == b"a agent\n" and (other / "b").read_bytes() == b"b agent\n"

    only_p = _undo(ws, turns=["t"], paths=["p/a"])
    assert only_p.status_code == 200 and only_p.json()["restored"] == ["p/a"], only_p.text
    assert (root / "a").read_bytes() == b"a before\n" and (other / "b").read_bytes() == b"b agent\n"


def test_non_contiguous_range_is_400_even_when_read_only(ws, root, tmp_path, monkeypatch):
    other, call, lock_q = _two_projects(monkeypatch, root, tmp_path)
    for turn, text in (("1", "one\n"), ("2", "two\n"), ("3", "three\n")):
        call("q", "b", turn, text)
    lock_q()

    r = _undo(ws, turns=["3", "1"])
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_range"
    assert (other / "b").read_bytes() == b"three\n"


def test_corrupt_snapshot_is_404(ws, root):
    from tools.fs_view import MAX_RESPONSE_BYTES

    (root / "a").write_bytes(b"before\n")
    ws.call("write_file", "a", content="agent\n")
    (turn_undo._directory("s", "t") / turn_undo._safe("p\0a")).write_bytes(b"x" * (MAX_RESPONSE_BYTES + 1))

    r = _undo(ws, turns=["t"])
    assert r.status_code == 404 and r.json()["detail"]["code"] == "unknown_turn"
    assert (root / "a").read_bytes() == b"agent\n"


def test_undo_is_refused_while_a_turn_runs_in_that_session(ws, root):
    from runtime import turn_activity

    a = root / "a"
    a.write_bytes(b"before\n")
    ws.call("write_file", "a", content="agent\n")
    assert turn_activity.begin("s")
    try:
        busy = _undo(ws, turns=["t"])
        msg = "Engineer is still working in this session. Undo when the turn ends."
        assert busy.status_code == 409 and busy.json()["detail"] == {"code": "turn_running", "error": msg, "reason": msg}
        assert a.read_bytes() == b"agent\n"
        assert ws.get("/api/fs/undo", params={"session": "s"}).json()["turns"][0]["undone_paths"] == []  # GET ok
    finally:
        turn_activity.end("s")

    turn_activity.begin("other")  # that turn ended; a turn in another session does not block
    try:
        done = _undo(ws, turns=["t"])
    finally:
        turn_activity.end("other")
    assert done.status_code == 200 and done.json()["restored"] == ["a"]
    assert a.read_bytes() == b"before\n"


def test_a_turn_starting_mid_request_is_refused_before_the_write(ws, root, monkeypatch):
    from runtime import turn_activity

    a = root / "a"
    a.write_bytes(b"before\n")
    ws.call("write_file", "a", content="agent\n")
    real = turn_restore.read_only_projects

    def start_turn(*args, **kwargs):
        turn_activity.begin("s")
        return real(*args, **kwargs)

    monkeypatch.setattr(turn_restore, "read_only_projects", start_turn)
    try:
        r = _undo(ws, turns=["t"])
    finally:
        turn_activity.end("s")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "turn_running"
    assert a.read_bytes() == b"agent\n"


def test_preview_route_returns_the_pair_as_data_urls_and_nulls_without_one(ws, root, monkeypatch):
    ws.call("write_file", "a", content="agent\n")
    # No Preview was running during the turn: nothing to show, and that is not an error.
    missing = ws.get("/api/fs/undo/preview", params={"session": "s", "turn": "t"})
    assert missing.status_code == 200 and missing.json() == {"before": None, "after": None}
    unknown = ws.get("/api/fs/undo/preview", params={"session": "s", "turn": "nope"})
    assert unknown.status_code == 200 and unknown.json() == {"before": None, "after": None}
    assert ws.get("/api/fs/undo/preview", params={"session": "s"}).status_code == 400

    seen = []

    def pair(key, project, registry):
        seen.append((key, project))
        return {"before": "QkVG", "after": None, "path": "a"}

    monkeypatch.setattr(turn_undo, "preview_for_turn", pair)
    got = ws.get("/api/fs/undo/preview", params={"session": "s", "turn": "t"})
    assert got.status_code == 200
    assert got.json() == {"before": "data:image/jpeg;base64,QkVG", "after": None}
    assert seen == [(("s", "t"), "p")]
    monkeypatch.setattr(STATE, "graph_config", _cfg(root, pane=False), raising=False)
    assert ws.get("/api/fs/undo/preview", params={"session": "s", "turn": "t"}).json()["detail"]["code"] == "disabled"


def test_list_names_the_a2a_task_each_turn_belongs_to(ws, root):
    """The chat pairs a journal turn with its transcript turn by this id only (§4.6)."""
    from graph.middleware.request_context import request_metadata_scope

    with request_metadata_scope({"a2a.task_id": "task-1"}):
        ws.call("write_file", "a", turn="m1", content="one\n")
    with request_metadata_scope({"a2a.task_id": "task-2"}):
        # A no-op edit (its `old` string is not in the file) journals nothing for task-2.
        out = ws.call("edit_file", "a", turn="m2", old="missing", new="x")
        assert "not found" in str(out).lower() or "error" in str(out).lower()
    with request_metadata_scope({"a2a.task_id": "task-3"}):
        ws.call("write_file", "b", turn="m3", content="three\n")
    # No request metadata (a turn journaled before task ids were recorded): no task.
    ws.call("write_file", "c", turn="m4", content="four\n")

    rows = ws.get("/api/fs/undo", params={"session": "s"}).json()["turns"]
    assert {r["turn"]: r["task"] for r in rows} == {"m1": "task-1", "m3": "task-3", "m4": None}
    # A later write in the same journal turn keeps the task that started it.
    with request_metadata_scope({"a2a.task_id": "other"}):
        ws.call("write_file", "b", turn="m3", content="again\n")
    rows = ws.get("/api/fs/undo", params={"session": "s"}).json()["turns"]
    assert {r["turn"]: r["task"] for r in rows}["m3"] == "task-3"


def test_list_says_whether_a_turn_has_a_preview_pair(ws, root, monkeypatch):
    monkeypatch.setattr(turn_undo, "_preview_before", lambda project, path, state: ("binding", "QkVG"))
    ws.call("write_file", "a", turn="shot", content="agent\n")
    monkeypatch.setattr(turn_undo, "_preview_before", lambda project, path, state: None)
    ws.call("write_file", "b", turn="plain", content="agent\n")
    rows = {r["turn"]: r for r in ws.get("/api/fs/undo", params={"session": "s"}).json()["turns"]}
    assert (rows["shot"]["preview"], rows["plain"]["preview"]) == (True, False)
    pair = ws.get("/api/fs/undo/preview", params={"session": "s", "turn": "shot"}).json()
    assert pair == {"before": "data:image/jpeg;base64,QkVG", "after": None}
    # An undone turn's pair is no longer offered.
    assert _undo(ws, turns=["plain"]).status_code == 200
    assert _undo(ws, turns=["shot"]).status_code == 200
    rows = {r["turn"]: r for r in ws.get("/api/fs/undo", params={"session": "s"}).json()["turns"]}
    assert rows["shot"]["preview"] is False
