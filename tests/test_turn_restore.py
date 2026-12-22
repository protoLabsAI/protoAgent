"""Per-turn undo restore (tools.turn_restore) over the real agent file tools and journal."""

import json
import os
import stat
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from tools import turn_restore, turn_undo
from tools.code_workspace import revision, save_document
from tools.fs_tools import _registry_from_config, build_fs_tools
from tools.turn_restore import undo
from tools.turn_undo import list_turns

pytestmark = pytest.mark.platform_sensitive


@pytest.fixture(autouse=True)
def _fresh_failure_markers():
    turn_undo._MEMORY.clear()
    yield
    turn_undo._MEMORY.clear()


def _state(turn="t", session="s"):
    return {"session_id": session, "messages": [HumanMessage("make edits", id=turn)]}


@pytest.fixture
def published(monkeypatch):
    """The undo events only: the agent's own tool writes publish source "agent" too."""
    events = []

    def publish(project, paths, *, source, **_):
        if source != "agent":
            events.append((project, sorted(paths), source))
        return True

    monkeypatch.setattr("graph.fs_changes.publish_fs_changed", publish)
    return events


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setattr("graph.plugins.host.HOST.config", None)
    root = tmp_path.resolve() / "project"
    root.mkdir()
    config = SimpleNamespace(
        filesystem_enabled=True, filesystem_allow_run=True, filesystem_run_requires_approval=False,
        filesystem_projects=[{"name": "p", "path": str(root), "write": True}],
    )
    tools = {tool.name: tool for tool in build_fs_tools(config)}

    def call(tool, path, turn="t", **args):
        return tools[tool].invoke({"project": "p", "path": path, "state": _state(turn), **args})

    def run(turns=("t",), paths=None):
        return undo("s", list(turns), paths, registry=_registry_from_config(config))

    return SimpleNamespace(root=root, call=call, undo=run)


def _save(ws, name, text, seen):
    target = ws.root / name
    save_document(ws.root, target, text, revision(target, seen))


def test_one_turn_restores_bytes_mode_and_removes_created_file(ws, published):
    a, b = ws.root / "a", ws.root / "b"
    a.write_bytes("line one\r\nline two\r\n".encode())
    b.write_bytes(b"bee\n")
    if os.name == "posix":
        a.chmod(0o751)
    ws.call("write_file", "a", content="rewritten\r\n")
    ws.call("edit_file", "b", old="bee", new="wasp")
    ws.call("write_file", "c", content="new file")
    result = ws.undo()
    assert result.ok and sorted(result.restored) == ["a", "b", "c"] and not result.incomplete
    assert a.read_bytes() == b"line one\r\nline two\r\n" and b.read_bytes() == b"bee\n"
    assert not (ws.root / "c").exists()
    if os.name == "posix":
        assert stat.S_IMODE(a.stat().st_mode) == 0o751
    assert published == [("p", ["a", "b", "c"], "undo")]
    assert sorted(list_turns("s")[0]["undone_paths"]) == ["a", "b", "c"]

    again = ws.undo()
    assert again.ok and not again.restored and sorted(again.already_undone) == ["a", "b", "c"]
    assert "Already undone" in again.message and len(published) == 1


def test_undo_to_here_chains_turns(ws, published):
    a = ws.root / "a"
    a.write_bytes(b"original\n")
    ws.call("write_file", "a", "3", content="turn three\n")
    ws.call("write_file", "a", "4", content="turn four\n")
    with pytest.raises(ValueError, match="newer turn"):
        ws.undo(["3"])
    with pytest.raises(ValueError, match="contiguous"):
        ws.undo(["3", "4"])
    result = ws.undo(["4", "3"])
    assert result.ok and result.restored == ["a"] and a.read_bytes() == b"original\n"


def test_save_between_turns_is_a_conflict(ws, published):
    a = ws.root / "a"
    a.write_bytes(b"original\n")
    ws.call("write_file", "a", "3", content="turn three\n")
    _save(ws, "a", "saved in between\n", "turn three\n")
    ws.call("write_file", "a", "4", content="turn four\n")
    result = ws.undo(["4", "3"])
    assert not result.ok and not result.restored
    assert result.conflicts == [{"path": "a", "reason": "a changed after the turn."}]
    assert a.read_bytes() == b"turn four\n" and not published
    # The newest turn alone is still consistent.
    assert ws.undo(["4"]).ok and a.read_bytes() == b"saved in between\n"


def test_changed_during_turn_conflict_never_names_a_writer(ws, published):
    a = ws.root / "a"
    a.write_bytes(b"original\n")
    ws.call("write_file", "a", content="agent\n")
    _save(ws, "a", "someone\n", "agent\n")
    ws.call("write_file", "a", content="agent again\n")
    result = ws.undo()
    conflict, = result.conflicts
    assert conflict["reason"] == "a changed during the turn."
    assert "operator" not in conflict["reason"].lower() and "you" not in conflict["reason"].lower()
    assert a.read_bytes() == b"agent again\n" and not published


def test_change_after_turn_conflicts_and_paths_restore_a_subset(ws, published):
    a, b = ws.root / "a", ws.root / "b"
    a.write_bytes(b"a before\n")
    b.write_bytes(b"b before\n")
    ws.call("write_file", "a", content="a agent\n")
    ws.call("write_file", "b", content="b agent\n")
    _save(ws, "a", "a later\n", "a agent\n")

    everything = ws.undo()
    assert everything.conflicts == [{"path": "a", "reason": "a changed after the turn."}]
    assert not everything.restored and b.read_bytes() == b"b agent\n" and not published

    only_b = ws.undo(paths=["b"])
    assert only_b.ok and only_b.restored == ["b"] and b.read_bytes() == b"b before\n"
    assert only_b.not_restored == [{"path": "a", "reason": "a changed after the turn."}]
    assert a.read_bytes() == b"a later\n"
    assert list_turns("s")[0]["undone_paths"] == ["b"]
    assert published == [("p", ["b"], "undo")]

    blocked = ws.undo(paths=["a"])
    assert blocked.conflicts and a.read_bytes() == b"a later\n"


def _three(ws):
    for name in "abc":
        (ws.root / name).write_bytes(f"{name} before\n".encode())
        ws.call("write_file", name, content=f"{name} agent\n")


def test_write_failure_rolls_back_earlier_files(ws, monkeypatch, published):
    _three(ws)
    real = turn_restore._write_text_verbatim
    calls = []

    def flaky(path, text, **kwargs):
        calls.append(text)
        if len(calls) == 2:
            raise OSError("disk full")
        return real(path, text, **kwargs)

    monkeypatch.setattr(turn_restore, "_write_text_verbatim", flaky)
    result = ws.undo()
    assert not result.ok and "Could not restore b" in result.error
    assert result.restored == [] and sorted(result.rolled_back) == ["a", "b"] and not result.unknown
    assert {row["path"] for row in result.not_restored} == {"c"}
    for name in "abc":
        assert (ws.root / name).read_bytes() == f"{name} agent\n".encode()
    assert not list_turns("s")[0]["undone_paths"]


def test_failed_rollback_is_reported_per_file(ws, monkeypatch, published):
    _three(ws)
    real = turn_restore._write_text_verbatim
    calls = []

    def flaky(path, text, **kwargs):
        calls.append(text)
        if len(calls) == 2:
            raise OSError("disk full")
        if len(calls) == 3:  # rolling back a: leaves something unexpected
            real(path, "half written", **kwargs)
            raise OSError("disk gone")
        return real(path, text, **kwargs)

    monkeypatch.setattr(turn_restore, "_write_text_verbatim", flaky)
    result = ws.undo()
    assert not result.ok and result.restored == []
    assert result.rolled_back == ["b"] and result.unknown == ["a"]

    calls.clear()
    (ws.root / "a").write_bytes(b"a agent\n")

    def stuck(path, text, **kwargs):
        calls.append(text)
        if len(calls) >= 2:
            raise OSError("disk full")
        return real(path, text, **kwargs)

    monkeypatch.setattr(turn_restore, "_write_text_verbatim", stuck)
    result = ws.undo()
    # The rollback of a failed atomically, so a really is restored; never reported as success.
    assert not result.ok and result.restored == ["a"] and result.rolled_back == ["b"]
    assert (ws.root / "a").read_bytes() == b"a before\n"
    assert list_turns("s")[0]["undone_paths"] == ["a"]


@pytest.mark.asyncio
async def test_unrecorded_writer_makes_the_undo_incomplete(ws, published):
    (ws.root / "a").write_bytes(b"before\n")
    ws.call("write_file", "a", content="after\n")
    turn_undo.note_unrecorded(_state(), "run_command", "p")
    result = ws.undo()
    assert result.ok and result.restored == ["a"] and result.incomplete
    assert result.incomplete_reasons == [turn_undo._REASONS["run_command"]]


def test_deleted_file_is_recreated_or_conflicts(ws, monkeypatch, published):
    monkeypatch.setattr("langgraph.types.interrupt", lambda _: True)
    old = ws.root / "old"
    old.write_bytes(b"keep me\r\n")
    ws.call("delete_file", "old")
    assert not old.exists()
    old.write_bytes(b"someone else\n")
    result = ws.undo()
    assert result.conflicts == [{"path": "old", "reason": "old changed after the turn."}]
    assert old.read_bytes() == b"someone else\n"
    old.unlink()
    result = ws.undo()
    assert result.ok and result.restored == ["old"] and old.read_bytes() == b"keep me\r\n"


@pytest.mark.parametrize("forged", [".git/config", ".env"])
def test_tampered_manifest_cannot_write_protected_paths(ws, forged, published):
    (ws.root / "a").write_bytes(b"before\n")
    ws.call("write_file", "a", content="after\n")
    (ws.root / ".git").mkdir()
    protected = ws.root / forged
    protected.write_bytes(b"precious")
    directory = turn_undo._directory("s", "t")
    manifest = json.loads((directory / "manifest.json").read_text())
    entry = manifest["files"].pop(turn_undo._safe("p\0a"))
    entry["path"] = forged
    entry["last_revision"] = revision(protected, "precious")
    manifest["files"][turn_undo._safe("p\0" + forged)] = entry
    (directory / "manifest.json").write_text(json.dumps(manifest))
    (directory / turn_undo._safe("p\0a")).rename(directory / turn_undo._safe("p\0" + forged))
    result = ws.undo()
    conflict, = result.conflicts
    assert "secret-like path or Git metadata" in conflict["reason"]
    assert protected.read_bytes() == b"precious" and not result.restored and not published
