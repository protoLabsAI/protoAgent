"""Pair-programming skills enabled by the Engineer archetype."""

from __future__ import annotations

import logging

log = logging.getLogger("protoagent.plugins.engineer")


def register(registry) -> None:
    """Entry point — the bundled pair-programming skills."""
    try:
        registry.register_skill_dir("skills")
    except Exception:
        log.exception("[engineer] failed to register skill dir")
