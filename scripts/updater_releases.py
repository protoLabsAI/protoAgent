#!/usr/bin/env python3
"""Add the catch-up release history to the desktop updater manifest (latest.json).

The in-app update dialog shows one tab per release the operator hasn't installed yet,
landing on the newest. The shell reads them from latest.json's ``releases`` list (every
entry newer than the installed version, up to the offered one), so this script writes
that list: the newest ``--max`` published releases up to the manifest's own version,
newest first, each with the notes ``desktop-build.yml`` downloaded for it (the
``release-notes.md`` asset release.yml posts to Discord, or the CHANGELOG section when
the asset is missing). Notes are used exactly as given; nothing here rewrites them.

    python3 scripts/updater_releases.py --manifest latest.json \\
        --index releases.json --notes-dir notes/ [--max 40]

``--index`` is ``gh release list --json tagName,publishedAt,isDraft,isPrerelease``;
``--notes-dir`` holds ``<tag>.md`` per release (a missing or empty file skips it).
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

_SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def _key(tag: str) -> tuple[int, int, int] | None:
    m = _SEMVER.match(tag.strip())
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def build_releases(index: list[dict], notes_dir: Path, top_version: str, limit: int) -> list[dict]:
    """The ``releases`` list for a manifest offering ``top_version``: published, non-draft,
    non-prerelease ``vX.Y.Z`` releases no newer than it, newest first, at most ``limit``,
    each with its notes file's text. A release with no notes file (or an empty one) is left
    out rather than shown as a blank tab."""
    top = _key(top_version)
    if top is None:
        return []
    picked: list[tuple[tuple[int, int, int], dict]] = []
    seen: set[tuple[int, int, int]] = set()
    for rel in index:
        tag = str(rel.get("tagName") or "")
        key = _key(tag)
        if key is None or key > top or key in seen or rel.get("isDraft") or rel.get("isPrerelease"):
            continue
        path = notes_dir / f"{tag}.md"
        notes = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        if not notes:
            continue
        seen.add(key)
        date = str(rel.get("publishedAt") or "")[:10]
        picked.append((key, {"version": ".".join(map(str, key)), "date": date, "notes": notes}))
    picked.sort(key=lambda kv: kv[0], reverse=True)
    return [entry for _, entry in picked[:limit]]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--manifest", required=True, type=Path)
    ap.add_argument("--index", required=True, type=Path)
    ap.add_argument("--notes-dir", required=True, type=Path)
    ap.add_argument("--max", type=int, default=40)
    args = ap.parse_args(argv)
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    index = json.loads(args.index.read_text(encoding="utf-8"))
    manifest["releases"] = build_releases(index, args.notes_dir, str(manifest.get("version", "")), args.max)
    args.manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"latest.json: {len(manifest['releases'])} release(s) of catch-up notes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
