"""Workflow registry — load declarative recipes (`*.yaml`) from disk.

Scans one or more directories for workflow recipes (bundled examples in the
repo's ``workflows/`` dir + a writable dir for user/agent-emitted ones, same
shape as the skills loader). A recipe's ``name`` is the lookup key; later dirs
win on a name clash so a user copy can override a bundled example.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", (name or "").lower()).strip("-") or "workflow"


def _canon_inputs(raw: Any) -> list[dict[str, Any]]:
    """The one inputs shape everything downstream may assume:
    ``[{name, required, default?}]``.

    Accepts the documented list-of-dicts AND the natural YAML mapping shape —
    ``inputs: {topic: {required: true}}`` (or ``topic:`` bare) — which authors
    reach for constantly; anything else degrades to no declared inputs rather
    than a raw shape leaking through ``get()``.

    Normalizes SHAPE, never vocabulary: annotation keys (``type``,
    ``description``, anything an author added) ride along verbatim — a
    ``type: object`` input or a described string loses its meaning if
    canonicalization strips the hint (learned the hard way on the
    agent-browser recipes).
    """
    if isinstance(raw, dict):
        rows: list[dict[str, Any]] = [
            {"name": key, **(spec if isinstance(spec, dict) else {})} for key, spec in raw.items()
        ]
    elif isinstance(raw, list):
        rows = [dict(item) for item in raw if isinstance(item, dict)]
    else:
        rows = []
    out = []
    for row in rows:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        entry = {**row, "name": name, "required": bool(row.get("required"))}
        if entry.get("default") is None:
            entry.pop("default", None)
        out.append(entry)
    return out


class WorkflowRegistry:
    def __init__(self, dirs: list[str] | None = None, writable_dir: str | None = None):
        self._dirs = [Path(d) for d in (dirs or [])]
        # The dir agent-emitted / user recipes are written to. Defaults to the
        # last configured dir (which wins on a name clash, so a saved recipe can
        # override a bundled one).
        self._writable = Path(writable_dir) if writable_dir else (self._dirs[-1] if self._dirs else None)
        self._recipes: dict[str, dict[str, Any]] = {}
        self.reload()

    def reload(self) -> None:
        recipes: dict[str, dict[str, Any]] = {}
        sources: dict[str, Path] = {}
        bundled_names: set[str] = set()
        writable = self._writable.resolve() if self._writable is not None else None
        for d in self._dirs:
            if not d.is_dir():
                continue
            for path in sorted(d.glob("*.yaml")) + sorted(d.glob("*.yml")):
                try:
                    data = yaml.safe_load(path.read_text(encoding="utf-8"))
                except (OSError, yaml.YAMLError) as exc:
                    log.warning("[workflows] skipping %s: %s", path, exc)
                    continue
                if isinstance(data, dict) and isinstance(data.get("name"), str):
                    # Canonicalize ONCE at the boundary: get() hands the recipe
                    # verbatim to the Studio's edit loader and the engine's
                    # {{inputs.x}} validation — a mapping-authored `inputs:`
                    # (the natural YAML shape) crashed the first and silently
                    # emptied the second (#2834).
                    data["inputs"] = _canon_inputs(data.get("inputs"))
                    recipes[data["name"]] = data
                    sources[data["name"]] = d.resolve()
                    if d.resolve() != writable:
                        bundled_names.add(data["name"])
                else:
                    log.warning("[workflows] skipping %s: not a named recipe", path)
        self._recipes = recipes
        self._sources = sources
        self._bundled_names = bundled_names
        log.info("[workflows] loaded %d workflow(s): %s", len(recipes), ", ".join(sorted(recipes)) or "(none)")

    def list(self) -> list[dict[str, Any]]:
        """Lightweight summaries for the UI / tool discovery."""
        out = []
        writable = self._writable.resolve() if self._writable is not None else None
        for name, r in sorted(self._recipes.items()):
            saved = self._sources[name] == writable
            out.append(
                {
                    "name": name,
                    "description": r.get("description", ""),
                    "source": "saved" if saved else "bundled",
                    **({"overrides_bundled": True} if saved and name in self._bundled_names else {}),
                    "kinds": sorted({
                        s.get("kind") or "subagent"
                        for s in (r.get("steps") or [])
                        if isinstance(s, dict)
                    }),
                    # Already canonical (reload/save run _canon_inputs) — pass the
                    # rows through WITH their annotations: the Studio's run form
                    # needs `description` as the field hint and `type` to know an
                    # object-typed input takes JSON, and stripping them here is
                    # how those hints went missing (#2834 round 2).
                    "inputs": [dict(i) for i in (r.get("inputs") or []) if isinstance(i, dict)],
                    "steps": [
                        # depends_on may be authored as a single id string (e.g. `depends_on: step-a`)
                        # — list() would shatter that into characters, so coerce a str to [str].
                        {
                            "id": s.get("id"),
                            "subagent": s.get("subagent"),
                            "depends_on": ([dep] if isinstance(dep := s.get("depends_on"), str) else list(dep or [])),
                            # the Studio's DAG lanes mark gated steps; only `human` exists
                            **({"gate": "human"} if s.get("gate") == "human" else {}),
                        }
                        for s in (r.get("steps") or [])
                        if isinstance(s, dict)
                    ],
                }
            )
        return out

    def get(self, name: str) -> dict[str, Any] | None:
        return self._recipes.get(name)

    def names(self) -> list[str]:
        return sorted(self._recipes)

    def save(self, recipe: dict[str, Any]) -> str:
        """Persist a recipe to the writable dir (agent emission / UI authoring)
        and reload so it's immediately runnable. Returns the file path."""
        if self._writable is None:
            raise RuntimeError("no writable workflow directory configured")
        self._writable.mkdir(parents=True, exist_ok=True)
        # Canonical on disk too (idempotent for the builder's already-list shape).
        recipe = {**recipe, "inputs": _canon_inputs(recipe.get("inputs"))}
        path = self._writable / f"{_slug(recipe['name'])}.yaml"
        path.write_text(yaml.safe_dump(recipe, sort_keys=False, allow_unicode=True), encoding="utf-8")
        self.reload()
        return str(path)

    def delete(self, name: str) -> bool:
        """Remove a recipe's file from the writable dir. Returns True if removed."""
        if self._writable is None:
            return False
        path = self._writable / f"{_slug(name)}.yaml"
        if path.exists():
            path.unlink()
            self.reload()
            return True
        return False
