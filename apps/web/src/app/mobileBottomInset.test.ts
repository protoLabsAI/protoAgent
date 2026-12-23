// @vitest-environment node
import { describe, expect, it } from "vitest";

// Assert on the raw stylesheet text (same source-guard pattern as src/settings/devicesBind.test.ts).
// Vitest stubs CSS imports to empty modules by default, so `vitest.config.ts` opts these two
// files into processing (`test.css.include`) — that's what lets `?raw` return their real text.
import mobileShellCss from "./mobile-shell.css?raw";
import themeCss from "./theme.css?raw";

// #2086 — the mobile shell reserved the TOP safe-area inset (`.mshell-head`) but nothing
// reserved the bottom, so on a device with a home indicator the last content row sat flush
// against / under the indicator. The fix inserts `padding-bottom: max(env(safe-area-inset-bottom),
// 12px)` on the two real mobile scroll/surface regions: the chat surface (mobile-shell.css,
// scoped by the `.mshell` ancestor) and the pushed rail/plugin scroll body `.stage-body`
// (theme.css, inside the `@media (max-width: 767px)` breakpoint only).

// The exact inset value shared by both rules. `max(…, 12px)` keeps the pre-fix 12px gutter on
// devices with no home indicator and grows to clear the indicator where present.
const INSET = /padding-bottom:\s*max\(\s*env\(safe-area-inset-bottom\)\s*,\s*12px\s*\)/;
// The chat slot clears the home indicator by the inset less 12px (the full 34pt floated it).
const CHAT_INSET = /padding-bottom:\s*max\(\s*calc\(\s*env\(safe-area-inset-bottom\)\s*-\s*12px\s*\)\s*,\s*8px\s*\)/;

// Return the body of a top-level `@media` block by brace-matching, so assertions can be scoped
// to "inside the mobile breakpoint" vs "everywhere else".
function mediaBlock(css: string, header: string): string {
  const start = css.indexOf(header);
  if (start === -1) return "";
  const open = css.indexOf("{", start);
  if (open === -1) return "";
  let depth = 0;
  for (let i = open; i < css.length; i++) {
    if (css[i] === "{") depth++;
    else if (css[i] === "}" && --depth === 0) return css.slice(open + 1, i);
  }
  return css.slice(open + 1);
}

describe("mobile bottom safe-area inset (#2086)", () => {
  it("insets the chat surface so the composer clears the home indicator", () => {
    // `.mshell …` is scoped by the shell ancestor, which only mounts under 768px.
    const rule = /\.mshell\s+\.chat-session-slot\s*\{[^}]*\}/.exec(mobileShellCss);
    expect(rule, "expected a `.mshell .chat-session-slot` rule in mobile-shell.css").not.toBeNull();
    expect(rule![0]).toMatch(CHAT_INSET);
  });

  it("gives the mobile composer a side gutter so its border clears the curved screen corners", () => {
    const rule = /\.mshell\s+\.composer-wrap\s*\{[^}]*\}/.exec(mobileShellCss);
    expect(rule, "expected a `.mshell .composer-wrap` rule in mobile-shell.css").not.toBeNull();
    expect(rule![0]).toMatch(
      /padding-inline:\s*max\(\s*env\(safe-area-inset-left\)\s*,\s*10px\s*\)\s+max\(\s*env\(safe-area-inset-right\)\s*,\s*10px\s*\)/,
    );
  });

  it("insets the pushed rail/plugin scroll body (.stage-body) at the mobile breakpoint", () => {
    const mobile = mediaBlock(themeCss, "@media (max-width: 767px)");
    expect(mobile, "expected an @media (max-width: 767px) block in theme.css").not.toBe("");
    const rule = /\.stage-body\s*\{[^}]*\}/.exec(mobile);
    expect(rule, "expected a `.stage-body` rule inside @media (max-width: 767px)").not.toBeNull();
    expect(rule![0]).toMatch(INSET);
  });

  it("leaves desktop untouched — the bottom inset lives only under the mobile breakpoint", () => {
    // theme.css must not apply a bottom safe-area inset outside the mobile media query.
    const mobile = mediaBlock(themeCss, "@media (max-width: 767px)");
    const outsideMobile = themeCss.replace(mobile, "");
    expect(outsideMobile).not.toMatch(/padding-bottom:\s*max\(\s*env\(safe-area-inset-bottom\)/);
  });

  it("keeps every touched CSS comment free of the glued `*` `/` minifier trap", () => {
    // Mirror scripts/check-css-comments.mjs: a `*/` glued to identifier chars closes a comment
    // early and silently drops downstream rules from the minified bundle.
    const glued = /[A-Za-z0-9_.-]\*\/[A-Za-z0-9_.-]/;
    expect(mobileShellCss).not.toMatch(glued);
    expect(themeCss).not.toMatch(glued);
  });
});

// ds-8op bump: @protolabsai/ui-css 0.79 touch.css gives every `.pl-btn` a CENTRED ::after
// (top/left 50%, translate(-50%,-50%), 100% box) under (hover: none). The Work bar is a DS
// Button whose overlay must grow UPWARD only, so the status chips below keep their tap area.
describe("Work bar tap overlay vs the DS touch overlay", () => {
  const rule = /\.pl-btn\.mshell-work-handle::after\s*\{[^}]*\}/.exec(mobileShellCss)?.[0] ?? "";

  it("out-ranks the DS `.pl-btn::after` rule with the `.pl-btn.` prefix", () => {
    expect(rule, "expected a `.pl-btn.mshell-work-handle::after` rule in mobile-shell.css").not.toBe("");
    // No unprefixed rule left behind that the DS rule could out-rank.
    expect(mobileShellCss).not.toMatch(/(^|[\s,}])\.mshell-work-handle::after/);
  });

  it("resets the DS centring and stays anchored to the bar's bottom edge", () => {
    for (const decl of [
      /top:\s*auto/, /transform:\s*none/, /width:\s*auto/, /height:\s*auto/,
      /left:\s*0/, /right:\s*0/, /bottom:\s*0/, /min-height:\s*44px/,
    ]) {
      expect(rule).toMatch(decl);
    }
    expect(rule).not.toMatch(/50%/);
  });
});
