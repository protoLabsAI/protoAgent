"""Exercise command capture via the approved tool, the Code save path and real restore."""

import asyncio
import os
import shutil
import signal
import subprocess
import sys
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

    def inspect(session, pending, conflicts, result, **kw):
        assert result.captured_during_command == ["a", "b", "c"] and c.exists()
        return apply(session, pending, conflicts, result, **kw)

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


async def test_command_is_incomplete_on_disk_until_its_own_capture_finishes(ws, monkeypatch):
    async def outer():
        # A restart here would lose any in-memory markers.
        with monkeypatch.context() as patch:
            patch.setattr(turn_undo, "_MEMORY", {})
            row, = turn_undo.list_turns("s")
            assert [w["tool"] for w in row["unrecorded"]] == ["run_command"]
            await ws.run()
            assert ws.undo().incomplete
        return ShellResult(0, "", "")

    await turn_capture.run(_state(), ws.registry, "p", outer)
    assert not turn_undo.load_turn("s", "t")["unrecorded"]


@pytest.mark.parametrize("prior_capture", [False, True])
async def test_save_during_command_is_a_sticky_conflict(ws, monkeypatch, prior_capture):
    a = ws.root / "a"
    a.write_bytes(b"initial")
    if prior_capture:
        await ws.run("echo earlier>a")
    base = revision(a, a.read_bytes().decode())
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        await finish.wait()
        return ShellResult(0, "", "")

    monkeypatch.setattr(fs_tools, "_shell_run", slow)
    task = asyncio.create_task(ws.run())
    await asyncio.wait_for(started.wait(), 5)
    try:
        save_document(ws.root, a, "mine", base)
    finally:
        finish.set()
        await task
    row = turn_undo.load_turn("s", "t")
    assert row["changed_during_turn"] == ["a"] and not row["captured_during_command"]
    result = ws.undo()
    assert "during" in result.conflicts[0]["reason"] and a.read_bytes() == b"mine"


@pytest.mark.parametrize("writer", ["command", "direct"])
async def test_revision_gap_revokes_command_capture_for_the_rest_of_the_turn(ws, writer):
    a = ws.root / "a"
    await ws.run("echo first>a")
    save_document(ws.root, a, "mine", revision(a, a.read_bytes().decode()))
    if writer == "command":
        await ws.run("echo second>a")
    else:
        ws.tools["write_file"].invoke(dict(project="p", path="a", content="second", state=_state()))
    row, = turn_undo.list_turns("s")
    assert row["changed_during_turn"] == ["a"] and not row["captured_during_command"]

    await ws.run("echo third>a")
    result = ws.undo()
    assert result.conflicts == [{"path": "a", "reason": "a changed during the turn."}]
    assert not result.captured_during_command and b"third" in a.read_bytes()


async def test_later_reason_only_delta_is_not_a_conflict_and_drops_captured(ws):
    a = ws.root / "a.txt"
    a.write_bytes(b"old\n")
    await ws.run("echo new>a.txt")
    row = turn_undo.load_turn("s", "t")
    assert row["captured_during_command"] == ["a.txt"] and not row["changed_during_turn"]
    turn_undo.record_command(("s", "t"), ws.registry, "p", {"a.txt": {"changed": False, "reason": "x."}}, [])
    row = turn_undo.load_turn("s", "t")
    assert not row["changed_during_turn"] and not row["captured_during_command"]
    assert row["not_undoable"] == [{"path": "a.txt", "reason": "x."}]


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
    if limit == "bytes":
        reason, = (item["reason"] for item in turn_undo.load_turn("s", "t")["not_undoable"])
        assert reason == turn_capture._COPY_LIMIT
    size = sum(f.stat().st_size for f in instance_paths().store("turn-undo").rglob("*") if f.is_file())
    assert size <= turn_undo._MAX_BYTES


async def test_speculative_copies_cannot_displace_a_recorded_prior(ws, monkeypatch):
    monkeypatch.setattr(turn_undo, "_MAX_BYTES", 8192)
    original = b"abc\n" * 1200
    (ws.root / "a").write_bytes(original)
    await ws.run("echo changed>a")
    (ws.root / "another").write_bytes(b"xyz\n" * 1200)
    await ws.run(turn="next")
    assert not ws.undo("next").incomplete  # an uncopied file the command left alone is no gap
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
    assert not reads and not ws.undo("next").incomplete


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


async def test_over_copy_cap_noop_is_complete_and_many_names_are_capped(ws, monkeypatch):
    monkeypatch.setattr(turn_capture, "_COPY_BYTES", 0)
    names = [f"f{i}" for i in range(10)]
    for name in names:
        (ws.root / name).write_bytes(b"old")
    await ws.run()
    assert not turn_undo.load_turn("s", "t")["unrecorded"] and not ws.undo().incomplete
    await ws.run(" && ".join(f"echo new>{name}" for name in names), turn="next")
    result = ws.undo("next")
    assert result.incomplete and not result.restored
    reason, = (r for r in result.incomplete_reasons if "could not be captured" in r)
    assert reason.endswith("f0, f1, f2 and 7 more.")
    row = turn_undo.load_turn("s", "next")
    assert {item["reason"] for item in row["not_undoable"]} == {turn_capture._COPY_LIMIT}


async def test_skipped_folders_and_hidden_paths_are_disclosed_without_contents(ws):
    (ws.root / "package.json").write_bytes(b"{}")
    (ws.root / "node_modules" / "old").mkdir(parents=True)
    (ws.root / ".env").write_bytes(b"A=1")
    (ws.root / "src" / "__pycache__").mkdir(parents=True)
    # Exercise the same writes under cmd.exe and /bin/sh, including the ignored cache.
    outputs = ("node_modules/clsx/i.js", "dist/o.js", "src/__pycache__/x")
    (ws.root / "install.py").write_text(
        "from pathlib import Path\n"
        "Path('package.json').write_bytes(b'{\"a\":1}')\n"
        f"for name in {outputs!r}:\n"
        "    path = Path(name)\n"
        "    path.parent.mkdir(parents=True, exist_ok=True)\n"
        "    path.write_bytes(b'generated')\n"
    )
    await ws.run("echo ok")
    assert not turn_undo.load_turn("s", "t")["unrecorded"]
    output = await ws.run(f'"{sys.executable}" install.py', turn="deps")
    generated = [ws.root / name for name in outputs]
    assert all(path.is_file() for path in generated), output
    result = ws.undo("deps")
    assert result.restored == ["package.json"] and (ws.root / "package.json").read_bytes() == b"{}"
    assert result.incomplete
    assert result.incomplete_reasons == ["Changes in dist, node_modules are not covered by undo."]
    assert all(path.read_bytes() == b"generated" for path in generated)
    await ws.run("echo B=hunter2 >.env", turn="secret")
    assert b"hunter2" in (ws.root / ".env").read_bytes()
    result = ws.undo("secret")
    assert result.incomplete and result.incomplete_reasons == [
        "Changes in hidden or secret-like paths (.env) are not covered by undo."]
    stored = b"".join(f.read_bytes() for f in instance_paths().store("turn-undo").rglob("*") if f.is_file())
    assert b"hunter2" not in stored


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def repo(ws):
    if not shutil.which("git"):
        pytest.skip("git is not installed")
    _git(ws.root, "init", "-q", "-b", "main")
    _git(ws.root, "config", "user.email", "t@example.com")
    _git(ws.root, "config", "user.name", "t")
    _git(ws.root, "config", "commit.gpgsign", "false")
    _git(ws.root, "config", "core.autocrlf", "false")  # Windows runners default to true
    (ws.root / "f").write_bytes(b"main\n")
    _git(ws.root, "add", "f")
    _git(ws.root, "commit", "-qm", "main")
    return ws


async def test_branch_switch_is_not_undoable_and_writes_nothing(repo):
    _git(repo.root, "checkout", "-qb", "other")
    (repo.root / "f").write_bytes(b"other\n")
    _git(repo.root, "commit", "-qam", "other")
    _git(repo.root, "checkout", "-q", "main")
    await repo.run("git checkout -q other")
    row = turn_undo.load_turn("s", "t")
    assert row["not_undoable"] == [{"path": "f", "reason": turn_capture._GIT_MOVED}]
    result = repo.undo()
    assert result.incomplete and turn_capture._GIT_MOVED in result.incomplete_reasons
    assert not result.restored and (repo.root / "f").read_bytes() == b"other\n"


async def test_commit_is_reported_as_not_undone(repo):
    repo.tools["write_file"].invoke(dict(project="p", path="f", content="edited\n", state=_state()))
    await repo.run("git commit -qam edit")
    result = repo.undo()
    assert result.incomplete_reasons == [turn_capture._GIT_COMMIT]
    assert result.restored == ["f"]


def _snapshot(directory):
    return {p: (p.read_bytes() if p.is_file() else None, p.stat().st_mtime_ns)
            for p in sorted(directory.rglob("*"))}


async def test_head_is_read_from_worktree_file_and_packed_refs_without_git(tmp_path, ws, monkeypatch):
    main, tree = ws.root, tmp_path / "tree" / "sub"
    common = main / ".git"
    (common / "worktrees" / "wt").mkdir(parents=True)
    (common / "refs" / "heads").mkdir(parents=True)
    (common / "HEAD").write_text("ref: refs/heads/main\n")
    (common / "packed-refs").write_text(
        "# pack-refs with: peeled\n" + "a" * 40 + " refs/heads/main\n^" + "c" * 40 + "\n")
    (common / "refs" / "heads" / "feature").write_text("b" * 40 + "\n")
    (common / "worktrees" / "wt" / "HEAD").write_text("ref: refs/heads/feature\n")
    (common / "worktrees" / "wt" / "commondir").write_text("../..\n")
    tree.mkdir(parents=True)
    (tree.parent / ".git").write_text(f"gitdir: {common / 'worktrees' / 'wt'}\n")
    before = _snapshot(common)

    def forbidden(*args, **kwargs):
        raise AssertionError("no git process")

    for module, name in ((subprocess, "Popen"), (os, "posix_spawn"), (os, "fork"), (os, "system")):
        monkeypatch.setattr(module, name, forbidden, raising=False)
    assert turn_capture._git_head(main) == ("refs/heads/main", "a" * 40, None)
    assert turn_capture._git_head(tree) == ("refs/heads/feature", "b" * 40, None)

    async def command():
        return ShellResult(0, "", "")

    await turn_capture.run(_state(), ws.registry, "p", command)
    assert _snapshot(common) == before and not turn_undo.load_turn("s", "t")["unrecorded"]
    (common / "worktrees" / "wt" / "HEAD").write_text("d" * 40 + "\n")
    assert turn_capture._git_head(tree) == (None, "d" * 40, None)
