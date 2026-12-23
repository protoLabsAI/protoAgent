"""``GET /api/fs/file`` — the console code pane's fenced, capped file read (ADR 0112).

Driven through a real FastAPI app over a real temp project; the fence is the same
``live_project_registry(cfg).resolve`` chokepoint ``read_file`` uses.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from graph.config import LangGraphConfig
from operator_api.browse_routes import register_browse_routes
from runtime.state import STATE
from tools import fs_view
from tools.fs_view import LINE_CUT_MARKER, MAX_LINE_CHARS, guess_language, read_window

pytestmark = pytest.mark.platform_sensitive

_needs_symlinks = pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")


@pytest.fixture(autouse=True)
def _unwired_host_config(monkeypatch):
    """The fs registry prefers the LIVE ``HOST.config`` seam over the config it was given;
    pin it unwired so a test elsewhere that wired it can't swap this module's projects."""
    from graph.plugins.host import HOST

    monkeypatch.setattr(HOST, "config", None)


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_bytes(b"one\ntwo\nthree\n")
    (root / ".env").write_bytes(b"API_KEY=hunter2\n")
    (root / ".env.example").write_bytes(b"API_KEY=\n")
    (tmp_path / "outside.txt").write_bytes(b"outside the fence\n")
    return root


@pytest.fixture
def client(monkeypatch, proj):
    cfg = LangGraphConfig(filesystem_code_pane=True, filesystem_projects=[{"name": "repo", "path": str(proj)}])
    monkeypatch.setattr(STATE, "graph_config", cfg, raising=False)
    app = FastAPI()
    register_browse_routes(app)
    return TestClient(app)


def _get(client, path, **params):
    return client.get("/api/fs/file", params={"project": "repo", "path": path, **params})


def test_reads_whole_small_file(client):
    r = _get(client, "src/app.py")
    assert r.status_code == 200
    body = r.json()
    assert body == {
        "project": "repo",
        "path": "src/app.py",
        "size": 14,
        "line_count": 3,
        "start": 1,
        "end": 3,
        "truncated": False,
        "language": "py",
        "binary": False,
        "text": "one\ntwo\nthree\n",
    }


def test_window_by_start_end(client):
    body = _get(client, "src/app.py", start=2, end=2).json()
    assert (body["start"], body["end"], body["text"], body["truncated"]) == (2, 2, "two\n", False)
    body = _get(client, "src/app.py", start=2, end=99).json()
    assert (body["end"], body["text"], body["truncated"]) == (3, "two\nthree\n", False)


def test_start_past_eof_is_bad_range(client):
    r = _get(client, "src/app.py", start=9)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_range"
    r = _get(client, "src/app.py", start=3, end=2)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_range"


def test_empty_file(client, proj):
    (proj / "empty.txt").write_bytes(b"")
    body = _get(client, "empty.txt").json()
    assert (body["line_count"], body["start"], body["end"], body["text"], body["truncated"]) == (0, 1, 0, "", False)


def test_crlf_preserved(client, proj):
    (proj / "win.txt").write_bytes(b"a\r\nb\r\nc")
    body = _get(client, "win.txt").json()
    assert body["text"] == "a\r\nb\r\nc"
    assert body["line_count"] == 3
    # A lone \r is NOT a line break (editors count \n) — unlike read_file's splitlines.
    (proj / "cr.txt").write_bytes(b"a\rb\n")
    assert _get(client, "cr.txt").json()["line_count"] == 1


@pytest.mark.parametrize("bad", ["../outside.txt", "src/../../outside.txt", "/etc/passwd", "~/x"])
def test_fence_escape_is_bad_path(client, bad):
    r = _get(client, bad)
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "bad_path"
    assert "outside the fence" not in r.text


@_needs_symlinks
def test_symlink_out_of_root_is_bad_path(client, proj, tmp_path):
    (proj / "sneaky.txt").symlink_to(tmp_path / "outside.txt")
    r = _get(client, "sneaky.txt")
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_path"
    assert "outside the fence" not in r.text


@_needs_symlinks
def test_symlink_to_a_secret_inside_root_is_denied(client, proj):
    (proj / "notes.txt").symlink_to(proj / ".env")
    r = _get(client, "notes.txt")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "denied"
    assert "hunter2" not in r.text


def test_unknown_project_is_bad_path(client):
    r = client.get("/api/fs/file", params={"project": "nope", "path": "src/app.py"})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_path"


def test_secret_denied_even_when_missing(client):
    for rel in [".env", "deploy/id_rsa", "nope/.env.local"]:
        r = _get(client, rel)
        assert r.status_code == 403, rel
        assert r.json()["detail"]["code"] == "denied"
        assert "reason" in r.json()["detail"]
    assert "hunter2" not in _get(client, ".env").text


@pytest.mark.parametrize("path", ["secrets.json", "src/secrets.toml"])
def test_secret_config_files_always_return_plain_404(writable, proj, path):
    assert _get(writable, path).status_code == 404
    (proj / path).write_text("private")
    for response in (_get(writable, path), _save(writable, path, create=True)):
        assert (response.status_code, response.text) == (404, "Not found\n")
    assert not writable.get("/api/fs/explore", params={"project": "repo", "query": "private"}).json()["entries"]


def test_env_example_is_allowed(client):
    r = _get(client, ".env.example")
    assert r.status_code == 200 and r.json()["language"] == "dotenv"


def test_missing_is_404_and_directory_is_400(client):
    r = _get(client, "src/nope.py")
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found"
    r = _get(client, "src")
    assert r.status_code == 400 and r.json()["detail"]["code"] == "not_a_file"


def test_binary_returns_metadata_only(client, proj):
    data = b"\x89PNG\r\n\x1a\n\x00\x00\x00binary"
    (proj / "logo.png").write_bytes(data)
    body = _get(client, "logo.png").json()
    assert body["binary"] is True and body["text"] is None
    assert body["size"] == len(data) and body["path"] == "logo.png"


def test_filesystem_disabled_means_no_code_pane(monkeypatch, proj):
    cfg = LangGraphConfig(
        filesystem_enabled=False, filesystem_code_pane=True, filesystem_projects=[{"name": "repo", "path": str(proj)}]
    )
    monkeypatch.setattr(STATE, "graph_config", cfg, raising=False)
    app = FastAPI()
    register_browse_routes(app)
    r = TestClient(app).get("/api/fs/file", params={"project": "repo", "path": "src/app.py"})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "disabled"


def test_runtime_status_reports_the_code_pane_toolset():
    """The console hides/shows the pane by ``/api/runtime/status`` ``code_pane.enabled``."""
    from operator_api.runtime import build_runtime_status

    def status(**kw):
        return build_runtime_status(config=LangGraphConfig(**kw), setup_complete=True, graph_loaded=True)

    assert status()["code_pane"] == {"enabled": False}
    assert status(filesystem_code_pane=True)["code_pane"] == {"enabled": True}
    assert status(filesystem_code_pane=True, filesystem_enabled=False)["code_pane"] == {"enabled": False}
    assert build_runtime_status(config=None, setup_complete=True, graph_loaded=False)["code_pane"] == {"enabled": False}


def test_code_pane_off_by_default_is_404_disabled(monkeypatch, proj):
    """The code pane is an opt-in toolset (``filesystem.code_pane``, default off): off,
    the route answers 404 ``disabled`` before touching the fence — a real file included."""
    cfg = LangGraphConfig(filesystem_projects=[{"name": "repo", "path": str(proj)}])
    assert cfg.filesystem_code_pane is False
    monkeypatch.setattr(STATE, "graph_config", cfg, raising=False)
    app = FastAPI()
    register_browse_routes(app)
    c = TestClient(app)
    r = c.get("/api/fs/file", params={"project": "repo", "path": "src/app.py"})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "disabled"
    # Flipping the LIVE config (a hot-reloaded settings save) turns it on — no restart.
    on = LangGraphConfig(filesystem_code_pane=True, filesystem_projects=cfg.filesystem_projects)
    monkeypatch.setattr(STATE, "graph_config", on, raising=False)
    assert c.get("/api/fs/file", params={"project": "repo", "path": "src/app.py"}).status_code == 200


# ── caps ──────────────────────────────────────────────────────────────────────


def test_long_line_is_cut_with_marker(client, proj):
    (proj / "min.js").write_bytes(b"x" * (MAX_LINE_CHARS * 10) + b"\r\nnext\n")
    body = _get(client, "min.js").json()
    first, second = body["text"].split("\r\n", 1)
    assert first == "x" * MAX_LINE_CHARS + LINE_CUT_MARKER
    assert second == "next\n"
    assert body["truncated"] is True and body["line_count"] == 2


def test_line_count_cap_and_paging(client, proj, monkeypatch):
    monkeypatch.setattr(fs_view, "MAX_LINES", 10)
    (proj / "big.txt").write_bytes(b"".join(f"L{i}\n".encode() for i in range(1, 26)))
    body = _get(client, "big.txt").json()
    assert (body["start"], body["end"], body["line_count"], body["truncated"]) == (1, 10, 25, True)
    assert body["text"].startswith("L1\n") and body["text"].endswith("L10\n")
    page = _get(client, "big.txt", start=body["end"] + 1).json()
    assert (page["start"], page["end"], page["truncated"]) == (11, 20, True)
    last = _get(client, "big.txt", start=21).json()
    assert (last["end"], last["truncated"]) == (25, False)
    # Explicitly asking for more than the cap is truncated too.
    assert _get(client, "big.txt", start=1, end=25).json()["truncated"] is True


def test_byte_cap_ends_on_a_line_and_pages(client, proj, monkeypatch):
    monkeypatch.setattr(fs_view, "MAX_RESPONSE_BYTES", 100)
    (proj / "wide.txt").write_bytes(b"".join((f"{i:02d}" + "y" * 37 + "\n").encode() for i in range(10)))  # 40B lines
    body = _get(client, "wide.txt").json()
    assert (body["end"], body["truncated"], len(body["text"])) == (2, True, 80)
    assert _get(client, "wide.txt", start=3).json()["start"] == 3


def test_huge_single_line_still_returns_one_line(tmp_path, monkeypatch):
    monkeypatch.setattr(fs_view, "MAX_RESPONSE_BYTES", 10)
    p = tmp_path / "f"
    p.write_bytes(b"z" * 50 + b"\nsecond\n")
    win = read_window(p)
    assert win.end == 1 and win.text == "z" * 50 + "\n" and win.truncated


def test_chunk_boundaries_do_not_split_lines_or_crlf(tmp_path, monkeypatch):
    monkeypatch.setattr(fs_view, "_CHUNK", 3)
    p = tmp_path / "f"
    p.write_bytes(b"ab\r\ncdef\r\ng\n\nh")
    win = read_window(p)
    assert win.text == "ab\r\ncdef\r\ng\n\nh" and win.line_count == 5
    assert read_window(p, 2, 3).text == "cdef\r\ng\n"


def test_invalid_utf8_is_replaced_not_fatal(client, proj):
    (proj / "latin.txt").write_bytes(b"caf\xe9\n")
    assert _get(client, "latin.txt").json()["text"] == "caf�\n"


@pytest.mark.parametrize(
    "name,lang",
    [
        ("a.ts", "ts"),
        ("a.tsx", "tsx"),
        ("x/y.PY", "py"),
        ("Dockerfile", "docker"),
        ("Makefile", "make"),
        ("README.md", "md"),
        ("c.yml", "yaml"),
        ("noext", "text"),
        (".gitignore", "gitignore"),
        ("weird.zzz", "text"),
    ],
)
def test_guess_language(name, lang):
    assert guess_language(name) == lang


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs")
def test_fifo_is_not_a_file_and_never_blocks(client, proj):
    """Opening a FIFO for read blocks until a writer appears — the route must refuse it
    without ever opening it (a worker thread stuck forever per request)."""
    os.mkfifo(proj / "pipe")
    r = _get(client, "pipe")
    assert r.status_code == 400 and r.json()["detail"]["code"] == "not_a_file"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs")
def test_open_regular_refuses_a_fifo_without_blocking(tmp_path):
    """The race CodeRabbit flagged: even if a caller's is_file() check passed and the path
    was then swapped for a FIFO, the open itself must neither block nor read it."""
    from tools.fs_view import NotARegularFile, open_regular

    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(NotARegularFile):
        open_regular(tmp_path / "pipe")


@_needs_symlinks
def test_open_regular_refuses_a_final_symlink(tmp_path):
    from tools.fs_view import open_regular

    (tmp_path / "real").write_bytes(b"x")
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(OSError):
        open_regular(tmp_path / "link")


@pytest.mark.parametrize("params", [{"start": "abc"}, {"end": "x"}, {"start": "1.5"}, {"start": "1", "end": "two"}])
def test_non_numeric_range_is_bad_range_not_422(client, params):
    r = _get(client, "src/app.py", **params)
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "bad_range" and "reason" in r.json()["detail"]


def test_blank_range_params_mean_defaults(client):
    body = _get(client, "src/app.py", start="", end="").json()
    assert (body["start"], body["end"]) == (1, 3)


@pytest.fixture
def writable(client, proj, monkeypatch):
    monkeypatch.setattr(STATE.graph_config, "filesystem_projects", [{"name": "repo", "path": str(proj), "write": True}])
    return client


def _save(client, path, text="", **kwargs):
    return client.post("/api/fs/file", json={"project": "repo", "path": path, "text": text, **kwargs})


def test_create_and_save_rejects_stale_tabs(writable, proj):
    path = "src/new.py"
    created = _save(writable, path, create=True)
    assert created.status_code == 200
    assert _save(writable, path, create=True).status_code == 409
    first = _get(writable, path).json()["revision"]
    saved = _save(writable, path, "a\r\nb\r\n", revision=first)
    assert saved.status_code == 200
    assert saved.json()["revision"] == _get(writable, path).json()["revision"]
    assert _save(writable, path, "stale", revision=first).status_code == 409
    assert (proj / path).read_bytes() == b"a\r\nb\r\n"


def test_read_only_and_disabled_cannot_save(client, monkeypatch):
    assert _save(client, "src/app.py", revision="bad").status_code == 403
    monkeypatch.setattr(STATE.graph_config, "filesystem_code_pane", False)
    assert _save(client, "new", create=True).status_code == 404
    assert client.get("/api/fs/explore?project=repo").status_code == 404


@pytest.mark.parametrize("path,status", [("../outside.txt", 400), (".env", 403), (".git/config", 403), ("missing/a", 400)])
def test_create_is_fenced(writable, path, status):
    assert _save(writable, path, create=True).status_code == status


@pytest.mark.parametrize("data", [b"bad\xff", b"\x00", b"a\r\nb\n", b"x" * (MAX_LINE_CHARS + 1)])
def test_lossy_previews_never_authorize_replacement(writable, proj, data):
    path = "src/app.py"
    first = _get(writable, path).json()["revision"]
    (proj / path).write_bytes(data)
    assert "revision" not in _get(writable, path).json()
    assert _save(writable, path, "replacement", revision=first).status_code == 409
    assert (proj / path).read_bytes() == data


def test_explorer_searches_paths_and_lines_inside_project(writable):
    def explore(**params):
        return writable.get("/api/fs/explore", params={"project": "repo", **params}).json()

    assert explore()["entries"] == [{"path": "src", "kind": "dir"}, {"path": ".env.example", "kind": "file"}]
    assert explore(query="TWO")["entries"] == [{"path": "src/app.py", "kind": "file", "line": 2, "preview": "two"}]
    assert explore(query="app.py")["entries"] == explore(path="src")["entries"]
    assert not explore(query="hunter2")["entries"]


@_needs_symlinks
def test_explorer_skips_links_and_save_refuses_retargeted_file(writable, proj):
    path = "src/app.py"
    token = _get(writable, path).json()["revision"]
    (proj / path).unlink()
    (proj / path).symlink_to(proj / ".env")
    result = writable.get("/api/fs/explore?project=repo&path=src").json()
    assert result["entries"] == []
    assert _save(writable, path, "oops", revision=token).status_code == 403


@_needs_symlinks
def test_save_stays_in_pinned_folder_if_parent_is_swapped(writable, proj, monkeypatch):
    from tools import code_workspace

    path = "src/app.py"
    base = _get(writable, path).json()["revision"]
    outside = proj.parent / "outside"
    outside.mkdir()
    (outside / "app.py").write_bytes(b"untouched")
    write = code_workspace._write_text_verbatim

    def swap_then_write(*args, **kwargs):
        (proj / "src").rename(proj / "original")
        (proj / "src").symlink_to(outside, target_is_directory=True)
        return write(*args, **kwargs)

    monkeypatch.setattr(code_workspace, "_write_text_verbatim", swap_then_write)
    _save(writable, path, "edited", revision=base)
    assert (outside / "app.py").read_bytes() == b"untouched"
    assert list(outside.iterdir()) == [outside / "app.py"]


@pytest.mark.skipif(os.name == "nt", reason="Windows can limit the total path length")
def test_can_save_near_maximum_filename(writable, proj):
    name = "x" * 250
    base = _save(writable, name, create=True).json()["revision"]
    assert _save(writable, name, "edited", revision=base).status_code == 200
    assert (proj / name).read_bytes() == b"edited"


@pytest.mark.skipif(os.name == "nt", reason="POSIX search permissions")
def test_read_and_edit_through_traverse_only_parent(writable, proj):
    proj.chmod(0o111)
    try:
        base = _get(writable, "src/app.py").json()["revision"]
        assert _save(writable, "src/app.py", "edited", revision=base).status_code == 200
        assert writable.get("/api/fs/explore?project=repo&path=src").json()["entries"]
    finally:
        proj.chmod(0o755)


@pytest.mark.parametrize("body", [b"", b"[1]", b"{"])
def test_invalid_save_body_uses_fs_errors(writable, body):
    result = writable.post("/api/fs/file", content=body, headers={"content-type": "application/json"})
    assert result.status_code == 400
    assert result.json()["detail"]["code"] == "bad_request"


def test_missing_parent_is_a_bad_path_or_a_save_conflict(writable, proj):
    base = _get(writable, "src/app.py").json()["revision"]
    (proj / "src").rename(proj / "renamed")
    assert _save(writable, "src/app.py", "edit", revision=base).status_code == 409
    assert _save(writable, "src/new.py", create=True).json()["detail"]["code"] == "bad_path"
