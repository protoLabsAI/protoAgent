import { THEME_FAMILIES } from "@protolabsai/ui/theming";
import { describe, expect, it } from "vitest";

import themeToolsPy from "../../../../src/tools/theme_tools.py?raw";
import { expandThemePreset } from "./themePreset";

describe("expandThemePreset", () => {
  const dracula = THEME_FAMILIES.find((f) => f.id === "dracula")!;

  it("fills a preset-only blob with the family's tokens for its mode", () => {
    const out = expandThemePreset({ mode: "light", preset: "dracula", overrides: {}, edits: [] }) as {
      overrides: Record<string, string>;
    };
    expect(out.overrides).toEqual(dracula.light);
  });

  it("keeps the blob's own overrides over the family's", () => {
    const out = expandThemePreset({
      mode: "dark",
      preset: "dracula",
      overrides: { "--pl-color-accent": "#8b0000" },
      edits: ["--pl-color-accent"],
    }) as { overrides: Record<string, string>; edits: string[] };
    expect(out.overrides).toEqual({ ...dracula.dark, "--pl-color-accent": "#8b0000" });
    expect(out.edits).toEqual(["--pl-color-accent"]);
  });

  it("defaults a preset blob with no mode to dark", () => {
    const out = expandThemePreset({ preset: "dracula" }) as { mode: string; overrides: Record<string, string> };
    expect(out.mode).toBe("dark");
    expect(out.overrides).toEqual(dracula.dark);
  });

  it("leaves custom-only, unknown-family and empty blobs alone", () => {
    const custom = { mode: "dark", overrides: { "--pl-color-bg": "#000" } };
    expect(expandThemePreset(custom)).toBe(custom);
    const unknown = { mode: "dark", preset: "hotdog", overrides: {} };
    expect(expandThemePreset(unknown)).toBe(unknown);
    expect(expandThemePreset(null)).toBeNull();
  });
});

// The agent's set_theme tool validates preset ids against its own list, because the families
// live here. Fail when the design system adds, renames or drops one.
describe("set_theme preset list", () => {
  it("matches the design system's theme families", () => {
    const block = themeToolsPy.slice(themeToolsPy.indexOf("THEME_FAMILIES: dict[str, str] = {"));
    const ids = [...block.slice(0, block.indexOf("\n}")).matchAll(/^\s+"([a-z0-9-]+)":/gm)].map((m) => m[1]);
    expect(ids).toEqual(THEME_FAMILIES.map((f) => f.id));
  });
});
