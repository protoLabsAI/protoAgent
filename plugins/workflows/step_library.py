"""Reusable step library (Workflows Studio refresh §6).

Saved steps live in ONE JSON file, ``step-library.json``, in the writable workflows
dir. Each entry is ``{name, description, step}``; the step keeps only its own body
(kind, subagent, prompt / code, inputs, expr, outputs, gate, timeout, profile) — never
its id, edges (``depends_on``) or ``when``, which belong to the graph it is dropped into.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from plugins.workflows.engine import validate_recipe

LIBRARY_FILE = "step-library.json"
NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
STEP_KEYS = ("kind", "subagent", "prompt", "code", "inputs", "tool", "args", "expr", "outputs", "gate", "timeout", "profile")
_PROBE_ID = "library_step"

# A library step has no neighbours and no recipe inputs, so its references to other
# steps or inputs can't resolve yet — they resolve once the step is dropped into a graph.
_REFERENCE_ERRORS = (
    "template references unknown input",
    "template references undeclared output",
    "template references unknown step",
)
_TIMEOUT_REF_ERROR = "'timeout' references unknown input"


def clean_step(step: dict) -> dict:
    """The step's portable body — only the library keys, in a stable order."""
    return {key: step[key] for key in STEP_KEYS if key in step}


def validate_step(step: Any, *, known_subagents: set[str] | None = None) -> list[str]:
    """Structural errors for a library step: wrap it in a one-step recipe and run the
    recipe validator, dropping the unresolved-reference errors a lone step always has."""
    if not isinstance(step, dict):
        return ["'step' must be a mapping"]
    probe = {"name": "library", "steps": [{**clean_step(step), "id": _PROBE_ID}]}
    errors = validate_recipe(probe, known_subagents=known_subagents)
    return [
        err for err in errors
        if not err.startswith(_REFERENCE_ERRORS) and _TIMEOUT_REF_ERROR not in err
    ]


class StepLibrary:
    """The ``step-library.json`` store in one writable workflows dir."""

    def __init__(self, root: Path) -> None:
        self.path = Path(root) / LIBRARY_FILE

    def list(self) -> list[dict]:
        """Saved entries; an unreadable file reads as empty (writes refuse it)."""
        try:
            return self._read()
        except ValueError:
            return []

    def save(self, name: str, step: dict, description: str = "") -> dict:
        entry = {"name": name, "description": description, "step": clean_step(step)}
        entries = self._read()
        names = [e["name"] for e in entries]
        if name in names:
            # Same name replaces in place, so the palette order stays stable.
            entries[names.index(name)] = entry
        else:
            entries.append(entry)
        self._write(entries)
        return entry

    def delete(self, name: str) -> bool:
        entries = self._read()
        kept = [e for e in entries if e["name"] != name]
        if len(kept) == len(entries):
            return False
        self._write(kept)
        return True

    def _read(self) -> list[dict]:
        """Raises ValueError when the file exists but isn't a library document, so a
        write never silently replaces an operator's hand-edited (now broken) file."""
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"{LIBRARY_FILE} is not valid JSON: {exc}") from exc
        steps = data.get("steps") if isinstance(data, dict) else None
        if not isinstance(steps, list):
            raise ValueError(f"{LIBRARY_FILE} must be an object with a 'steps' list")
        return [e for e in steps if isinstance(e, dict) and isinstance(e.get("name"), str)]

    def _write(self, entries: list[dict]) -> None:
        """Atomic: write a temp file beside the library, then replace it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".step-library.", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"steps": entries}, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
