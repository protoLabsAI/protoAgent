"""Turn journal contract through the real agent tools and the operator save path."""

import os
import stat
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from graph import steering
from graph.middleware.steering import SteeringMiddleware
from infra.paths import instance_paths
from plugins.delegates import _build_delegate_to
from tools import turn_undo
from tools.code_workspace import revision, save_document
from tools.fs_tools import build_fs_tools
from tools.fs_view import MAX_RESPONSE_BYTES
from tools.turn_undo import list_turns, load_turn, mark_undone

pytestmark = pytest.mark.platform_sensitive


@pytest.fixture(autouse=True)
def _fresh_failure_markers():
    turn_undo._MEMORY.clear()
    yield
    turn_undo._MEMORY.clear()


def _state(turn="t", session="s"):
    return {"session_id": session, "messages": [HumanMessage("make edits", id=turn)]}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("graph.plugins.host.HOST.config", None)
    root = tmp_path.resolve() / "project"
    root.mkdir()
    config = SimpleNamespace(
        filesystem_enabled=True, filesystem_allow_run=True, filesystem_run_requires_approval=False,
        filesystem_projects=[{"name": "p", "path": str(root), "write": True}],
    )
    tools = {tool.name: tool for tool in build_fs_tools(config)}

    def call(tool, path, state=None, **args):
        return tools[tool].invoke({"project": "p", "path": path, "state": state or _state(), **args})

    return root, call, tools


def test_steer_stays_in_original_turn_until_new_operator_message(workspace):
    _, call, _ = workspace
    state = _state()
    call("write_file", "one", state, content="first")
    steering.enqueue("s", "also two")
    steer = SteeringMiddleware().before_model(state, None)["messages"][0]
    steer.id = "folded"
    state["messages"].append(steer)
    call("write_file", "two", state, content="second")
    state["messages"].append(HumanMessage("new task", id="next"))
    call("write_file", "three", state, content="third")
    assert [(t["turn"], t["paths"]) for t in list_turns("s")] == [("next", ["three"]), ("t", ["one", "two"])]


def test_missing_identity_and_failed_writes_do_not_record(workspace, monkeypatch):
    root, call, _ = workspace
    state = _state()
    state["messages"].append(HumanMessage("no id", id=None))
    for missing in (state, _state(session=""), {"session_id": "s"}):
        assert "Error" not in call("write_file", "a", missing, content="ok")
    monkeypatch.setattr("langgraph.types.interrupt", lambda _: False)
    assert "declined" in call("delete_file", "a")
    assert "Error" in call("write_file", ".", content="oops")
    assert (root / "a").read_bytes() == b"ok"
    assert list_turns("s") == []


def test_save_between_agent_edits_is_a_sticky_conflict(workspace):
    root, call, _ = workspace
    target = root / "a"
    prior = "private original 🦋\r\n"
    target.write_bytes(prior.encode())
    call("write_file", "a", content="agent")
    save_document(root, target, "my save", revision(target, "agent"))
    assert load_turn("s", "t")["files"]["a"]["last_revision"] == revision(target, "agent")
    call("edit_file", "a", old="my", new="our")
    call("edit_file", "a", edits=[{"old": "our", "new": "their"}])
    summary, = list_turns("s")
    assert summary["changed_during_turn"] == ["a"]
    assert summary["project"] == "p" and "private original" not in str(summary)
    entry = load_turn("s", "t")["files"]["a"]
    assert entry["prior"] == prior.encode()
    assert entry["prior_revision"] == revision(target, prior)
    assert entry["last_revision"] == revision(target, "their save")


@pytest.mark.parametrize(
    "unsupported", ["a\0b", "a\r\nb\n", "x" * (MAX_RESPONSE_BYTES + 1)], ids=["binary", "mixed", "oversized"],
)
def test_later_unsupported_write_keeps_original_snapshot(workspace, unsupported):
    root, call, _ = workspace
    target = root / "a"
    target.write_bytes(b"original\r\n")
    call("write_file", "a", content="first")
    for content in (unsupported, "valid again"):
        assert "Overwrote" in call("write_file", "a", content=content)
        mark_undone("s", "t", ["a"])
        row, = list_turns("s")
        assert not row["paths"] and not row["undone_paths"]
        excluded, = row["not_undoable"]
        assert excluded["path"] == "a" and excluded["reason"]
        entry = load_turn("s", "t")["files"]["a"]
        assert entry["prior"] == b"original\r\n"
        assert entry["prior_revision"] == revision(target, "original\r\n")
        assert entry["last_revision"] == revision(target, "first")
        assert entry["reason"] == excluded["reason"]


def test_create_delete_recreate_and_partial_marks(workspace, monkeypatch):
    root, call, _ = workspace
    monkeypatch.setattr("langgraph.types.interrupt", lambda _: True)
    (root / "old").write_bytes(b"")
    call("delete_file", "old")
    call("write_file", "new", content="new")
    files = load_turn("s", "t")["files"]
    assert files["old"]["prior"] == b"" and files["old"]["last_revision"] == "absent"
    assert files["new"]["prior"] is None and files["new"]["prior_revision"] == "absent"
    call("write_file", "old", content="recreated")
    assert load_turn("s", "t")["files"]["old"]["prior"] == b""
    mark_undone("s", "t", ["new", "unknown"])
    mark_undone("s", "t", ["new"])
    summary, = list_turns("s")
    assert summary["undone_paths"] == ["new"] and not summary["changed_during_turn"]


def test_same_relative_path_in_different_projects_is_distinct(workspace):
    root, call, _ = workspace
    other = root.parent / "other"
    other.mkdir()
    (root / "a").write_bytes(b"one")
    (other / "a").write_bytes(b"two")
    call("write_file", "a", content="changed")
    config = SimpleNamespace(filesystem_enabled=True, filesystem_projects=[
        {"name": "q", "path": str(other), "write": True},
    ])
    write = next(tool for tool in build_fs_tools(config) if tool.name == "write_file")
    write.invoke({"project": "q", "path": "a", "content": "also changed", "state": _state()})
    files = load_turn("s", "t")["files"]
    assert {key: entry["prior"] for key, entry in files.items()} == {"p/a": b"one", "q/a": b"two"}
    mark_undone("s", "t", ["p/a"])
    assert list_turns("s")[0]["undone_paths"] == ["p/a"]


def test_exclusions_never_persist_content(workspace):
    root, call, _ = workspace
    secret = b"should never reach storage"
    (root / ".env").write_bytes(secret)
    (root / "alias").hardlink_to(root / ".env")
    assert "Overwrote" in call("write_file", "alias", content="replacement")
    cases = dict.fromkeys([".env", "id_rsa", "credentials.json", "nested/.git/config"], secret)
    cases.update({
        "binary": secret + b"\0", "bad-utf8": secret + b"\xff", "mixed": secret + b"\r\nline\n",
        "large": secret + b"x" * MAX_RESPONSE_BYTES,
    })
    for name, data in cases.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        assert "Overwrote" in call("write_file", name, content="replacement")
    call("write_file", "bad-post", content="new\0binary")
    call("write_file", "binary", content="still excluded")
    row, = list_turns("s")
    assert {e["path"] for e in row["not_undoable"] if e["reason"]} == set(cases) | {"alias", "bad-post"}
    assert not load_turn("s", "t")["files"]
    for entry in instance_paths().store("turn-undo").rglob("*"):
        if entry.is_file():
            assert secret not in entry.read_bytes()


@pytest.mark.skipif(os.name == "nt", reason="symlink creation requires privileges on Windows")
def test_checks_both_link_and_resolved_secret_names(workspace):
    root, call, _ = workspace
    for link, target in (("notes", ".env"), ("id_rsa", "ordinary")):
        (root / target).write_bytes(b"secret")
        if target == "ordinary":
            call("write_file", target, content="first")
        (root / link).symlink_to(target)
        call("write_file", link, content="replacement")
    assert len(list_turns("s")[0]["not_undoable"]) == 2
    assert not load_turn("s", "t")["files"]
    assert not any(f.name != "manifest.json" for f in instance_paths().store("turn-undo").rglob("*") if f.is_file())


@pytest.mark.asyncio
async def test_unrecorded_writers_need_no_file_edits(workspace):
    _, _, tools = workspace
    state = _state()
    command = {"project": "p", "command": "echo ok", "state": state}
    assert "ok" in await tools["run_command"].ainvoke(command)
    assert not list_turns("s")[0]["unrecorded"]

    async def dispatch(*args, **kwargs):
        return "reply"

    registry = SimpleNamespace(listing=lambda: "peer", get=lambda _: SimpleNamespace(type="a2a"), dispatch=dispatch)
    delegate = _build_delegate_to(registry)
    assert await delegate.coroutine("peer", "help", state=_state("other"), item_id="job") == "reply"
    latest, first = list_turns("s")
    assert [w["tool"] for w in latest["unrecorded"]] == ["delegate_to"]
    assert not first["paths"] and not latest["paths"] and latest["unrecorded"][0]["reason"]

    state = _state("room")
    reply = await delegate.coroutine("peer", "help", state=state, tool_call_id="send")
    state["messages"].extend(reply.update["messages"])
    tools["write_file"].invoke({"project": "p", "path": "a", "content": "ok", "state": state})
    assert load_turn("s", "room")["paths"] == ["a"]


def test_private_storage_and_parallel_manifest_updates(workspace):
    root, call, _ = workspace
    names = [f"file-{i}" for i in range(6)]
    for name in names:
        (root / name).write_bytes(b"before")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda name: call("write_file", name, _state("../t", "../s"), content="done"), names))
    assert set(load_turn("../s", "../t")["files"]) == set(names)
    assert not list_turns("s")
    store = instance_paths().instance_root / "turn-undo"
    assert store.is_dir() and not store.is_relative_to(root)
    if os.name == "posix":
        for entry in [store, *store.rglob("*")]:
            assert stat.S_IMODE(entry.stat().st_mode) == (0o700 if entry.is_dir() else 0o600)


def test_prune_oldest_by_turn_count_and_global_bytes(workspace, monkeypatch):
    root, call, _ = workspace
    for i in range(21):
        call("write_file", "a", _state(str(i)), content=str(i))
    assert [t["turn"] for t in list_turns("s")] == [str(i) for i in range(20, 0, -1)]
    for read in (load_turn, lambda s, t: mark_undone(s, t, ["a"])):
        with pytest.raises(FileNotFoundError):
            read("s", "0")
    # Scale the byte cap down so a pair of snapshots crosses it even without metadata.
    monkeypatch.setattr(turn_undo, "_MAX_BYTES", 16 * 1024)
    for session in ("older", "newer"):
        (root / "b").write_bytes(b"abcdefghi\n" * 1000)
        call("write_file", "b", _state(session=session), content="after")
    assert not list_turns("s") and not list_turns("older")
    assert load_turn("newer", "t")["files"]["b"]["prior"] == b"abcdefghi\n" * 1000


def test_missing_snapshot_does_not_look_like_a_new_file(workspace):
    root, call, _ = workspace
    (root / "a").write_bytes(b"original")
    call("write_file", "a", content="updated")
    store = instance_paths().store("turn-undo")
    snapshot = next(f for f in store.rglob("*") if f.is_file() and f.name != "manifest.json")
    snapshot.unlink()
    with pytest.raises(FileNotFoundError):
        load_turn("s", "t")


@pytest.mark.asyncio
async def test_unavailable_journal_never_blocks_tools(workspace, caplog):
    root, call, tools = workspace
    store = instance_paths().store("turn-undo")
    store.parent.mkdir(parents=True, exist_ok=True)
    store.touch()
    assert "Created" in call("write_file", "a", content="ok")
    assert (root / "a").read_bytes() == b"ok"
    assert "ok" in await tools["run_command"].ainvoke({"project": "p", "command": "echo ok", "state": _state()})
    assert "undo" in caplog.text


def _snapshots():
    return [f for f in instance_paths().store("turn-undo").rglob("*") if f.is_file() and f.name != "manifest.json"]


def test_failed_journal_write_blocks_the_path_for_the_turn(workspace, monkeypatch):
    root, call, _ = workspace
    (root / "a").write_bytes(b"original")
    capture = turn_undo._capture
    calls = []

    def flaky(*args):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("journal hiccup")
        return capture(*args)

    monkeypatch.setattr(turn_undo, "_capture", flaky)
    assert "Overwrote" in call("write_file", "a", content="agent first")
    assert "Overwrote" in call("write_file", "a", content="agent second")
    assert (root / "a").read_bytes() == b"agent second" and len(calls) == 2
    row, = list_turns("s")
    assert not row["paths"]
    blocked, = row["not_undoable"]
    assert blocked["path"] == "a" and "could not record a change to a" in blocked["reason"]
    assert any(w["reason"] == blocked["reason"] for w in row["unrecorded"])
    # The agent's own first edit is never stored as the "prior" of the turn.
    assert "a" not in load_turn("s", "t")["files"] and not _snapshots()
    mark_undone("s", "t", ["a"])
    assert not list_turns("s")[0]["undone_paths"]


def test_failure_marker_survives_in_memory_when_disk_fails(workspace, monkeypatch):
    root, call, _ = workspace
    (root / "a").write_bytes(b"original")
    write = turn_undo.atomic_write

    def broken(*args, **kwargs):
        raise OSError("read-only journal")

    monkeypatch.setattr(turn_undo, "atomic_write", broken)
    assert "Overwrote" in call("write_file", "a", content="agent first")
    turn_undo.note_unrecorded(_state(), "run_command", "p")
    row, = list_turns("s")
    assert row["turn"] == "t" and not row["paths"]
    assert [e["path"] for e in row["not_undoable"]] == ["a"]
    assert {w["tool"] for w in row["unrecorded"]} == {"undo_journal", "run_command"}
    assert load_turn("s", "t")["not_undoable"] == row["not_undoable"]

    monkeypatch.setattr(turn_undo, "atomic_write", write)
    call("write_file", "a", content="agent second")
    call("write_file", "b", content="fine")
    row, = list_turns("s")
    assert row["paths"] == ["b"] and [e["path"] for e in row["not_undoable"]] == ["a"]
    assert "a" not in load_turn("s", "t")["files"]
    assert {w["tool"] for w in row["unrecorded"]} == {"undo_journal", "run_command"}


@pytest.mark.asyncio
async def test_execute_code_is_an_unrecorded_writer():
    from plugins.execute_code.engine import build_execute_code_tool

    tool = build_execute_code_tool([])
    assert "ok" in await tool.ainvoke({"code": "print('ok')", "state": _state()})
    assert [w["tool"] for w in list_turns("s")[0]["unrecorded"]] == ["execute_code"]


@pytest.mark.asyncio
async def test_coder_solve_is_an_unrecorded_writer(monkeypatch):
    import plugins.coder as coder

    async def solve(*args, **kwargs):
        return SimpleNamespace(
            passed=True, rung="greedy", gens_spent=1, candidates_tried=1, note="", verdict=None, solution="x",
        )

    monkeypatch.setattr(coder, "solve", solve)
    tool = coder._build_coder_solve_tool({"delegate": "peer"})
    assert '"passed": true' in await tool.ainvoke({"task": "add", "state": _state()})
    assert [w["tool"] for w in list_turns("s")[0]["unrecorded"]] == ["coder_solve"]


def _devkit():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "plugins" / "plugin-devkit" / "__init__.py"
    spec = importlib.util.spec_from_file_location("pdk_undo_test", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_plugin_devkit_writers_are_unrecorded(tmp_path, monkeypatch):
    import dataclasses

    from runtime.state import STATE

    devkit = _devkit()
    (tmp_path / "mine").mkdir()
    (tmp_path / "mine" / "protoagent.plugin.yaml").write_text("id: mine\n")
    config = {"target_dir": str(tmp_path)}
    write = next(t for t in devkit._build_file_tools(config) if t.name == "plugin_write_file")
    assert write.invoke({"plugin_id": "mine", "path": "a.md", "content": "x", "state": _state()}).startswith("✓")
    assert [w["tool"] for w in list_turns("s")[0]["unrecorded"]] == ["plugin_write_file"]

    @dataclasses.dataclass
    class Coder:
        name: str = "c"
        timeout_s: float = 1
        workdir: str = ""

    async def develop(*args):
        return "built"

    monkeypatch.setattr(devkit, "_resolve_coder", lambda _: (Coder(), None))
    monkeypatch.setattr(devkit, "_develop_and_verify", develop)
    monkeypatch.setattr(STATE, "background_mgr", None, raising=False)
    tool = devkit._build_develop_tool(config)
    assert await tool.ainvoke({"plugin_id": "mine", "instructions": "go", "state": _state("dev")}) == "built"
    assert [w["tool"] for w in list_turns("s")[0]["unrecorded"]] == ["develop_plugin"]
