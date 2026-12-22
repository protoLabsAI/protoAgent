"""Restore files after a command removes or moves their parent directories."""

import os
import shutil
from collections import OrderedDict

import pytest
from langchain_core.messages import HumanMessage

from graph.config import LangGraphConfig
from tools import fs_tools, turn_capture, turn_restore, turn_undo, turn_variants

pytestmark = pytest.mark.platform_sensitive

FILES = {"A.tsx": b"first\r\nsecond\r\n", "ui/B.tsx": "café\n".encode(), "ui/C.tsx": b""}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "project"
    root.mkdir()
    monkeypatch.setattr(turn_undo, "_MEMORY", {})
    monkeypatch.setattr(turn_capture, "_indexes", OrderedDict())
    monkeypatch.setattr("graph.fs_changes.publish_fs_changed", lambda *a, **k: True)
    return fs_tools.ProjectRegistry([fs_tools.Project("p", root, write=True)])


async def _command(registry, action):
    state = {"session_id": "s", "messages": [HumanMessage("edit", id="t")]}

    async def run():
        action()
        return 0

    await turn_capture.run(state, registry, "p", run)


def _populate(folder):
    (folder / "ui").mkdir(parents=True)
    for name, data in FILES.items():
        (folder / name).write_bytes(data)


def _files(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("move", [False, True], ids=["delete", "move"])
async def test_undo_redo_nested_folder(registry, move):
    root = registry.get("p").root
    src, dest = root / "comp", root / "components"
    _populate(src)
    await _command(registry, lambda: src.rename(dest) if move else shutil.rmtree(src))

    assert turn_restore.undo("s", ["t"], registry=registry).ok
    assert _files(src) == FILES and not _files(dest)
    if move:
        # Redo must work even if the empty destination folders have also gone.
        shutil.rmtree(dest)
    assert turn_restore.redo("s", ["t"], registry=registry).ok
    assert not _files(src) and _files(dest) == (FILES if move else {})


async def _variations(registry, folder):
    await _command(registry, lambda: _populate(folder))
    one = turn_variants.save_variant("s", "t", label="One", registry=registry)
    await _command(registry, lambda: shutil.rmtree(folder))
    two = turn_variants.save_variant("s", "t", label="Two", registry=registry)
    return one["id"], two["id"]


async def test_switch_and_keep_missing_folder(registry):
    folder = registry.get("p").root / "comp"
    one, two = await _variations(registry, folder)
    assert turn_variants.switch_variant("s", "t", one, registry=registry).ok
    assert _files(folder) == FILES
    assert turn_variants.switch_variant("s", "t", two, registry=registry).ok
    assert not _files(folder)
    shutil.rmtree(folder)
    assert turn_variants.keep_variant("s", "t", one, registry=registry).ok
    assert _files(folder) == FILES
    assert not turn_variants.list_variants("s", "t")["variants"]


async def test_failed_keep_removes_created_folders(registry, monkeypatch):
    folder = registry.get("p").root / "comp"
    one, two = await _variations(registry, folder)

    def fail(*args, **kwargs):
        raise OSError("journal full")

    monkeypatch.setattr(turn_undo, "atomic_write", fail)
    result = turn_variants.keep_variant("s", "t", one, registry=registry)
    assert "journal full" in result.error and not folder.exists()
    assert turn_variants.list_variants("s", "t")["active"] == two


@pytest.mark.parametrize("concurrent_file", [False, True])
async def test_failed_write_removes_only_new_empty_folders(registry, monkeypatch, concurrent_file):
    base = registry.get("p").root / "existing"
    folder = base / "comp"
    _populate(folder)
    await _command(registry, lambda: shutil.rmtree(folder))
    write = turn_restore._write

    def fail_last(plan):
        if plan.display.endswith("C.tsx"):
            if concurrent_file:
                (folder / "other").write_bytes(b"keep")
            raise OSError("disk full")
        write(plan)

    monkeypatch.setattr(turn_restore, "_write", fail_last)
    result = turn_restore.undo("s", ["t"], registry=registry)
    assert "disk full" in result.error and not result.unknown
    assert base.is_dir() and not (folder / "ui").exists()
    if concurrent_file:
        assert _files(folder) == {"other": b"keep"}
    else:
        assert not folder.exists()


@pytest.mark.skipif(os.name == "nt", reason="Symlinks require privileges on Windows")
@pytest.mark.parametrize("outside", [False, True])
async def test_restore_refuses_replacement_directory_link(registry, outside):
    root = registry.get("p").root
    folder = root / "comp"
    _populate(folder)
    await _command(registry, lambda: shutil.rmtree(folder))
    other = (root.parent if outside else root) / "other"
    other.mkdir()
    folder.symlink_to(other, target_is_directory=True)
    result = turn_restore.undo("s", ["t"], registry=registry)
    assert result.conflicts and not list(other.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="Symlinks require privileges on Windows")
async def test_link_swapped_in_during_mkdir_cannot_redirect_nested_creation(registry, monkeypatch):
    root = registry.get("p").root
    folder, outside = root / "comp", root.parent / "outside"
    outside.mkdir()
    _populate(folder)
    await _command(registry, lambda: shutil.rmtree(folder))
    mkdir = os.mkdir

    def swap(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if path == "comp":
            folder.rename(root / "moved")
            folder.symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr(os, "mkdir", swap)
    result = turn_restore.undo("s", ["t"], ["comp/ui/B.tsx"], registry=registry)
    assert not result.ok and folder.is_symlink()
    assert not list(outside.iterdir())


async def test_file_in_place_of_folder_names_the_blocker(registry):
    folder = registry.get("p").root / "comp"
    one, _ = await _variations(registry, folder)
    folder.write_bytes(b"keep me")
    switch = turn_variants.switch_variant("s", "t", one, registry=registry)
    undo = turn_restore.undo("s", ["t"], registry=registry)
    for result in (switch, undo):
        assert any("comp is now a file" in c["reason"] and "comp/ui/B.tsx" in c["reason"]
                   for c in result.conflicts)
    assert folder.read_bytes() == b"keep me"


@pytest.mark.parametrize("protected", [".git", ".ssh", ".env.local", "private.pem"])
def test_restore_never_creates_protected_parent(registry, protected):
    root = registry.get("p").root
    name = f"nested/{protected}/file"
    target = root / name
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    state = {"session_id": "s", "messages": [HumanMessage("edit", id="t")]}
    with turn_undo.record_write(state, registry, "p", name, target, None):
        target.unlink()
    shutil.rmtree(root / "nested")
    result = turn_restore.undo("s", ["t"], registry=registry)
    assert not result.restored and not (root / "nested").exists()


@pytest.mark.parametrize("pane", [False, True])
def test_variation_tools_follow_code_pane(tmp_path, pane):
    config = LangGraphConfig(
        filesystem_code_pane=pane,
        filesystem_projects=[{"name": "p", "path": str(tmp_path), "write": True}],
    )
    offered = {tool.name for tool in fs_tools.build_fs_tools(config)}
    variations = {"save_variation", "keep_variation"}
    assert offered & variations == (variations if pane else set())
