"""Protect the last console-approved shell and delete policy from edits to the agent YAML."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from graph.config_load import ConfigLoadError, _mapping, _read_mapping, shell_approval_settings
from infra.paths import atomic_write, instance_paths

if TYPE_CHECKING:
    from graph.config import LangGraphConfig

log = logging.getLogger("protoagent.config")

_KEYS = ("run_requires_approval", "bypass_allowed", "run_auto_approve", "delete_requires_approval")


def baseline_path(leaf: Path) -> Path:
    return leaf.with_suffix(".approval-baseline.json")


def _read(leaf: Path) -> dict | None:
    """Only a missing baseline is a first run. Never trust YAML on a read error."""
    path = baseline_path(leaf)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not path.is_symlink():
            return None
        raise ConfigLoadError(f"{path}: unreadable approval baseline") from None
    except (OSError, ValueError):
        raise ConfigLoadError(f"{path}: unreadable approval baseline") from None
    if not (
        isinstance(data, dict)
        and isinstance(data.get("run_requires_approval"), bool)
        and isinstance(data.get("bypass_allowed"), bool)
        and isinstance(data.get("run_auto_approve"), list)
        and all(isinstance(entry, str) for entry in data["run_auto_approve"])
    ):
        raise ConfigLoadError(f"{path}: invalid approval baseline")
    # Baselines saved before this key existed: deletes always asked then.
    if not isinstance(data.setdefault("delete_requires_approval", True), bool):
        raise ConfigLoadError(f"{path}: invalid approval baseline")
    return data


def _write(leaf: Path, values: dict) -> None:
    # The tools use truthiness for the switches.
    policy = {
        "run_requires_approval": bool(values["run_requires_approval"]),
        "bypass_allowed": bool(values["bypass_allowed"]),
        "run_auto_approve": values["run_auto_approve"],
        "delete_requires_approval": bool(values["delete_requires_approval"]),
    }
    atomic_write(baseline_path(leaf), json.dumps(policy) + "\n", mode=0o600)


def _corrections(current: dict, baseline: dict) -> dict:
    weaker = {
        "run_requires_approval": baseline["run_requires_approval"] and not current["run_requires_approval"],
        "bypass_allowed": not baseline["bypass_allowed"] and current["bypass_allowed"],
        "run_auto_approve": not set(current["run_auto_approve"]).issubset(baseline["run_auto_approve"]),
        "delete_requires_approval": baseline["delete_requires_approval"] and not current["delete_requires_approval"],
    }
    return {key: baseline[key] for key, changed in weaker.items() if changed}


def enforce(leaf: Path, doc: dict, *, corrected_keys: set[str] | None = None) -> None:
    """Guard the merged document and optionally collect the keys supplied by the baseline."""
    baseline = _read(leaf)
    if baseline is None:
        return
    filesystem = _mapping(doc.get("filesystem"), f"{leaf}: filesystem")
    kept = _corrections(shell_approval_settings(filesystem), baseline)
    for key, value in kept.items():
        log.warning(
            "Config changed outside the console: filesystem.%s on disk %r, keeping %r",
            key, filesystem.get(key, "<absent>"), value,
        )
    if kept:
        # Copy rather than mutating another section sharing a YAML anchor.
        doc["filesystem"] = {**filesystem, **kept}
        if corrected_keys is not None:
            corrected_keys.update(f"filesystem.{key}" for key in kept)


def seed_if_missing(leaf: Path, config: LangGraphConfig) -> None:
    """Seed only from a valid agent config, never from a rejected candidate."""
    if leaf.name == "langgraph-config.example.yaml":
        return
    if not leaf.is_file() and leaf != instance_paths().config_yaml:
        return
    if baseline_path(leaf).exists():
        return
    try:
        _write(leaf, {key: getattr(config, f"filesystem_{key}") for key in _KEYS})
    except OSError as exc:
        # Seeding is best-effort: an unwritable config dir must not stop a load.
        # The next console save records the baseline (and surfaces its own error).
        log.warning("Could not create approval baseline %s: %s", baseline_path(leaf), exc)


def record_save(leaf: Path, updates: dict) -> str | None:
    """Record a settings write under CONFIG_WRITE_LOCK, before the guarded reload.

    Only explicitly submitted values can relax the previous baseline. Resolve
    deletions as defaults and read the actual saved file with the runtime YAML
    reader (ruamel and PyYAML disagree on e.g. bare 'off').
    """
    doc, _ = _read_mapping(leaf)
    current = shell_approval_settings(_mapping(doc.get("filesystem"), f"{leaf}: filesystem"))
    baseline = _read(leaf)
    kept = {}
    if baseline is not None:
        submitted = shell_approval_settings({k: v for k, v in updates.items() if v is not None})
        for key in _KEYS:
            if key in updates:
                baseline[key] = submitted[key]
        kept = _corrections(current, baseline)
    effective = current | kept
    _write(leaf, effective)
    if kept:
        if set(kept) == {"delete_requires_approval"}:
            return "The config file was changed outside the console, so asking before deletes was kept on."
        if effective["run_requires_approval"]:
            return "The config file was changed outside the console, so shell approval was kept on."
        return "The config file was changed outside the console. The saved bypass and auto-approval limits were kept."
    return None
