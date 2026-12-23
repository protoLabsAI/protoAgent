"""Variations of one turn (tools.turn_variants): real file tools, a real journal, real files."""

from __future__ import annotations

import base64
import os
import stat
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from PIL import Image

from graph import plugin_services
from graph.config import LangGraphConfig
from infra.paths import instance_paths
from operator_api.browse_routes import register_browse_routes
from runtime import turn_activity
from runtime.state import STATE
from tools import turn_restore, turn_undo, turn_variants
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


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path.resolve() / "project"
    path.mkdir()
    return path


@pytest.fixture
def ws(monkeypatch, root):
    cfg = LangGraphConfig(
        filesystem_code_pane=True,
        tools_memoize_reads_enabled=True,
        filesystem_projects=[{"name": "p", "path": str(root), "write": True}],
    )
    monkeypatch.setattr(STATE, "graph_config", cfg, raising=False)
    tools = {tool.name: tool for tool in build_fs_tools(cfg)}

    def invoke(name, turn_id="t", **args):
        state = {"session_id": "s", "messages": [HumanMessage("edit", id=turn_id)]}
        return tools[name].invoke({**args, "state": state})

    def call(path, content, turn="t"):
        return invoke("write_file", turn, project="p", path=path, content=content)

    app = FastAPI()
    register_browse_routes(app)
    client = TestClient(app)
    client.call = call
    client.invoke = invoke
    client.read = tools["read_file"]
    client.registry = live_project_registry(cfg)
    return client


def _files(root: Path, *names: str) -> dict[str, bytes | None]:
    return {name: (root / name).read_bytes() if (root / name).exists() else None for name in names}


def _two_variations(ws, root) -> tuple[str, str]:
    """Variation A changes a and creates b; variation B changes a again and also creates c."""
    (root / "a").write_bytes(b"base\n")
    ws.call("a", "A one\r\nA two\r\n")
    ws.call("b", "b from A\n")
    first = turn_variants.save_variant("s", "t", label="A", registry=ws.registry)
    ws.call("a", "B version\n")
    ws.call("b", "b from B\n")
    ws.call("c", "only in B\n")
    second = turn_variants.save_variant("s", "t", label="B", registry=ws.registry)
    return first["id"], second["id"]


A = {"a": b"A one\r\nA two\r\n", "b": b"b from A\n", "c": None}
B = {"a": b"B version\n", "b": b"b from B\n", "c": b"only in B\n"}


def test_agent_saves_during_one_turn_then_routes_flip_and_keep(ws, root):
    url = "/api/fs/undo/variants"
    key = {"session": "s", "turn": "t"}
    assert turn_activity.begin("s")
    try:
        ws.call("a", "one\r\n")
        busy = ws.post(url, json=key)
        assert busy.status_code == 409 and busy.json()["detail"]["code"] == "turn_running"
        first = ws.invoke("save_variation", label="A")
        ws.invoke("edit_file", project="p", path="a", old="one", new="two")
        second = ws.invoke("save_variation", label="B")
    finally:
        turn_activity.end("s")

    rows = ws.get(url, params=key).json()["variants"]
    ids = {row["label"]: row["id"] for row in rows}
    assert ids["A"] in first and ids["B"] in second
    assert ws.post(url + "/switch", json={**key, "variant": ids["A"]}).status_code == 200
    assert (root / "a").read_bytes() == b"one\r\n"
    assert ws.post(url + "/keep", json={**key, "variant": ids["B"]}).status_code == 200
    assert (root / "a").read_bytes() == b"two\r\n"


@pytest.mark.parametrize("action", ["", "/switch", "/keep"])
def test_turn_starting_after_the_first_check_is_refused_for_every_action(ws, root, monkeypatch, action):
    """The worker thread re-checks the busy signal for save as well as switch and keep."""
    first, _ = _two_variations(ws, root)
    before = _files(root, "a", "b", "c")
    checks = iter([False])
    monkeypatch.setattr(turn_activity, "is_active", lambda _session: next(checks, True))
    body = {"session": "s", "turn": "t", **({"variant": first} if action else {})}
    refused = ws.post("/api/fs/undo/variants" + action, json=body)
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "turn_running"
    assert _files(root, "a", "b", "c") == before
    assert len(turn_variants.list_variants("s", "t")["variants"]) == 3  # Original + A + B: nothing saved


@pytest.mark.parametrize("use_active", [False, True])
def test_keep_tool_targets_the_earlier_turn(ws, root, use_active):
    first, _ = _two_variations(ws, root)
    args = {"turn": "t"}
    if use_active:
        assert turn_variants.switch_variant("s", "t", first, registry=ws.registry).ok
    else:
        args["variant"] = first
    result = ws.invoke("keep_variation", "later", **args)
    assert "Kept" in result and _files(root, "a", "b", "c") == A
    assert turn_variants.list_variants("s", "t")["variants"] == []


def test_read_after_keep_sees_the_new_bytes(ws, root):
    first, _ = _two_variations(ws, root)
    read = {"project": "p", "path": "a"}
    keep = {"turn": "t", "variant": first}
    state = {"session_id": "s", "messages": [HumanMessage("Use this", id="later")]}
    for name, args in [("read_file", read), ("keep_variation", keep)]:
        result = ws.invoke(name, "later", **args)
        state["messages"].extend([
            AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}]),
            ToolMessage(content=result, tool_call_id=name),
        ])
    assert ws.read.invoke({**read, "state": state}) == "A one\r\nA two\r\n"


def test_variation_tools_require_a_writable_project(root):
    cfg = LangGraphConfig(filesystem_code_pane=True, filesystem_projects=[{"name": "p", "path": str(root)}])
    assert {"save_variation", "keep_variation"}.isdisjoint(t.name for t in build_fs_tools(cfg))


def test_variation_tools_recheck_live_permissions(ws, root, monkeypatch):
    first, _ = _two_variations(ws, root)
    cfg = LangGraphConfig(filesystem_projects=[{"name": "p", "path": str(root), "write": False}])
    monkeypatch.setattr("graph.plugins.host.HOST.config", lambda: cfg)
    assert "read-only" in ws.invoke("save_variation", label="C")
    assert "read-only" in ws.invoke("keep_variation", "later", turn="t", variant=first)
    assert _files(root, "a", "b", "c") == B

    cfg = LangGraphConfig(filesystem_projects=[{"name": "p", "path": str(root), "write": True, "no_delete": True}])
    assert "forbids deletes" in ws.invoke("keep_variation", "later", turn="t", variant=first)
    assert _files(root, "a", "b", "c") == B


def test_flip_back_and_forth_matches_each_variation_byte_for_byte(ws, root):
    first, second = _two_variations(ws, root)
    listed = turn_variants.list_variants("s", "t")
    assert [(row["label"], row["active"]) for row in listed["variants"]] == [
        ("Original", False), ("A", False), ("B", True),
    ]
    assert listed["variants"][1]["paths"] == ["a", "b"]  # c was first touched after A was saved

    for _ in range(2):
        result = turn_variants.switch_variant("s", "t", first, registry=ws.registry)
        assert result.ok and sorted(result.written) == ["a", "b", "c"]
        assert _files(root, "a", "b", "c") == A
        result = turn_variants.switch_variant("s", "t", second, registry=ws.registry)
        assert result.ok
        assert _files(root, "a", "b", "c") == B
    # Switching to the active variation writes nothing.
    assert turn_variants.switch_variant("s", "t", second, registry=ws.registry).written == []


def test_original_restores_created_and_deleted_files_without_undo(ws, root, monkeypatch):
    url = "/api/fs/undo/variants"
    key = {"session": "s", "turn": "t"}
    original = {**key, "variant": "original"}
    (root / "old").write_bytes(b"prior\r\n")
    monkeypatch.setattr("langgraph.types.interrupt", lambda _: True)
    ws.invoke("delete_file", project="p", path="old")
    ws.call("new", "created\n")
    saved = ws.post(url, json=key).json()["id"]

    assert ws.post(url + "/switch", json=original).status_code == 200
    assert _files(root, "new", "old") == {"new": None, "old": b"prior\r\n"}
    listed = ws.get(url, params=key).json()
    assert listed["active"] == "original" and listed["variants"][0]["active"]
    assert listed["variants"][0]["paths"] == ["new", "old"]
    refused = ws.post(url + "/keep", json=original)
    assert refused.status_code == 400 and refused.json()["detail"]["code"] == "bad_variant"
    assert ws.post(url + "/switch", json={**key, "variant": saved}).status_code == 200
    assert _files(root, "new", "old") == {"new": b"created\n", "old": None}


def test_operator_save_between_flips_is_a_conflict_that_changes_nothing(ws, root):
    first, second = _two_variations(ws, root)
    assert turn_variants.switch_variant("s", "t", first, registry=ws.registry).ok
    save_document(root, root / "b", "operator\n", revision(root / "b", "b from A\n"))
    before = _files(root, "a", "b", "c")

    result = turn_variants.switch_variant("s", "t", second, registry=ws.registry)
    assert not result.ok and result.written == []
    assert result.conflicts == [{"path": "b", "reason": "b changed after the turn."}]
    assert _files(root, "a", "b", "c") == before == {**A, "b": b"operator\n"}
    assert turn_variants.list_variants("s", "t")["active"] == first

    response = ws.post("/api/fs/undo/variants/switch", json={"session": "s", "turn": "t", "variant": second})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "conflict"
    assert _files(root, "a", "b", "c") == before


def test_intervening_operator_change_during_turn_blocks_variations(ws, root):
    ws.call("a", "one\n")
    ws.invoke("save_variation", label="A")
    save_document(root, root / "a", "operator\n", revision(root / "a", "one\n"))
    ws.invoke("edit_file", project="p", path="a", old="operator", new="operator and agent")
    assert "changed during the turn" in ws.invoke("save_variation", label="B")
    result = turn_variants.switch_variant("s", "t", "original", registry=ws.registry)
    assert result.conflicts == [{"path": "a", "reason": "a changed during the turn."}]
    assert (root / "a").read_bytes() == b"operator and agent\n"


@pytest.mark.parametrize(("action", "active"), [("switch", False), ("keep", False), ("keep", True)])
def test_failed_journal_write_restores_files_and_retains_both_copies(ws, root, monkeypatch, action, active):
    first, second = _two_variations(ws, root)
    key = {"session": "s", "turn": "t", "variant": second if active else first}

    def disk_full(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(turn_undo, "atomic_write", disk_full)
        response = ws.post(f"/api/fs/undo/variants/{action}", json=key)
    assert response.status_code == 500
    detail = response.json()["detail"]
    assert detail["code"] == "partial_failure" and "disk full" in detail["reason"]
    assert detail["written"] == detail["unknown"] == []
    assert sorted(detail["rolled_back"]) == ([] if active else ["a", "b", "c"])
    assert _files(root, "a", "b", "c") == B
    assert turn_variants.list_variants("s", "t")["active"] == second
    for variant, expected in [(first, A), (second, B)]:
        assert turn_variants.switch_variant("s", "t", variant, registry=ws.registry).ok
        assert _files(root, "a", "b", "c") == expected
    assert turn_restore.undo("s", ["t"], registry=ws.registry).ok
    assert turn_restore.redo("s", ["t"], registry=ws.registry).ok
    assert _files(root, "a", "b", "c") == B


def test_keep_active_refuses_operator_edit_and_preserves_the_set(ws, root):
    _, second = _two_variations(ws, root)
    save_document(root, root / "a", "operator\n", revision(root / "a", "B version\n"))
    result = ws.invoke("keep_variation", "later", turn="t", variant=second)
    assert "changed after the turn" in result
    assert (root / "a").read_bytes() == b"operator\n"
    assert turn_variants.list_variants("s", "t")["active"] == second


def test_cleanup_failure_after_journal_commit_keeps_files_in_sync(ws, root, monkeypatch):
    first, second = _two_variations(ws, root)

    def fail_cleanup(*args, **kwargs):
        raise OSError("cannot prune")

    with monkeypatch.context() as patch:
        patch.setattr(turn_undo, "_prune", fail_cleanup)
        assert turn_variants.switch_variant("s", "t", first, registry=ws.registry).ok
    assert turn_variants.list_variants("s", "t")["active"] == first
    assert _files(root, "a", "b", "c") == A
    assert turn_variants.switch_variant("s", "t", second, registry=ws.registry).ok


def test_unsaved_agent_edit_is_never_thrown_away(ws, root):
    first, _ = _two_variations(ws, root)
    ws.call("a", "unsaved agent edit\n")
    result = turn_variants.switch_variant("s", "t", first, registry=ws.registry)
    assert result.conflicts == [{"path": "a", "reason": "a changed since the variation was saved."}]
    assert (root / "a").read_bytes() == b"unsaved agent edit\n"


def test_keep_leaves_one_variation_and_undo_restores_the_pre_turn_state(ws, root):
    first, _ = _two_variations(ws, root)
    result = turn_variants.keep_variant("s", "t", first, registry=ws.registry)
    assert result.ok and _files(root, "a", "b", "c") == A
    assert turn_variants.list_variants("s", "t")["variants"] == []
    journal = instance_paths().store("turn-undo")
    assert not [f for f in journal.rglob("variant-*")]

    undone = turn_restore.undo("s", ["t"], registry=ws.registry)
    assert undone.ok, undone.conflicts
    assert _files(root, "a", "b", "c") == {"a": b"base\n", "b": None, "c": None}


@pytest.mark.parametrize("action", ["keep", "prune", "damaged"])
def test_private_variation_pictures_follow_the_set(ws, root, monkeypatch, action):
    data = BytesIO()
    Image.new("RGB", (8, 8), "blue").save(data, "JPEG")
    jpeg = base64.b64encode(data.getvalue()).decode()
    monkeypatch.setattr(plugin_services, "_SERVICES", {
        "agent_browser.preview_before": lambda project, root: ("binding", jpeg),
        "agent_browser.preview_variant": lambda project, root, edit: jpeg,
    })
    first, _ = _two_variations(ws, root)
    directory = turn_undo._directory("s", "t")
    pictures = list(directory.glob("variant-*.jpeg.b64"))
    assert len(pictures) == 2
    if os.name != "nt":
        assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in pictures)
    if action == "keep":
        assert turn_variants.keep_variant("s", "t", first, registry=ws.registry).ok
        assert _files(root, "a", "b", "c") == A
        assert directory.exists()
    elif action == "prune":
        monkeypatch.setattr(turn_undo, "_MAX_TURNS", 1)
        ws.call("d", "later", turn="other")
        assert not directory.exists()
    else:
        pictures[0].unlink()
        pictures[1].write_text("invalid JPEG")
        rows = turn_variants.list_variants("s", "t")["variants"]
        assert len(rows) == 3 and all("screenshot" not in row for row in rows)
        assert turn_variants.switch_variant("s", "t", first, registry=ws.registry).ok
        return
    assert not any(p.exists() for p in pictures)


def test_routes_list_save_switch_keep(ws, root):
    (root / "a").write_bytes(b"base\n")
    ws.call("a", "first\n")
    saved = ws.post("/api/fs/undo/variants", json={"session": "s", "turn": "t", "label": "one"})
    assert saved.status_code == 200, saved.text
    ws.call("a", "second\n")
    other = ws.post("/api/fs/undo/variants", json={"session": "s", "turn": "t"}).json()["id"]

    listed = ws.get("/api/fs/undo/variants", params={"session": "s", "turn": "t"})
    assert listed.status_code == 200 and "first" not in listed.text and "second" not in listed.text
    assert [row["id"] for row in listed.json()["variants"]] == ["original", saved.json()["id"], other]

    flip = ws.post("/api/fs/undo/variants/switch", json={"session": "s", "turn": "t", "variant": saved.json()["id"]})
    assert flip.status_code == 200 and flip.json()["written"] == ["a"]
    assert (root / "a").read_bytes() == b"first\n"
    keep = ws.post("/api/fs/undo/variants/keep", json={"session": "s", "turn": "t", "variant": other})
    assert keep.status_code == 200 and (root / "a").read_bytes() == b"second\n"

    missing = ws.post("/api/fs/undo/variants/switch", json={"session": "s", "turn": "t", "variant": other})
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "unknown_variant"
    nope = ws.get("/api/fs/undo/variants", params={"session": "s", "turn": "nope"})
    assert nope.status_code == 404 and nope.json()["detail"]["code"] == "unknown_turn"
    bad = ws.post("/api/fs/undo/variants/switch", json={"session": "s", "turn": "t"})
    assert bad.status_code == 400


def test_at_most_four_variations_and_none_for_an_undone_turn(ws, root):
    for n in range(turn_variants.MAX_VARIANTS):
        ws.call("a", f"v{n}\n")
        turn_variants.save_variant("s", "t", registry=ws.registry)
    with pytest.raises(turn_variants.VariantError, match="at most 4"):
        turn_variants.save_variant("s", "t", registry=ws.registry)
    rows = turn_variants.list_variants("s", "t")["variants"]
    assert len(rows) == 5 and rows[0]["id"] == "original"
    first = rows[1]["id"]
    assert turn_restore.undo("s", ["t"], registry=ws.registry).ok
    with pytest.raises(turn_variants.VariantError, match="undone"):
        turn_variants.switch_variant("s", "t", first, registry=ws.registry)
    assert not (root / "a").exists()


def test_secret_and_git_paths_are_never_stored_or_written(ws, root):
    secret = b"never in the journal\n"
    for name in (".env", ".git/config"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(secret)
    ws.call("a", "A\n")
    ws.call(".env", "agent secret A\n")
    ws.call(".git/config", "agent git A\n")
    first = turn_variants.save_variant("s", "t", registry=ws.registry)
    assert first["paths"] == ["a"]
    ws.call("a", "B\n")
    ws.call(".env", "agent secret B\n")
    turn_variants.save_variant("s", "t", registry=ws.registry)
    assert {row["path"] for row in turn_variants.list_variants("s", "t")["not_included"]} == {".env", ".git/config"}

    result = turn_variants.switch_variant("s", "t", first["id"], registry=ws.registry)
    assert result.ok and result.written == ["a"]
    assert (root / "a").read_bytes() == b"A\n"
    # The secret files keep whatever the agent last wrote: a variation never writes them.
    assert (root / ".env").read_bytes() == b"agent secret B\n"
    assert (root / ".git/config").read_bytes() == b"agent git A\n"
    for entry in instance_paths().store("turn-undo").rglob("*"):
        if entry.is_file():
            data = entry.read_bytes()
            assert b"agent secret" not in data and b"agent git" not in data and secret not in data


def test_tampered_secret_record_is_refused_before_any_write(ws, root, monkeypatch):
    (root / "a").write_bytes(b"base\n")
    ws.call("a", "A\n")
    first = turn_variants.save_variant("s", "t", registry=ws.registry)["id"]
    ws.call("a", "B\n")
    turn_variants.save_variant("s", "t", registry=ws.registry)
    # A fence that resolved the journal path onto Git metadata must never be written.
    real = ws.registry.resolve
    monkeypatch.setattr(ws.registry, "resolve", lambda project, rel: real(project, ".git/a"))
    result = turn_variants.switch_variant("s", "t", first, registry=ws.registry)
    assert result.written == [] and "secret-like path or Git metadata" in result.conflicts[0]["reason"]
    assert (root / "a").read_bytes() == b"B\n" and not (root / ".git").exists()
