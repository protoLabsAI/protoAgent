"""Permission changes through the command and agent journals and real restores."""

import json
import os
import stat
from collections import OrderedDict
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from tools import fs_tools, turn_capture, turn_restore, turn_undo

pytestmark = pytest.mark.platform_sensitive
posix = pytest.mark.skipif(os.name == "nt", reason="Needs POSIX file modes")


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setattr("graph.plugins.host.HOST.config", None)
    root = tmp_path.resolve() / "project"
    root.mkdir()
    config = SimpleNamespace(
        filesystem_enabled=True, filesystem_allow_run=True, filesystem_run_requires_approval=False,
        filesystem_projects=[{"name": "p", "path": str(root), "write": True}],
    )
    registry = fs_tools._registry_from_config(config)
    tools = {tool.name: tool for tool in fs_tools.build_fs_tools(config)}
    monkeypatch.setattr(turn_undo, "_MEMORY", {})
    monkeypatch.setattr(turn_capture, "_indexes", OrderedDict())
    state = {"session_id": "s", "messages": [HumanMessage("edit", id="t")]}

    def run(command):
        return tools["run_command"].ainvoke({"project": "p", "command": command, "state": state})

    return SimpleNamespace(
        root=root, run=run, registry=registry, state=state,
        undo=lambda: turn_restore.undo("s", ["t"], registry=registry),
        redo=lambda: turn_restore.redo("s", ["t"], registry=registry),
    )


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


@posix
async def test_command_chmod_only_round_trips(ws):
    path = ws.root / "bom.txt"
    path.write_bytes(b"same\r\n")
    path.chmod(0o644)
    await ws.run("chmod 755 bom.txt")
    assert _mode(path) == 0o755
    undone = ws.undo()
    assert undone.ok and not undone.incomplete and undone.restored == ["bom.txt"]
    assert _mode(path) == 0o644
    redone = ws.redo()
    assert redone.ok and not redone.incomplete and redone.restored == ["bom.txt"]
    assert _mode(path) == 0o755 and path.read_bytes() == b"same\r\n"


def _agent_edit(ws, name):
    path = ws.root / name
    path.write_bytes(b"before\r\n")
    path.chmod(0o600)
    with turn_undo.record_write(ws.state, ws.registry, "p", name, path, "after"):
        path.write_bytes(b"after")
        path.chmod(0o755)
    return path


@posix
def test_agent_edit_restores_bytes_and_mode(ws):
    path = _agent_edit(ws, "a")
    assert ws.undo().ok
    assert (path.read_bytes(), _mode(path)) == (b"before\r\n", 0o600)
    assert ws.redo().ok
    assert (path.read_bytes(), _mode(path)) == (b"after", 0o755)


@posix
@pytest.mark.parametrize("redo", [False, True])
def test_later_chmod_blocks_every_write(ws, redo):
    a, b = (_agent_edit(ws, name) for name in "ab")
    if redo:
        assert ws.undo().ok
    b.chmod(0o700)
    before = [(p.read_bytes(), _mode(p)) for p in (a, b)]
    result = ws.redo() if redo else ws.undo()
    since = "undo" if redo else "turn"
    assert result.conflicts == [{"path": "b", "reason": f"b changed after the {since}."}]
    assert not result.restored and [(p.read_bytes(), _mode(p)) for p in (a, b)] == before


@posix
async def test_creation_and_deletion_preserve_the_recreated_file_mode(ws):
    old, new = ws.root / "old", ws.root / "new"
    old.write_bytes(b"data")
    old.chmod(0o701)
    await ws.run("mv old new")
    assert ws.undo().ok and not new.exists() and _mode(old) == 0o701
    assert ws.redo().ok and not old.exists() and _mode(new) == 0o701


@posix
def test_failed_restore_rolls_back_content_and_mode_only_changes(ws, monkeypatch):
    a = _agent_edit(ws, "a")
    b = ws.root / "b"
    b.write_bytes(b"same")
    b.chmod(0o640)
    with turn_undo.record_write(ws.state, ws.registry, "p", "b", b, "same"):
        b.chmod(0o711)
    _agent_edit(ws, "c")
    write = turn_restore._write

    def fail_last(plan):
        if plan.display == "c":
            assert (a.read_bytes(), _mode(a), _mode(b)) == (b"before\r\n", 0o600, 0o640)
            raise OSError("disk full")
        write(plan)

    monkeypatch.setattr(turn_restore, "_write", fail_last)
    result = ws.undo()
    assert not result.ok and "disk full" in result.error
    assert sorted(result.rolled_back) == ["a", "b", "c"] and not result.restored
    assert (a.read_bytes(), _mode(a), _mode(b)) == (b"after", 0o755, 0o711)


@posix
@pytest.mark.parametrize("failure", ["refused", "ignored"])
async def test_unavailable_chmod_never_reports_a_complete_restore(ws, monkeypatch, failure):
    path = ws.root / "bom.txt"
    path.write_bytes(b"same")
    path.chmod(0o644)
    await ws.run("chmod 755 bom.txt")
    chmod = os.chmod

    def unavailable(target, mode, **kwargs):
        if isinstance(target, int):
            if failure == "refused":
                raise PermissionError("read-only filesystem")
            return
        chmod(target, mode, **kwargs)

    monkeypatch.setattr(os, "chmod", unavailable)
    result = ws.undo()
    assert result.incomplete and not result.restored
    assert any("File permissions" in reason and "bom.txt" in reason for reason in result.incomplete_reasons)
    assert not result.message.startswith("Restored") and _mode(path) == 0o755
    if failure == "refused":  # a part-way failure stays visible next to the permissions gap
        assert result.error and result.message.startswith("Undo failed part way")
        assert result.incomplete_reasons[-1] in result.message
    assert not turn_undo.list_turns("s")[0]["undone_paths"]


def test_windows_reports_uncovered_permissions_with_bounded_names(ws, monkeypatch):
    for name in "abcd":
        path = ws.root / name
        path.write_bytes(b"same")
        path.chmod(0o444)
        with turn_undo.record_write(ws.state, ws.registry, "p", name, path, "same"):
            path.chmod(0o666)
    monkeypatch.setattr(turn_restore, "_WINDOWS", True)
    result = ws.undo()
    assert result.incomplete and not result.restored
    assert result.incomplete_reasons == ["File permissions are not covered by undo on this system: a, b, c and 1 more."]
    assert not result.message.startswith("Restored") and not turn_undo.list_turns("s")[0]["undone_paths"]


@posix
def test_windows_still_restores_bytes_when_the_mode_also_changed(ws, monkeypatch):
    path = ws.root / "a"
    path.write_bytes(b"before")
    path.chmod(0o640)
    with turn_undo.record_write(ws.state, ws.registry, "p", "a", path, "after"):
        path.write_bytes(b"after")
        path.chmod(0o600)
    monkeypatch.setattr(turn_restore, "_WINDOWS", True)
    result = ws.undo()
    assert path.read_bytes() == b"before" and _mode(path) == 0o600
    assert result.restored == ["a"] and result.incomplete
    assert result.incomplete_reasons == ["File permissions are not covered by undo on this system: a."]
    assert not result.message.startswith("Restored")
    # Redo checks the mode undo kept, then puts the turn's bytes back.
    assert ws.redo().ok and path.read_bytes() == b"after"


@posix
@pytest.mark.parametrize("next_turn", [False, True])
async def test_mode_gap_before_a_command_blocks_undo(ws, next_turn):
    path = _agent_edit(ws, "a")
    path.chmod(0o640)
    if next_turn:
        ws.state["messages"].append(HumanMessage("again", id="next"))
    await ws.run("chmod 700 a")
    turns = ["next", "t"] if next_turn else ["t"]
    result = turn_restore.undo("s", turns, registry=ws.registry)
    when = "after" if next_turn else "during"
    assert result.conflicts == [{"path": "a", "reason": f"a changed {when} the turn."}]
    assert _mode(path) == 0o700 and path.read_bytes() == b"after"


def _remove_recorded_modes():
    # A pre-upgrade manifest has a valid byte snapshot and no permission metadata.
    manifest = turn_undo._directory("s", "t") / "manifest.json"
    data = json.loads(manifest.read_text())
    entry, = data["files"].values()
    del entry["prior_mode"], entry["last_mode"]
    manifest.write_text(json.dumps(data))


@posix
def test_older_journal_restores_bytes_but_redo_checks_mode_undo_preserved(ws):
    path = _agent_edit(ws, "a")
    _remove_recorded_modes()
    result = ws.undo()
    assert result.incomplete and path.read_bytes() == b"before\r\n" and _mode(path) == 0o755
    path.chmod(0o600)
    assert ws.redo().conflicts and _mode(path) == 0o600


@posix
@pytest.mark.parametrize("windows", [False, True])
def test_redo_checks_the_actual_mode_of_a_recreated_file(ws, monkeypatch, windows):
    path = ws.root / "deleted"
    path.write_bytes(b"original")
    path.chmod(0o755)
    with turn_undo.record_write(ws.state, ws.registry, "p", path.name, path, None):
        path.unlink()
    if windows:
        monkeypatch.setattr(turn_restore, "_WINDOWS", True)
    else:
        _remove_recorded_modes()

    # Only the older turn touched this path. The newer turn holds the redo record.
    ws.state["messages"].append(HumanMessage("again", id="next"))
    other = ws.root / "other"
    with turn_undo.record_write(ws.state, ws.registry, "p", other.name, other, "new"):
        other.write_bytes(b"new")
    turns = ["next", "t"]
    result = turn_restore.undo("s", turns, [path.name], registry=ws.registry)
    assert result.incomplete and path.read_bytes() == b"original"
    created_mode = _mode(path)
    path.chmod(0o755)
    assert turn_restore.redo("s", turns, registry=ws.registry).conflicts and path.exists()
    path.chmod(created_mode)
    assert turn_restore.redo("s", turns, registry=ws.registry).ok and not path.exists()
