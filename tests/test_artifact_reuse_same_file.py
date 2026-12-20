"""Saving a file that is already an artifact reuses it instead of adding a duplicate.

Field case (desktop hub, 2026-12): warBoss re-linked the 40K core rules with ``page=65`` a
month after linking them, and cliffNotes re-linked Gangs of the Outlands with ``page=124`` —
each save added a new artifact for a file the store already held. Without ``artifact_id``,
a save of an unchanged file now returns the existing artifact (read-only, like
``cite_artifact``), carrying the page hint when one was asked for.
"""

from __future__ import annotations

import pytest

from graph import components
from graph.components import extract_component, strip_component
from tests.test_artifact_linked import _arts, _fence, _load

pytestmark = pytest.mark.platform_sensitive


@pytest.fixture
def art(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path / "store")
    components.set_plugin_components({mod._ref.ARTIFACT_REF: mod._ref.validate_artifact_ref})
    monkeypatch.setattr(mod._pdfview, "preflight", lambda data: {"render": True, "pages": 200})
    monkeypatch.setattr(mod._preview, "_extract_preview", lambda *a: "extracted text")
    monkeypatch.setattr(mod._preview, "_thumbnail", lambda *a: None)
    yield mod
    components.set_plugin_components(None)


@pytest.fixture
def ws(art, monkeypatch, tmp_path):
    d = tmp_path / "workspace"
    d.mkdir()
    (d / "rules.pdf").write_bytes(b"%PDF-1.4 rulebook")
    _fence(monkeypatch, art, workspace=d)
    return d


def _save(art, **args):
    return art.save_file_artifact.invoke({"path": "rules.pdf", "project": "workspace", **args})


@pytest.mark.parametrize("link", [False, True], ids=["copied", "linked"])
def test_saving_the_same_file_again_reuses_the_artifact(art, ws, link):
    first = _save(art, link=link)
    assert ("Linked file artifact" if link else "Saved file artifact") in first
    before = _arts(art)[0]

    again = _save(art, link=link, page=65)

    assert "is already artifact " + before["id"] in again
    assert "cite_artifact" in again
    assert " — opens at page 65" in strip_component(again)
    comp = extract_component(again)
    assert comp["props"]["artifact_id"] == before["id"] and comp["props"]["page"] == 65
    assert len(_arts(art)) == 1  # no duplicate
    assert _arts(art)[0] == before  # and no new version: the store is untouched


@pytest.mark.parametrize("link", [False, True], ids=["copied", "linked"])
def test_a_changed_file_is_saved_as_new(art, ws, link):
    _save(art, link=link)
    (ws / "rules.pdf").write_bytes(b"%PDF-1.4 rulebook, errata")
    out = _save(art, link=link)
    assert ("Linked file artifact" if link else "Saved file artifact") in out
    assert len(_arts(art)) == 2


def test_same_size_different_bytes_is_not_reused(art, ws):
    _save(art)
    (ws / "rules.pdf").write_bytes(b"%PDF-1.4 rulebooX")  # same length, different content
    assert "Saved file artifact" in _save(art)
    assert len(_arts(art)) == 2


def test_a_copy_does_not_reuse_a_link_or_the_reverse(art, ws):
    _save(art, link=True)
    assert "Saved file artifact" in _save(art)
    assert "Linked file artifact" not in _save(art)  # the copy is now reused
    assert len(_arts(art)) == 2


def test_artifact_id_still_saves_a_new_revision(art, ws):
    _save(art)
    art_id = _arts(art)[0]["id"]
    out = _save(art, artifact_id=art_id)
    assert f"Saved file artifact {art_id} → v2" in out
    assert len(_arts(art)[0]["versions"]) == 2


def test_only_the_latest_version_counts(art, ws):
    _save(art)
    art_id = _arts(art)[0]["id"]
    original = (ws / "rules.pdf").read_bytes()
    (ws / "rules.pdf").write_bytes(b"%PDF-1.4 v2 of the rules")
    _save(art, artifact_id=art_id)
    (ws / "rules.pdf").write_bytes(original)  # back to v1's bytes: v1 is history, not current
    assert "Saved file artifact" in _save(art)
    assert len(_arts(art)) == 2


def test_a_link_does_not_reuse_a_copy(art, ws):
    _save(art)
    assert "Linked file artifact" in _save(art, link=True)
    assert len(_arts(art)) == 2


def test_a_relinked_file_with_a_new_mtime_gets_a_servable_link(art, ws):
    """Same bytes, rewritten: the serve path checks the mtime stamp (409 on a mismatch), so
    reusing the old link would hand back an artifact that can't open."""
    import os

    _save(art, link=True)
    f = ws / "rules.pdf"
    st = f.stat()
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert "Linked file artifact" in _save(art, link=True)
    assert len(_arts(art)) == 2


@pytest.mark.parametrize("link", [False, True], ids=["copied", "linked"])
def test_reuse_stamps_the_calling_chat(art, ws, link):
    """The reused chip goes out in this chat, so eviction must keep the artifact (#4138)."""
    if not art._ref.EMIT:
        pytest.skip("no component seam: no chip, so no stamp")
    _save(art, link=link, state={"session_id": "chat-1"})
    out = _save(art, link=link, state={"session_id": "chat-2"})
    assert "is already artifact" in out
    assert _arts(art)[0]["chat_sessions"] == ["chat-1", "chat-2"]
