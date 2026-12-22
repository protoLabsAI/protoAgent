"""Variations of one turn (tools.turn_variants): real file tools, a real journal, real files."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage

from graph.config import LangGraphConfig
from infra.paths import instance_paths
from operator_api.browse_routes import register_browse_routes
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
        filesystem_projects=[{"name": "p", "path": str(root), "write": True}],
    )
    monkeypatch.setattr(STATE, "graph_config", cfg, raising=False)
    tools = {tool.name: tool for tool in build_fs_tools(cfg)}

    def call(path, content, turn="t"):
        state = {"session_id": "s", "messages": [HumanMessage("edit", id=turn)]}
        return tools["write_file"].invoke({"project": "p", "path": path, "content": content, "state": state})

    app = FastAPI()
    register_browse_routes(app)
    client = TestClient(app)
    client.call = call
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


def test_flip_back_and_forth_matches_each_variation_byte_for_byte(ws, root):
    first, second = _two_variations(ws, root)
    listed = turn_variants.list_variants("s", "t")
    assert [(row["label"], row["active"]) for row in listed["variants"]] == [("A", False), ("B", True)]
    assert listed["variants"][0]["paths"] == ["a", "b"]  # c was first touched after A was saved

    for _ in range(2):
        result = turn_variants.switch_variant("s", "t", first, registry=ws.registry)
        assert result.ok and sorted(result.written) == ["a", "b", "c"]
        assert _files(root, "a", "b", "c") == A
        result = turn_variants.switch_variant("s", "t", second, registry=ws.registry)
        assert result.ok
        assert _files(root, "a", "b", "c") == B
    # Switching to the active variation writes nothing.
    assert turn_variants.switch_variant("s", "t", second, registry=ws.registry).written == []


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


def test_routes_list_save_switch_keep(ws, root):
    (root / "a").write_bytes(b"base\n")
    ws.call("a", "first\n")
    saved = ws.post("/api/fs/undo/variants", json={"session": "s", "turn": "t", "label": "one"})
    assert saved.status_code == 200, saved.text
    ws.call("a", "second\n")
    other = ws.post("/api/fs/undo/variants", json={"session": "s", "turn": "t"}).json()["id"]

    listed = ws.get("/api/fs/undo/variants", params={"session": "s", "turn": "t"})
    assert listed.status_code == 200 and "first" not in listed.text and "second" not in listed.text
    assert [row["id"] for row in listed.json()["variants"]] == [saved.json()["id"], other]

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
    first = turn_variants.list_variants("s", "t")["variants"][0]["id"]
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
