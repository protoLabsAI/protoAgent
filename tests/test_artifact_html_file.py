"""An HTML page saved with save_file_artifact renders in the panel, not as its source text.

The field case: an agent wrote a 75 KB single-file page to disk (too big to send inline to
show_artifact) and saved it with save_file_artifact, which stored a clipped text preview — the
operator saw source code, not the page. Now the save stamps ``file.html = {render, reason}`` and,
when it may render, stores the WHOLE page as the version's code; the panel renders that through
the same builder and sandbox as an ``html`` artifact. A linked file stays a text preview.
"""

from __future__ import annotations

import json

import pytest

from tests.test_artifact_linked import _fence
from tests.test_artifact_plugin import _arts, _load
from tests.test_artifact_slides import _js, _js_function, _node

PAGE = "<!DOCTYPE html><html><body><h1>Earth</h1><script>/*" + "x" * (70 * 1024) + "*/</script></body></html>"


def test_an_html_file_saves_whole_and_stamps_render(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    f = tmp_path / "earth.html"
    f.write_text(PAGE, encoding="utf-8")
    out = art.save_file_artifact.invoke({"path": str(f)})
    assert "rendered as a page" in out
    v = _arts(art)[0]["versions"][0]
    assert v["file"]["html"] == {"render": True, "reason": ""}
    # Over the 64 KB preview clip, yet stored whole: the panel renders from this text.
    assert v["code"] == PAGE


def test_a_page_over_the_rendered_cap_keeps_the_text_preview(monkeypatch, tmp_path):
    monkeypatch.setenv("ARTIFACT_MAX_CODE_KB", "16")
    art = _load(monkeypatch, tmp_path)
    f = tmp_path / "big.htm"
    f.write_text(PAGE, encoding="utf-8")
    out = art.save_file_artifact.invoke({"path": str(f)})
    assert "not a rendered page" in out and "over the 16 KB limit" in out
    v = _arts(art)[0]["versions"][0]
    assert v["file"]["html"]["render"] is False
    assert len(v["code"].encode()) < len(PAGE)  # the clipped preview, as before


def test_a_non_utf8_page_keeps_the_text_preview(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    f = tmp_path / "latin.html"
    f.write_bytes(b"<html><body>caf\xe9</body></html>")
    art.save_file_artifact.invoke({"path": str(f)})
    assert _arts(art)[0]["versions"][0]["file"]["html"] == {"render": False, "reason": "the page isn't UTF-8 text"}


def test_other_text_files_get_no_html_verdict(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    f = tmp_path / "notes.txt"
    f.write_text("<html>not a page</html>", encoding="utf-8")
    art.save_file_artifact.invoke({"path": str(f)})
    assert "html" not in _arts(art)[0]["versions"][0]["file"]


def test_a_linked_page_is_not_rendered(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    f = ws / "page.html"
    f.write_text(PAGE, encoding="utf-8")
    _fence(monkeypatch, art, workspace=ws)
    out = art.save_file_artifact.invoke({"path": str(f), "link": True})
    assert "Linked file artifact" in out
    v = _arts(art)[0]["versions"][0]
    assert "html" not in v["file"]
    assert v["code"] != PAGE  # clipped text preview


@pytest.mark.platform_sensitive
def test_shell_renders_only_a_cleared_html_file(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    js = _js(art)
    versions = [
        {"file": {"filename": "a.html", "mime": "text/html", "html": {"render": True}}},
        {"file": {"filename": "A.HTM", "mime": "application/octet-stream", "html": {"render": True}}},
        {"file": {"filename": "download", "mime": "text/html; charset=utf-8", "html": {"render": True}}},
        {"file": {"filename": "a.html", "mime": "text/html", "html": {"render": False, "reason": "big"}}},
        {"file": {"filename": "a.html", "mime": "text/html"}},  # saved before this verdict existed
        {
            "file": {"filename": "a.html", "mime": "text/html", "html": {"render": True}},
            "link": {"project": "w", "path": "a.html"},
        },
        {"file": {"filename": "a.txt", "mime": "text/plain", "html": {"render": True}}},
    ]
    got = _node(
        'var PPTX_MIME="p";var DOCX_MIME="d";'
        + _js_function(js, "previewKind")
        + _js_function(js, "linkOf")
        + _js_function(js, "htmlOk")
        + "console.log(JSON.stringify("
        + json.dumps(versions)
        + ".map(htmlOk)));"
    )
    assert got == [True, True, True, False, False, False, False]
    card = _js_function(js, "fileCard")
    assert 'if(pk==="html" && !note && htmlOk(v)) return srcdoc("html", v.code||"", null);' in card


@pytest.mark.platform_sensitive
@pytest.mark.parametrize(
    "name,mime",
    [("a.html", "text/html"), ("a.HTM", "x"), ("download", "text/html; charset=utf-8"), ("a.txt", "text/plain")],
)
def test_is_html_mirrors_the_shell(monkeypatch, tmp_path, name, mime):
    art = _load(monkeypatch, tmp_path)
    js = _js(art)
    got = _node(
        'var PPTX_MIME="p";var DOCX_MIME="d";'
        + _js_function(js, "previewKind")
        + f"console.log(JSON.stringify(previewKind({json.dumps(name)},{json.dumps(mime)})));"
    )
    assert (got == "html") == art._preview.is_html(name, mime)
