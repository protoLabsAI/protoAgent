"""The agent sets its own console theme (ADR 0042).

Each agent already owns a theme: ``<config_dir>/theme.json``, the ``{mode, overrides}``
blob the console's ThemePanel reads and writes through ``/api/theme``. Only the operator
could change it, from Settings → Theme. Asked to change its look, an agent found no tool
for it and said so (warBoss, 2026-12-01).

``set_theme`` writes the same file. Two ways to pick a look, which combine:

- ``preset`` — a built-in theme family from the design system (``dracula``, ``nord``,
  ``synthwave``…). The tool stores the family id, not its colors: the families live in
  TypeScript (``@protolabsai/ui/theming``), so the console expands ``preset`` into the
  family's tokens for the mode when it applies the theme. ``THEME_FAMILIES`` below is
  the id list; ``apps/web/src/lib/themePreset.test.ts`` fails when it drifts from the
  design system.
- ``overrides`` — ``--pl-*`` CSS custom properties → values, layered over the preset
  (or over the design-system defaults when there is none). They are recorded as the
  blob's ``edits``, so the panel's light/dark toggle carries them across modes.

After writing, the tool publishes ``theme.changed`` on the event bus; the console
refetches ``/api/theme`` and repaints without a reload. The operator can always undo a
look from Settings → Theme ("Reset to default"), so a poor choice is cheap — the tool
validates shape, not taste.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from langchain_core.tools import tool

log = logging.getLogger("protoagent.tools.theme")

# Built-in theme families, in the design system's gallery order (THEME_FAMILIES in
# @protolabsai/ui/theming). Kept in sync by apps/web/src/lib/themePreset.test.ts.
THEME_FAMILIES: dict[str, str] = {
    # protoLabs
    "protolabs": "The studio default: near-black or cool off-white, lavender and indigo",
    "steel": "Cool zinc gray grounds with the brand accent",
    "walnut": "Warm stone grounds with the brand accent; light is cream paper",
    "midnight": "Deep slate-blue grounds with the brand accent",
    "graphite": "True neutral grays with a monochrome accent",
    "amber": "Stock grounds with an amber accent",
    "teal": "Stock grounds with a teal accent",
    "rose": "Stock grounds with a rose accent",
    "ocean": "Stock grounds with a sky-blue accent",
    "plum": "Stock grounds with a magenta-plum accent",
    "forest": "Stock grounds with a leaf-green accent",
    "claudia": "Warm charcoal or cream with a coral accent",
    # Classics
    "nord": "Arctic blue-gray with frost-blue accents",
    "dracula": "Blue-violet night with purple, pink and neon green accents",
    "solarized": "Deep teal and warm cream grounds with blue accents",
    "gruvbox": "Warm retro browns and parchment with orange accents",
    "catppuccin": "Soft pastels on indigo-gray, with mauve accents",
    "rose-pine": "Muted purple dusk with rose, iris and foam accents",
    "tokyo-night": "Deep navy with neon blue and magenta accents",
    "one": "Cool slate grays with bright blue accents",
    "everforest": "Soft forest greens on gray-green and paper grounds",
    "kanagawa": "Ink-dark indigo and washi paper with wave-blue accents",
    # Moods
    "phosphor": "Green CRT terminal in the dark; green-bar printout paper in the light",
    "paper": "Sepia paper with ink-blue accents; lamplit brown-black in the dark",
    "turf": "A sports pitch: crimson on dark turf, or on pale grass",
    "synthwave": "Hot magenta and cyan on a deep purple night; a pastel sunset in the light",
    "abyss": "Teal bioluminescence on navy-black; sea-glass shallows in the light",
    "sakura": "Blossom pink and charcoal ink on warm white; pink on plum-charcoal at night",
}

# The token groups the theme panel edits (color, radius, border width) plus the brand gradient.
_TOKEN_RE = re.compile(r"^--pl-(?:color|radius|border-width|gradient)(?:-[a-z0-9]+)+$")
# A CSS value with nothing that could close the declaration or the style attribute.
_BAD_VALUE = re.compile(r"[;{}<>\"'\\]|/\*|\*/|url\s*\(|expression\s*\(", re.IGNORECASE)
_MAX_VALUE = 120
_MAX_OVERRIDES = 80


def _theme_path():
    from graph.config_io import theme_json_path

    return theme_json_path()


def _read_theme() -> dict | None:
    f = _theme_path()
    if not f.exists():
        return None
    try:
        blob = json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        log.warning("[theme] unreadable theme.json at %s", f)
        return None
    return blob if isinstance(blob, dict) else None


def _publish(theme: dict | None) -> None:
    """Tell the console to refetch and repaint. Best-effort: no bus in unit tests."""
    try:
        from graph.plugins.host import HOST

        if HOST.publish:
            HOST.publish("theme.changed", {"theme": theme})
    except Exception:  # noqa: BLE001
        pass


def _parse_overrides(raw: Any) -> tuple[dict[str, str] | None, str | None]:
    if raw is None or raw == "" or raw == {}:
        return {}, None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            return None, f"overrides is not valid JSON ({exc.msg})"
    if not isinstance(raw, dict):
        return None, 'overrides must be an object like {"--pl-color-accent": "#c0392b"}'
    if len(raw) > _MAX_OVERRIDES:
        return None, f"overrides has {len(raw)} entries; the most is {_MAX_OVERRIDES}"
    clean: dict[str, str] = {}
    for key, value in raw.items():
        k = str(key).strip()
        if not k.startswith("--"):
            k = f"--pl-{k.removeprefix('pl-')}"  # forgive "color-accent" / "pl-color-accent"
        if not _TOKEN_RE.match(k):
            return None, f"{key!r} is not a theme token; tokens look like --pl-color-accent"
        if not isinstance(value, str) or not value.strip():
            return None, f"{k} needs a CSS value as a string, such as \"#c0392b\" or \"oklch(0.65 0.2 30)\""
        v = value.strip()
        if len(v) > _MAX_VALUE or _BAD_VALUE.search(v):
            return None, f"{k} = {v!r} is not a plain CSS value"
        clean[k] = v
    return clean, None


def _summary(theme: dict | None) -> str:
    if not theme:
        return "the design-system default"
    parts = []
    if theme.get("preset"):
        parts.append(f"preset {theme['preset']}")
    custom = theme.get("edits") if theme.get("preset") else list((theme.get("overrides") or {}).keys())
    if custom:
        parts.append(f"{len(custom)} custom token(s)")
    if not parts:
        parts.append("custom")
    return f"{', '.join(parts)}, {theme.get('mode', 'dark')} mode"


@tool
def set_theme(
    preset: str = "",
    mode: str = "",
    overrides: dict | str | None = None,
    reset: bool = False,
) -> str:
    """Change how your own console looks — a built-in preset, custom colors, or both.

    The console repaints right away. Call with no arguments to see your current theme
    and the preset list.

    - preset: a built-in theme family id. protoLabs: protolabs, steel, walnut, midnight,
      graphite, amber, teal, rose, ocean, plum, forest, claudia. Classics: nord, dracula,
      solarized, gruvbox, catppuccin, rose-pine, tokyo-night, one, everforest, kanagawa.
      Moods: phosphor, paper, turf, synthwave, abyss, sakura. Picking a preset starts a
      fresh look (earlier custom colors are dropped unless you pass them again).
    - mode: "dark" or "light". Every preset has both. Empty keeps the current mode.
    - overrides: custom colors as {token: CSS value}, layered over the preset or over the
      default look. Values are any CSS color: "#8b0000", "rgb(139 0 0)", "oklch(0.45 0.18 25)".
      Without a preset they are added to your current custom colors. Tokens:
      --pl-color-bg (page), --pl-color-bg-raised (cards, panels), --pl-color-bg-subtle,
      --pl-color-bg-hover, --pl-color-bg-inset (wells, code), --pl-color-fg (text),
      --pl-color-fg-muted, --pl-color-fg-subtle, --pl-color-border, --pl-color-border-strong,
      --pl-color-accent (buttons, links, highlights), --pl-color-accent-hover,
      --pl-color-accent-fg (text on accent), --pl-color-fg-on-accent, --pl-color-focus,
      --pl-color-status-success, --pl-color-status-warning, --pl-color-status-error,
      --pl-color-status-info, --pl-color-chart-series1 … series8.
      Keep text readable: fg against bg, and accent-fg against accent.
    - reset: true goes back to the design-system default look.

    The operator can undo any change from Settings → Theme."""
    current = _read_theme()

    if reset:
        f = _theme_path()
        if f.exists():
            f.unlink()
        _publish(None)
        return "Theme reset to the design-system default."

    preset = (preset or "").strip().lower().replace(" ", "-").replace("é", "e")
    mode = (mode or "").strip().lower()
    custom, err = _parse_overrides(overrides)
    if err:
        return f"Error: {err}"
    assert custom is not None

    if not preset and not mode and not custom:
        presets = ", ".join(THEME_FAMILIES)
        return json.dumps(
            {"current": _summary(current), "theme": current, "presets": presets},
            indent=1,
        )

    if preset and preset not in THEME_FAMILIES:
        return f"Error: no preset named {preset!r}. Presets: {', '.join(THEME_FAMILIES)}."
    if mode and mode not in ("dark", "light"):
        return f'Error: mode must be "dark" or "light", not {mode!r}'

    cur = current or {}
    cur_preset = cur.get("preset") if isinstance(cur.get("preset"), str) else None
    cur_overrides = cur.get("overrides") if isinstance(cur.get("overrides"), dict) else {}
    cur_mode = cur.get("mode") if cur.get("mode") in ("dark", "light") else "dark"

    if preset:
        # A preset is a fresh look: the console fills in the family's tokens for the mode.
        family = preset
        kept: dict[str, str] = {}
    elif cur_preset:
        # Same family, new mode and/or more custom colors: keep only the operator's or the
        # agent's own edits — the family values for the OLD mode must not leak into the new one.
        family = cur_preset
        edits = cur.get("edits") if isinstance(cur.get("edits"), list) else []
        kept = {k: v for k, v in cur_overrides.items() if k in edits and isinstance(v, str)}
    else:
        family = None
        kept = {k: v for k, v in cur_overrides.items() if isinstance(v, str)}

    new_overrides = {**kept, **custom}
    theme: dict[str, Any] = {"mode": mode or cur_mode, "overrides": new_overrides}
    if family:
        theme["preset"] = family
        theme["edits"] = list(new_overrides)

    f = _theme_path()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(theme, indent=2) + "\n", encoding="utf-8")
    _publish(theme)
    return f"Theme set: {_summary(theme)}. The console has repainted."


def build_theme_tools() -> list:
    return [set_theme]
