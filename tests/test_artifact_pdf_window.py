"""Windowed PDF page view (#5999): a PDF over the whole-document limits opens at a page.

Field case: cliffNotes' Necromunda core rulebook (175 MB) showed only as extracted text, and
``cite_artifact(page=90)`` was refused — page view stopped at 40 MB. Now such a PDF is stamped
``pdf: {render, window, pages}`` and the panel renders a WINDOW of pages around the one wanted,
cut and re-checked server-side by ``_pdfview.window`` and served by ``/pdf-window``.
"""

from __future__ import annotations

import io
import json

import pytest

from tests.test_artifact_linked import _fence
from tests.test_artifact_pdf import _pdf
from tests.test_artifact_plugin import _app, _arts, _load
from tests.test_artifact_slides import _js, _js_function, _node

# node subprocesses → platform-sensitive (tests/test_platform_sensitive_marks.py)
pytestmark = pytest.mark.platform_sensitive


def _pages(data: bytes) -> int:
    from pypdf import PdfReader

    return len(PdfReader(io.BytesIO(data)).pages)


# ── the cut ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "page,first",
    [(1, 1), (30, 25), (60, 41), (999, 41), (0, 1)],
    ids=["start", "middle", "end", "past-the-end", "zero"],
)
def test_window_cuts_the_pages_around_the_one_asked_for(monkeypatch, tmp_path, page, first):
    art = _load(monkeypatch, tmp_path)
    out, got_first, total = art._pdfview.window(_pdf(pages=60), page)
    assert (got_first, total) == (first, 60)
    assert _pages(out) == art._pdfview.WINDOW_PAGES
    assert art._pdfview.preflight(out, windowed=False)["render"] is True


def test_a_short_document_is_one_window(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    out, first, total = art._pdfview.window(_pdf(pages=3), 2)
    assert (first, total, _pages(out)) == (1, 3, 3)


def test_the_window_shrinks_until_it_fits(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    doc = _pdf(pages=40)
    whole = len(art._pdfview.window(doc, 1)[0])
    monkeypatch.setattr(art._pdfview, "MAX_BYTES", whole // 3)  # 20 pages don't fit; 5 do
    out, first, total = art._pdfview.window(doc, 30)
    assert len(out) <= whole // 3 and total == 40
    n = _pages(out)
    assert n < art._pdfview.WINDOW_PAGES and first <= 30 < first + n


def test_no_window_passes_is_a_refusal_with_the_reason(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    monkeypatch.setattr(art._pdfview, "MAX_TOTAL_BYTES", 1)  # every page's stream is over it
    with pytest.raises(art._pdfview.WindowRefused, match="decode to more than"):
        art._pdfview.window(_pdf(pages=4), 2)
    with pytest.raises(art._pdfview.WindowRefused, match="password-protected"):
        art._pdfview.window(_pdf(password="pw"), 1)


# ── save → the windowed verdict, which page hints accept ─────────────────────


def _save_big(art, monkeypatch, tmp_path, *, pages=60, link=False):
    monkeypatch.setattr(art._pdfview, "MAX_PAGES", 10)  # stands in for "over the limits"
    ws = tmp_path / "workspace"
    ws.mkdir(exist_ok=True)
    (ws / "rulebook.pdf").write_bytes(_pdf(pages=pages))
    _fence(monkeypatch, art, workspace=ws)
    out = art.save_file_artifact.invoke(
        {"path": "rulebook.pdf", "project": "workspace", "link": link, "page": 45, "title": "Rulebook"}
    )
    return out, _arts(art)[0], ws


@pytest.mark.parametrize("link", [False, True], ids=["copied", "linked"])
def test_a_big_pdf_saves_windowed_and_opens_at_a_page(monkeypatch, tmp_path, link):
    art = _load(monkeypatch, tmp_path)
    out, saved, _ws = _save_big(art, monkeypatch, tmp_path, link=link)
    assert saved["versions"][0]["file"]["pdf"] == {"render": True, "window": True, "pages": 60}
    assert "opens at page 45" in out
    cited = art.cite_artifact.invoke({"artifact_id": saved["id"], "page": 90})
    assert "opens at page 60" in cited  # clamped to the real page count


# ── the route ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("link", [False, True], ids=["copied", "linked"])
def test_pdf_window_route_serves_the_window(monkeypatch, tmp_path, link):
    from fastapi.testclient import TestClient

    art = _load(monkeypatch, tmp_path)
    _out, saved, _ws = _save_big(art, monkeypatch, tmp_path, link=link)
    monkeypatch.setattr(art._pdfview, "MAX_PAGES", 2000)  # a 20-page window is within the limits
    r = TestClient(_app(art)).get(f"/api/plugins/artifact/artifact/{saved['id']}/pdf-window?version=1&page=45")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/pdf"
    assert (r.headers["x-pdf-first"], r.headers["x-pdf-total"]) == ("40", "60")
    assert _pages(r.content) == 20


def test_pdf_window_route_refuses_a_pdf_that_is_not_windowed(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    art = _load(monkeypatch, tmp_path)
    f = tmp_path / "small.pdf"
    f.write_bytes(_pdf(pages=2))
    art.save_file_artifact.invoke({"path": str(f)})
    r = TestClient(_app(art)).get(f"/api/plugins/artifact/artifact/{_arts(art)[0]['id']}/pdf-window?page=1")
    assert r.status_code == 409


def test_pdf_window_route_keeps_the_linked_stamp_check(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    art = _load(monkeypatch, tmp_path)
    _out, saved, ws = _save_big(art, monkeypatch, tmp_path, link=True)
    (ws / "rulebook.pdf").write_bytes(_pdf(pages=61))  # changed since it was linked
    r = TestClient(_app(art)).get(f"/api/plugins/artifact/artifact/{saved['id']}/pdf-window?page=1")
    assert r.status_code == 409


def test_pdf_window_route_reports_a_refused_window(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    art = _load(monkeypatch, tmp_path)
    _out, saved, _ws = _save_big(art, monkeypatch, tmp_path)
    monkeypatch.setattr(art._pdfview, "MAX_TOTAL_BYTES", 1)
    r = TestClient(_app(art)).get(f"/api/plugins/artifact/artifact/{saved['id']}/pdf-window?page=3")
    assert r.status_code == 422 and "no page preview" in r.json()["detail"]


# ── the panel ─────────────────────────────────────────────────────────────────


def test_shell_knows_a_windowed_pdf(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    versions = [
        {"file": {"pdf": {"render": True, "window": True, "pages": 640}}},
        {"file": {"pdf": {"render": True, "pages": 12}}},
        {"file": {"pdf": {"render": False, "window": True}}},
        {"file": {}},
    ]
    got = _node(_js_function(_js(art), "pdfWin") + f"console.log(JSON.stringify({json.dumps(versions)}.map(pdfWin)));")
    assert got == [True, False, False, False]


def test_shell_fetches_a_window_and_places_it(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    js = _js(art)
    assert 'if(ctx.kind==="pdf" && ctx.win) return pdfWindowBytes(ctx);' in _js_function(js, "pptxBytes")
    feed = _js_function(js, "pdfWindowBytes")
    assert "/pdf-window?version=" in feed and 'r.headers.get("X-Pdf-First")' in feed
    assert "PDF_CAPS.maxBytes" in feed  # a window is still held to the frame's byte cap
    msg = _js_function(js, "pptxMessage")
    assert "msg.first=ctx.first; msg.total=ctx.total;" in msg
    assert 'm.state==="window" && ctx.kind==="pdf" && ctx.win' in msg
    # both render paths carry the page and the windowed flag into the feed context
    assert js.count("page:targetPage, win:pdfWin(v)") == 1 and js.count("page:0, win:pdfWin(v), embed:true") == 1


def test_frame_numbers_pages_absolutely_and_asks_past_its_edges(monkeypatch, tmp_path):
    art = _load(monkeypatch, tmp_path)
    ctl = _js_function(_js(art), "artPdf")
    assert 'pos.textContent=abs+" / "+tot;' in ctl
    assert 'post({type:"protoArtifact:pdf", state:"window", page:abs});' in ctl
    assert (
        "if(t<1 && off>0) return more(off);" in ctl and "if(t>count && off+count<tot) return more(off+count+1);" in ctl
    )
    assert "load(m.buf, m.worker, m.first, m.total)" in ctl
    assert "</" not in ctl and "<!" not in ctl  # it rides a srcdoc <script>
