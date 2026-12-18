"""latest.json's catch-up release history (scripts/updater_releases.py)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "updater_releases", Path(__file__).resolve().parents[1] / "scripts" / "updater_releases.py"
)
updater_releases = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(updater_releases)


def _notes(tmp_path: Path, **by_tag: str) -> Path:
    d = tmp_path / "notes"
    d.mkdir()
    for tag, text in by_tag.items():
        (d / f"{tag.replace('_', '.')}.md").write_text(text, encoding="utf-8")
    return d


def _rel(tag: str, date: str = "2026-12-18T04:10:17Z", **extra) -> dict:
    return {"tagName": tag, "publishedAt": date, "isDraft": False, "isPrerelease": False, **extra}


def test_newest_first_up_to_the_offered_version(tmp_path):
    notes = _notes(tmp_path, **{"v0_268_1": "one", "v0_268_0": "zero", "v0_267_10": "ten", "v0_269_0": "future"})
    index = [_rel("v0.267.10"), _rel("v0.269.0"), _rel("v0.268.1", "2026-12-18T04:10:17Z"), _rel("v0.268.0")]
    got = updater_releases.build_releases(index, notes, "0.268.1", 40)
    assert [r["version"] for r in got] == ["0.268.1", "0.268.0", "0.267.10"]
    assert got[0] == {"version": "0.268.1", "date": "2026-12-18", "notes": "one"}


def test_notes_are_used_verbatim(tmp_path):
    text = "**Reliability**\n\n- A line the release posted to Discord, kept as is."
    notes = _notes(tmp_path, v1_0_0=text)
    assert updater_releases.build_releases([_rel("v1.0.0")], notes, "1.0.0", 40)[0]["notes"] == text


def test_skips_drafts_prereleases_odd_tags_and_missing_notes(tmp_path):
    notes = _notes(tmp_path, v1_0_3="ok", v1_0_2="draft", v1_0_1="pre", v1_0_0="   ")
    index = [
        _rel("v1.0.3"),
        _rel("v1.0.2", isDraft=True),
        _rel("v1.0.1", isPrerelease=True),
        _rel("v1.0.0"),
        _rel("latest"),
        _rel("v0.9.9"),  # no notes file
    ]
    assert [r["version"] for r in updater_releases.build_releases(index, notes, "1.0.3", 40)] == ["1.0.3"]


def test_caps_the_list(tmp_path):
    tags = {f"v1_0_{i}": f"n{i}" for i in range(10)}
    notes = _notes(tmp_path, **tags)
    index = [_rel(f"v1.0.{i}") for i in range(10)]
    got = updater_releases.build_releases(index, notes, "1.0.9", 3)
    assert [r["version"] for r in got] == ["1.0.9", "1.0.8", "1.0.7"]


def test_cli_adds_releases_and_keeps_the_manifest(tmp_path):
    manifest = tmp_path / "latest.json"
    manifest.write_text(json.dumps({"version": "1.0.1", "notes": "n1", "platforms": {"linux-x86_64": {"signature": "s"}}}))
    index = tmp_path / "releases.json"
    index.write_text(json.dumps([_rel("v1.0.1"), _rel("v1.0.0")]))
    notes = _notes(tmp_path, v1_0_1="n1", v1_0_0="n0")
    assert updater_releases.main(["--manifest", str(manifest), "--index", str(index), "--notes-dir", str(notes)]) == 0
    out = json.loads(manifest.read_text())
    assert out["platforms"] == {"linux-x86_64": {"signature": "s"}}
    assert out["notes"] == "n1"
    assert [r["version"] for r in out["releases"]] == ["1.0.1", "1.0.0"]
