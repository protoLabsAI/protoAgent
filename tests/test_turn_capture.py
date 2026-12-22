"""Exercise command capture via the approved tool, the Code save path and real restore."""

import asyncio
import os
import signal
from collections import OrderedDict
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from infra.paths import instance_paths
from plugins.delegates import _dispatch_into_room
from plugins.delegates.projects import ProjectScope
from tools import fs_tools, turn_capture, turn_restore, turn_undo
from tools.code_workspace import revision, save_document
from tools.shell import ShellResult

pytestmark = pytest.mark.platform_sensitive


def _state(turn="t"):
    return {"session_id": "s", "messages": [HumanMessage("edit", id=turn)]}


@pytest.fixture
def ws(tmp_path, monkeypatch):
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

    async def run(command="echo ok", turn="t"):
        return await tools["run_command"].ainvoke({"project": "p", "command": command, "state": _state(turn)})

    def undo(turn="t"):
        return turn_restore.undo("s", [turn], registry=registry)

    return SimpleNamespace(root=root, run=run, undo=undo, tools=tools, registry=registry)


async def test_command_and_direct_edits_share_the_first_prior_and_report_before_writing(ws, monkeypatch):
    a, b, c = (ws.root / name for name in "abc")
    a.write_bytes(b"old\r\n")
    b.write_bytes(b"unformatted")
    ws.tools["write_file"].invoke(dict(project="p", path="a", content="direct", state=_state()))
    await ws.run("echo formatted>a && echo formatted>b && echo created>c")
    assert all(b"formatted" in path.read_bytes() for path in (a, b))
    assert c.exists()
    row = turn_undo.load_turn("s", "t")
    assert not row["unrecorded"] and sorted(row["captured_during_command"]) == ["a", "b", "c"]
    apply = turn_restore._apply

    def inspect(session, pending, conflicts, result):
        assert result.captured_during_command == ["a", "b", "c"] and c.exists()
        return apply(session, pending, conflicts, result)

    monkeypatch.setattr(turn_restore, "_apply", inspect)
    result = ws.undo()
    assert result.ok and not result.incomplete and result.restored == ["a", "b", "c"]
    assert a.read_bytes() == b"old\r\n" and b.read_bytes() == b"unformatted" and not c.exists()


async def test_noop_warms_content_addressed_session_cache_and_only_stale_files_are_read(ws, monkeypatch):
    a, b = ws.root / "a", ws.root / "b"
    for path in (a, b):
        path.write_bytes(b"same")
    await ws.run()
    assert not turn_undo.load_turn("s", "t")["unrecorded"]
    pool = next(instance_paths().store("turn-undo").glob("*/baseline"))
    blob, = pool.iterdir()
    assert blob.read_bytes() == b"same"
    reads = []
    before = turn_undo._before

    def read(target):
        reads.append(target)
        return before(target)

    monkeypatch.setattr(turn_undo, "_before", read)
    a.write_bytes(b"outside edit")
    await ws.run(turn="next")
    assert reads == [a]
    blob.unlink()
    await ws.run("echo changed>b", turn="third")
    assert ws.undo("third").ok and b.read_bytes() == b"same"


async def test_save_during_command_is_a_sticky_conflict(ws, monkeypatch):
    a = ws.root / "a"
    a.write_bytes(b"initial")
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        await finish.wait()
        return ShellResult(0, "", "")

    monkeypatch.setattr(fs_tools, "_shell_run", slow)
    task = asyncio.create_task(ws.run())
    await asyncio.wait_for(started.wait(), 5)
    try:
        save_document(ws.root, a, "mine", revision(a, "initial"))
    finally:
        finish.set()
        await task
    row = turn_undo.load_turn("s", "t")
    assert row["changed_during_turn"] == ["a"] and not row["captured_during_command"]
    result = ws.undo()
    assert "during" in result.conflicts[0]["reason"] and a.read_bytes() == b"mine"


async def test_replace_with_same_size_and_mtime_and_delete(ws, monkeypatch):
    a, b = ws.root / "a", ws.root / "b"
    a.write_bytes(b"old")
    b.write_bytes(b"deleted")

    async def replace(*args, **kwargs):
        stamp = a.stat().st_mtime_ns
        b.write_bytes(b"new")
        os.utime(b, ns=(stamp, stamp))
        b.replace(a)
        return ShellResult(1, "", "")

    monkeypatch.setattr(fs_tools, "_shell_run", replace)
    await ws.run()
    assert ws.undo().restored == ["a", "b"]
    assert a.read_bytes() == b"old" and b.read_bytes() == b"deleted"


async def test_hidden_skipped_and_linked_content_never_enters_journal(ws):
    for name in (".git/config", ".env", "nested/credentials.json", ".ssh/key", "node_modules/lib"):
        target = ws.root / name
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(b"private")
    (ws.root / "mixed").write_bytes(b"private\r\nline\n")
    (ws.root / "alias").hardlink_to(ws.root / ".env")
    if os.name != "nt":
        (ws.root / "link").symlink_to(ws.root / ".git", target_is_directory=True)
    await ws.run()
    assert set(turn_capture._scan(ws.root).files) == {"alias", "mixed"}
    assert not any(b"private" in f.read_bytes() for f in instance_paths().store("turn-undo").rglob("*") if f.is_file())


@pytest.mark.parametrize("limit", ["entries", "bytes", "journal", "binary"])
async def test_limits_and_missing_priors_name_unsafe_paths(ws, monkeypatch, limit):
    a = ws.root / "uncaptured.txt"
    a.write_bytes(b"x\n" * 3000 if limit != "binary" else b"bad\0")
    if limit == "entries":
        monkeypatch.setattr(turn_capture, "_MAX_ENTRIES", 0)
    elif limit == "bytes":
        monkeypatch.setattr(turn_capture, "_COPY_BYTES", 10)
    elif limit == "journal":
        monkeypatch.setattr(turn_undo, "_MAX_BYTES", 4096)
    await ws.run("echo new>uncaptured.txt")
    result = ws.undo()
    assert result.incomplete and any(a.name in reason for reason in result.incomplete_reasons)
    assert not result.restored and b"new" in a.read_bytes()
    size = sum(f.stat().st_size for f in instance_paths().store("turn-undo").rglob("*") if f.is_file())
    assert size <= turn_undo._MAX_BYTES


async def test_speculative_copies_cannot_displace_a_recorded_prior(ws, monkeypatch):
    monkeypatch.setattr(turn_undo, "_MAX_BYTES", 8192)
    original = b"abc\n" * 1200
    (ws.root / "a").write_bytes(original)
    await ws.run("echo changed>a")
    (ws.root / "another").write_bytes(b"xyz\n" * 1200)
    await ws.run(turn="next")
    assert ws.undo("next").incomplete
    assert ws.undo().restored == ["a"] and (ws.root / "a").read_bytes() == original


async def test_project_larger_than_journal_does_not_rotate_unchanged_files(ws, monkeypatch):
    monkeypatch.setattr(turn_undo, "_MAX_BYTES", 8192)
    for name in ("a", "b"):
        (ws.root / name).write_bytes((name + "123\n").encode() * 1000)
    await ws.run()
    reads = []
    before = turn_undo._before

    def read(target):
        reads.append(target)
        return before(target)

    monkeypatch.setattr(turn_undo, "_before", read)
    await ws.run(turn="next")
    assert not reads and ws.undo("next").incomplete


async def test_failed_command_manifest_cannot_be_rebased_by_a_later_write(ws, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("unavailable manifest")

    with monkeypatch.context() as patch:
        patch.setattr(turn_undo, "_save", unavailable)
        await ws.run("echo created>a")
    ws.tools["write_file"].invoke(dict(project="p", path="a", content="later", state=_state()))
    result = ws.undo()
    assert result.incomplete and not result.restored and (ws.root / "a").read_bytes() == b"later"


@pytest.mark.parametrize("outcomes", [(False,), (True,), (False, True), (True, False)])
async def test_read_only_commands_keep_one_warning_per_turn(ws, outcomes):
    ws.registry.get("p").write = False

    async def command():
        return ShellResult(0, "", "", still_running=running)

    for running in outcomes:
        await turn_capture.run(_state(), ws.registry, "p", command)
    warning, = turn_undo.load_turn("s", "t")["unrecorded"]
    assert warning["tool"] == "run_command"
    assert ("still running" in warning["reason"]) == any(outcomes)


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell background syntax")
async def test_background_child_with_redirected_output_is_incomplete(ws):
    pid = int(await ws.run("sleep 60 >/dev/null 2>&1 & echo $!"))
    try:
        result = ws.undo()
        assert result.incomplete and "still running" in result.incomplete_reasons[0]
    finally:
        os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("location", ["outside", "inside", "missing", "unknown", "scoped"])
async def test_only_verified_outside_delegate_skips_warning(ws, monkeypatch, location):
    outside = ws.root.parent / "worktree"
    outside.mkdir()
    scope = ProjectScope("p", str(ws.root), True) if location == "scoped" else None
    directory = {"inside": ws.root, "missing": outside / "missing", "unknown": ""}.get(location, outside)
    coder = SimpleNamespace(type="acp", workdir=str(directory))
    monkeypatch.setattr(fs_tools, "live_project_registry", lambda *_: ws.registry)

    async def dispatch(*args, **kwargs):
        return "done"

    registry = SimpleNamespace(get=lambda _: coder, dispatch=dispatch)
    await _dispatch_into_room(registry, "coder", "edit", _state(), tool_call_id="", item_id="job", project=scope)
    if location == "outside":
        assert not turn_undo.list_turns("s")
    else:
        assert turn_undo.load_turn("s", "t")["unrecorded"][0]["tool"] == "delegate_to"
