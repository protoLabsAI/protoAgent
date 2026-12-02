import { THEME_FAMILIES } from "@protolabsai/ui/theming";

import { normalizeThemeBlob, type ThemeBlob } from "./themeMerge";

// A theme blob can name a built-in family by `preset` without carrying its colors: the agent's
// `set_theme` tool (src/tools/theme_tools.py) writes `{mode, preset, overrides: <custom only>,
// edits}`, because the families live here in TypeScript, not in Python. Before the blob reaches
// the DS panel's localStorage (which applies `overrides` only), fill in the family's tokens for
// the mode under the blob's own overrides. A panel-saved blob already carries the full family,
// so for it this is a no-op: its own values win token for token.

/** The family's tokens for the blob's mode, under the blob's own overrides. Returns the blob
 *  unchanged when it names no known family. */
export function expandThemePreset(theme: unknown): unknown {
  const blob: ThemeBlob | null = normalizeThemeBlob(theme);
  if (!blob || typeof blob.preset !== "string") return theme;
  const family = THEME_FAMILIES.find((f) => f.id === blob.preset);
  if (!family) return theme;
  const mode = blob.mode ?? "dark";
  return { ...blob, mode, overrides: { ...family[mode], ...(blob.overrides ?? {}) } };
}
