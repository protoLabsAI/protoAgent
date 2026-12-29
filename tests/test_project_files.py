"""Snapshots of a project and all-or-nothing writes back into it (tools/project_files.py)."""

import errno
import os

import langgraph.types
import pytest

from graph.config import LangGraphConfig
from graph.plugins.host import HOST
from tools import project_files as pf
from tools import turn_restore, turn_undo
from tools.fs_tools import live_project_registry

pytestmark = pytest.mark.platform_sensitive


@pytest.fixture
def root(tmp_path, monkeypatch):
    # A Windows temp folder is inside the real ~/AppData, which new projects rightly refuse.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    path = tmp_path.resolve() / "app"
    path.mkdir()
    cfg = LangGraphConfig(filesystem_enabled=True, filesystem_projects=[{"name": "app", "path": str(path), "write": True}])
    monkeypatch.setattr(HOST, "config", lambda: cfg)
    monkeypatch.setattr(HOST, "apply_settings", None)
    return path


STATE = pf.journal_state("swarm-1", "save-1")


def undo():
    return turn_restore.undo("swarm-1", ["save-1"], None, registry=live_project_registry())


def test_a_snapshot_expands_folders_and_leaves_out_secrets(root):
    (root / "src").mkdir()
    (root / "src/a.ts").write_text("a")
    (root / "src/.env").write_text("KEY=1")
    (root / "src/pic.png").write_bytes(b"\0\1")
    (root / "node_modules").mkdir()
    (root / "node_modules/x.js").write_text("x")
    (root / "src/old.txt").write_bytes("caf\u00e9".encode("latin-1"))
    assert pf.read_files("app", ["src"], limit=100) == {"src/a.ts": "a"}
    with pytest.raises(pf.ProjectFilesError, match="not a UTF-8"):
        pf.read_files("app", ["src/old.txt"], limit=100)
    (root / "src/old.txt").unlink()
    with pytest.raises(pf.ProjectFilesError, match="Unknown project"):
        pf.write_files(STATE, "gone", {})
    assert pf.list_files("app", limit=100) == [{"path": "src/a.ts", "size": 1}]
    for path, says in {"src/.env": "secret", "../x": "escapes", "gone.ts": "No such file", "src/pic.png": "not a text file"}.items():
        with pytest.raises(pf.ProjectFilesError, match=says):
            pf.read_files("app", [path], limit=100)
    (root / "big.txt").write_text("x" * 101)
    with pytest.raises(pf.ProjectFilesError, match="more than 100"):
        pf.read_files("app", ["big.txt"], limit=100)


def test_a_link_cannot_expose_a_secret(root):
    (root / ".env").write_text("KEY=1")
    try:
        (root / "notes.txt").symlink_to(root / ".env")
    except OSError:
        pytest.skip("no symlinks")
    with pytest.raises(pf.ProjectFilesError, match="secret"):
        pf.read_files("app", ["notes.txt"], limit=100)
    assert pf.list_files("app", limit=100) == []
    with pytest.raises(pf.ProjectFilesError, match="secret"):
        pf.write_files(STATE, "app", {"notes.txt": "x"}, replace=True)


def test_a_save_can_be_undone_byte_for_byte(root):
    (root / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    known = {"a.txt": {pf.digest("one\ntwo\n")}}
    done = pf.write_files(STATE, "app", {"a.txt": "one\nnew\n", "deep/b.txt": "b"}, known=known)
    assert done == {"created": ["deep/b.txt"], "changed": ["a.txt"], "unchanged": []}
    assert (root / "a.txt").read_bytes() == b"one\r\nnew\r\n"  # a CRLF file stays CRLF
    result = undo()
    assert not result.conflicts and (root / "a.txt").read_bytes() == b"one\r\ntwo\r\n" and not (root / "deep/b.txt").exists()


@pytest.mark.parametrize("now", ["edited", None])
def test_a_file_that_moved_on_stops_the_whole_save(root, now):
    if now:
        (root / "a.txt").write_text(now)
    known = {"a.txt": {pf.digest("start")}}
    with pytest.raises(pf.FilesChanged) as caught:
        pf.write_files(STATE, "app", {"b.txt": "b", "a.txt": "mine"}, known=known)
    assert caught.value.paths == ["a.txt"] and not (root / "b.txt").exists()
    assert turn_undo.list_turns("swarm-1") == []
    pf.write_files(STATE, "app", {"b.txt": "b", "a.txt": "mine"}, known=known, replace=True)
    assert (root / "a.txt").read_text() == "mine"
    undo()
    assert ((root / "a.txt").read_text() if now else None) == now


def test_an_unknown_existing_file_is_never_replaced_silently(root):
    (root / "index.html").write_text("theirs")
    with pytest.raises(pf.FilesChanged):
        pf.write_files(STATE, "app", {"index.html": "mine"})
    assert pf.write_files(STATE, "app", {"index.html": "theirs"})["unchanged"] == ["index.html"]


def test_a_failed_write_puts_everything_back(root, monkeypatch):
    (root / "a.txt").write_text("start")
    write = pf._write_text_verbatim

    def full(target, text, **kw):
        if target.name == "b.txt":
            raise OSError(errno.ENOSPC, "No space left on device")
        write(target, text, **kw)

    monkeypatch.setattr(pf, "_write_text_verbatim", full)
    with pytest.raises(pf.ProjectFilesError, match="Nothing was changed"):
        pf.write_files(STATE, "app", {"a.txt": "mine", "new/b.txt": "b"}, known={"a.txt": {pf.digest("start")}})
    assert (root / "a.txt").read_text() == "start" and os.listdir(root) == ["a.txt"]


def test_read_only_projects_and_refused_approval_write_nothing(root, monkeypatch):
    (root / "a.txt").write_text("start")
    known = {"a.txt": {pf.digest("start")}}
    HOST.config().filesystem_write_requires_approval = True
    asked = []
    monkeypatch.setattr(langgraph.types, "interrupt", lambda card: asked.append(card) or "denied")
    with pytest.raises(pf.ProjectFilesError, match="declined"):
        pf.write_files(STATE, "app", {"a.txt": "mine", "b.txt": "b"}, known=known, approve=pf.approval_gate("app"))
    assert [card["detail"] for card in asked] == ["a.txt"] and os.listdir(root) == ["a.txt"]
    HOST.config().filesystem_projects[0]["write"] = False
    with pytest.raises(pf.ProjectFilesError, match="read-only"):
        pf.write_files(STATE, "app", {"b.txt": "b"})


async def test_a_new_project_is_registered_once_it_exists(root, tmp_path, monkeypatch):
    seen = []

    def apply(patch):
        patch = patch(HOST.config())
        seen.append(patch)
        HOST.config().projects = patch["projects"]
        HOST.config().filesystem_projects = patch.get("filesystem", {}).get("projects", HOST.config().filesystem_projects)
        return True, []

    monkeypatch.setattr(HOST, "apply_settings", apply)
    target = tmp_path.resolve() / "code/reader"
    assert await pf.create_project(str(target), "Reader") == {"name": "Reader", "path": str(target)}
    assert target.is_dir() and seen[0]["projects"][-1]["write"] is True
    assert {"name": "Reader", "path": str(target), "write": True} in pf.projects()
    for path, name, says in [(str(tmp_path / "other"), "Reader", "already a project"), (str(root), "Two", None),
                             ("relative", "Three", "full path"), (os.path.expanduser("~"), "Home", "can't be used")]:
        (root / "x.txt").write_text("x")
        with pytest.raises(pf.ProjectFilesError, match=says or "already has something"):
            await pf.create_project(path, name)


async def test_a_refused_registration_leaves_no_folder(root, tmp_path, monkeypatch):
    monkeypatch.setattr(HOST, "apply_settings", lambda patch: (False, ["disk full"]))
    with pytest.raises(pf.ProjectFilesError, match="disk full"):
        await pf.create_project(str(tmp_path / "new"), "New")
    assert not (tmp_path / "new").exists()
