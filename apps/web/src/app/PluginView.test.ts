// The ADR 0026 theming-bridge payload (#2225): consoleTheme() must carry (1) the FULL
// computed --pl-* token map, keyed off @protolabsai/design's tokens.json, (2) the active
// light/dark `mode`, and (3) the original curated six keys — older plugin-kits bridge
// only those (their TOKEN_MAP), so they are the backward-compat contract. Also pins the
// live re-theme path: a `protoagent:theme` window event re-posts FRESH values (read at
// fire time, not captured at mount) to the mounted plugin iframe.
//
// jsdom + react-dom/client (the console has no @testing-library; the unit harness is
// `.test.ts` only, so we build elements with React.createElement rather than JSX).
// getComputedStyle is stubbed: jsdom doesn't resolve custom properties from stylesheets,
// and the stub makes every var's value deterministic — each resolves to a string derived
// from its own name (+ a `generation` counter), so asserting the value proves the exact
// var was read, and bumping the generation models an operator theme switch.
import { act, createElement as h } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import kitSource from "@protolabsai/ui/plugin-kit.js?raw";

import { resolveMenu } from "../contextMenu/registry";
import { useContextMenuStore } from "../contextMenu/store";
import { registeredKeybindings } from "../ext/keybindingRegistry";
import { useUI } from "../state/uiStore";
import { postToPluginView, resetPluginViewInbox, takePluginViewMessages } from "../lib/pluginViewInbox";
import { createPublishThrottle, consoleTheme, namespacePublishTopic, PL_TOKEN_VARS, PluginView, pluginIdFromView, pluginMenuType } from "./PluginView";
import { routePluginCodeOpen } from "../codeviewer/fromPlugin";
import { registerSlashDispatcher } from "../chat/slashDispatch";
import { closeRunInspector, useRunInspector } from "../runs/store";

// The code-open router is exercised on its own (codeviewer/fromPlugin.test.ts); here only the
// bridge's gate — which messages reach it — is under test.
vi.mock("../codeviewer/fromPlugin", async (orig) => ({
  ...(await orig<typeof import("../codeviewer/fromPlugin")>()),
  routePluginCodeOpen: vi.fn(async () => "pane"),
}));
import type { PluginView as PluginViewType } from "../lib/types";

// Tell React we're inside an act-capable environment so effect flushing is clean.
(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let generation = 0;
const varValue = (name: string) => `resolved(${name}:${generation})`;

beforeEach(() => {
  generation = 0;
  vi.spyOn(window, "getComputedStyle").mockImplementation(
    () => ({ getPropertyValue: varValue }) as unknown as CSSStyleDeclaration,
  );
});

afterEach(() => {
  vi.restoreAllMocks();
  document.documentElement.removeAttribute("data-theme");
});

describe("consoleTheme() — the bridge payload (#2225)", () => {
  it("includes the full computed --pl-* map, keyed off the design package's tokens.json", () => {
    // The derived var list is the design package's real token set — spot-check
    // well-known names, including kebab-cased multi-word and nested (status) tokens.
    for (const name of [
      "--pl-color-bg", "--pl-color-bg-raised", "--pl-color-fg-muted", "--pl-color-fg-on-accent",
      "--pl-color-accent", "--pl-color-border", "--pl-color-status-error", "--pl-font-mono",
      "--pl-radius", "--pl-space-4", "--pl-motion-fast",
    ]) {
      expect(PL_TOKEN_VARS).toContain(name);
    }
    // tokens.json's top-level `light` block is mode OVERRIDES of the same names, not
    // extra tokens — it must not leak fabricated var names into the list.
    expect(PL_TOKEN_VARS.filter((n) => n.startsWith("--pl-light"))).toEqual([]);
    expect(PL_TOKEN_VARS.length).toBeGreaterThan(40); // the shipped set is ~56 — guard a broken flatten

    // Every token var lands in the snapshot with its COMPUTED value.
    const theme = consoleTheme();
    for (const name of PL_TOKEN_VARS) expect(theme[name]).toBe(varValue(name));
  });

  it("keeps the six legacy curated keys, now read from the real --pl-color-* tokens", () => {
    // theme-base.css retired the old --bg/--fg/--border aliases (#2233), so the legacy
    // keys must read the real tokens: reading the retired vars sent "" to older kits.
    const theme = consoleTheme();
    for (const [key, source] of [
      ["bg", "--pl-color-bg"],
      ["bgPanel", "--pl-color-bg-raised"],
      ["fg", "--pl-color-fg"],
      ["fgMuted", "--pl-color-fg-muted"],
      ["brand", "--pl-color-accent"],
      ["border", "--pl-color-border"],
    ] as const) {
      expect(theme[key]).toBe(varValue(source));
      expect(theme[key]).not.toBe(""); // the retired-alias regression sent empties
    }
  });

  it("carries the active data-theme mode, falling back to the OS scheme when unforced", () => {
    // No data-theme force; jsdom's matchMedia matches no media feature → dark default.
    expect(consoleTheme().mode).toBe("dark");
    document.documentElement.setAttribute("data-theme", "light");
    expect(consoleTheme().mode).toBe("light");
    document.documentElement.setAttribute("data-theme", "dark");
    expect(consoleTheme().mode).toBe("dark");
  });
});

// The plugin id is the namespace EVERYTHING a page declares is forced into — the topics it
// publishes (ADR 0039), the chords it declares (#1457), its menu item ids (#3030) — so
// resolving it to "" doesn't degrade those features, it silently disables them.
describe("pluginIdFromView — the namespace source", () => {
  it("reads the surface key App stamps on", () => {
    expect(pluginIdFromView({ key: "plugin:boardy:board", path: "/plugins/boardy/board" })).toBe("boardy");
  });

  it("resolves a view page path — the PUBLIC namespace real plugins serve from", () => {
    // Manifests declare `path: /plugins/<id>/view` (ADR 0026); `/api/plugins/<id>/…` is the
    // plugin's gated DATA router. Matching only the /api form left every real view with no
    // namespace at all.
    expect(pluginIdFromView({ path: "/plugins/docs/view" })).toBe("docs");
    expect(pluginIdFromView({ path: "/plugins/notes/view?tab=open" })).toBe("notes");
    // …and the gated form still resolves, for a view served from the data router.
    expect(pluginIdFromView({ path: "/api/plugins/boardy/board" })).toBe("boardy");
    // A fleet-proxied slug prefix doesn't hide it either.
    expect(pluginIdFromView({ path: "/a/orbis/plugins/boardy/board" })).toBe("boardy");
  });

  it("has no namespace to offer for a path that isn't a plugin route", () => {
    expect(pluginIdFromView({ path: "/app/chat" })).toBe("");
  });
});

// A page's `protoagent:publish` topic is forced into its own plugin's namespace (ADR 0039's
// no-cross-dependency clause) the SAME way Python `registry.emit` does it — prefix only when
// missing, so a dotted topic keeps every segment. Before #4801 the host stripped the first
// segment first, so `view.status` from `cadview` wrongly collapsed to `cadview.status`.
describe("namespacePublishTopic — prefix-if-missing, like registry.emit", () => {
  it("prefixes a topic that isn't already under the plugin's namespace", () => {
    // The #4801 regression case: the first dotted segment must survive.
    expect(namespacePublishTopic("cadview", "view.status")).toBe("cadview.view.status");
    expect(namespacePublishTopic("cadview", "status")).toBe("cadview.status");
  });

  it("leaves a topic already equal to, or under, the plugin's namespace alone", () => {
    expect(namespacePublishTopic("cadview", "cadview.view.status")).toBe("cadview.view.status");
    expect(namespacePublishTopic("cadview", "cadview")).toBe("cadview");
  });

  it("still forces a foreign-namespaced topic into the page's own id — never publishes under `other`", () => {
    expect(namespacePublishTopic("cadview", "other.x")).toBe("cadview.other.x");
  });

  it("passes the topic through untouched when there's no plugin id to force into", () => {
    expect(namespacePublishTopic("", "view.status")).toBe("view.status");
  });
});

// The tab strip fuses to the panel card via DS `<Tabs attached>` (DS 0.63 card 2) — the job
// the local `.pl-appshell__col > .pl-tabs` override used to do before it was deleted. In a
// rail/dock column the strip must carry it (`.pl-tabs--attached`, on the responsive
// `.pl-tabs-wrap`); embedded Configure renders `plugin-view--embedded`, not a column card, so
// it must NOT — otherwise it'd sprout a top border/radius the dialog never wanted.
describe("PluginView — the tab strip attaches to the panel only in a column", () => {
  let container: HTMLElement;
  let root: Root;

  const tabbed = (): PluginViewType => ({
    id: "main", label: "Boardy", path: "/api/plugins/boardy/main", key: "plugin:boardy:main",
    tabs: [
      { id: "a", label: "A", path: "/api/plugins/boardy/a" },
      { id: "b", label: "B", path: "/api/plugins/boardy/b" },
    ],
  });

  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, status: 200 })));
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  it("marks a multi-tab rail view's strip attached, and leaves embedded Configure detached", async () => {
    await act(async () => {
      root.render(h(PluginView, { view: tabbed() }));
    });
    expect(container.querySelectorAll(".pl-tab").length).toBeGreaterThan(1); // the strip rendered
    expect(container.querySelector(".pl-tabs--attached")).not.toBeNull();

    await act(async () => {
      root.render(h(PluginView, { view: tabbed(), embedded: true }));
    });
    expect(container.querySelectorAll(".pl-tab").length).toBeGreaterThan(1); // still a multi-tab strip
    expect(container.querySelector(".pl-tabs--attached")).toBeNull();
  });
});

describe("PluginView — the frame's permissions (#4286)", () => {
  let container: HTMLElement;
  let root: Root;

  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, status: 200 })));
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  it("delegates fullscreen (and keeps clipboard) without widening the sandbox", async () => {
    await act(async () => {
      root.render(h(PluginView, { view: { id: "main", label: "Boardy", path: "/api/plugins/boardy/main", key: "plugin:boardy:main" } }));
    });
    for (let i = 0; i < 10 && !container.querySelector("iframe"); i++) {
      await act(async () => {
        await new Promise((r) => setTimeout(r, 0));
      });
    }
    const frame = container.querySelector("iframe")!;
    expect(frame).toBeTruthy();
    const allow = (frame.getAttribute("allow") ?? "").split(";").map((s) => s.trim());
    // Without `fullscreen` a <video controls> fullscreen button does nothing and
    // requestFullscreen() rejects inside the plugin page.
    expect(allow).toEqual(["clipboard-read", "clipboard-write", "fullscreen"]);
    expect(frame.hasAttribute("allowfullscreen")).toBe(true);
    expect(frame.getAttribute("sandbox")).toBe(
      "allow-scripts allow-forms allow-same-origin allow-popups allow-popups-to-escape-sandbox allow-pointer-lock allow-downloads",
    );
  });
});

describe("PluginView — the protoagent:theme re-post carries updated values", () => {
  let container: HTMLElement;
  let root: Root;

  beforeEach(() => {
    // The reachability probe must succeed so the iframe mounts.
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, status: 200 })));
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("re-posts the fresh full payload (legacy six + --pl-* map + mode) on a theme change", async () => {
    const view: PluginViewType = {
      id: "main", label: "Test", path: "/api/plugins/testplug/main", key: "plugin:testplug:main",
    };
    await act(async () => {
      root.render(h(PluginView, { view }));
    });
    // Flush the async probe (fetch → setReachable) until the iframe is mounted.
    for (let i = 0; i < 10 && !container.querySelector("iframe"); i++) {
      await act(async () => {
        await Promise.resolve();
      });
    }
    const frame = container.querySelector("iframe");
    expect(frame).not.toBeNull();
    // Fire the iframe's load — jsdom never navigates it, but a real frame always loads
    // before the operator can touch the theme, and posts are gated on it: an unnavigated
    // frame is still about:blank on the CONSOLE's origin (`tauri://localhost` in the
    // desktop app), so a post targeted at the sidecar origin is refused by the browser.
    await act(async () => {
      frame!.dispatchEvent(new Event("load"));
    });
    const post = vi
      .spyOn(frame!.contentWindow!, "postMessage")
      .mockImplementation(() => {});

    // The operator switches theme: every var now resolves to a new value and light is
    // forced. The re-theme handler must read these at FIRE time, not mount time.
    generation = 1;
    document.documentElement.setAttribute("data-theme", "light");
    act(() => {
      window.dispatchEvent(new Event("protoagent:theme"));
    });

    const themed = post.mock.calls
      .map((c) => c[0] as { type?: string; theme?: Record<string, string> })
      .filter((m) => m?.type === "protoagent:theme");
    expect(themed.length).toBe(1);
    const theme = themed[0].theme!;
    expect(theme.mode).toBe("light");
    expect(theme.bg).toBe("resolved(--pl-color-bg:1)");
    expect(theme.bg).not.toBe("");
    expect(theme.brand).toBe("resolved(--pl-color-accent:1)");
    expect(theme.brand).not.toBe("");
    for (const name of PL_TOKEN_VARS) expect(theme[name]).toBe(varValue(name));
  });

  it("posts nothing to a frame that hasn't loaded yet (about:blank inherits the console origin)", async () => {
    // Before the frame navigates it's about:blank, which INHERITS the console's origin —
    // `tauri://localhost` in the desktop app. Posting there targeted at the sidecar origin
    // is refused by the browser ("Unable to post message to http://127.0.0.1:7870.
    // Recipient has origin tauri://localhost") and nothing is listening anyway, so the
    // only effect was console noise. handleLoad posts the fresh theme once it loads.
    const view: PluginViewType = {
      id: "main", label: "Test", path: "/api/plugins/testplug/main", key: "plugin:testplug:main",
    };
    await act(async () => {
      root.render(h(PluginView, { view }));
    });
    for (let i = 0; i < 10 && !container.querySelector("iframe"); i++) {
      await act(async () => {
        await Promise.resolve();
      });
    }
    const frame = container.querySelector("iframe");
    expect(frame).not.toBeNull();
    const post = vi.spyOn(frame!.contentWindow!, "postMessage").mockImplementation(() => {});

    act(() => {
      window.dispatchEvent(new Event("protoagent:theme"));
    });
    expect(post).not.toHaveBeenCalled();

    // …and once it loads, the same event lands.
    await act(async () => {
      frame!.dispatchEvent(new Event("load"));
    });
    act(() => {
      window.dispatchEvent(new Event("protoagent:theme"));
    });
    expect(post.mock.calls.some((c) => (c[0] as { type?: string })?.type === "protoagent:theme")).toBe(true);
  });
});

// ── The context-menu bridge (#3030) ─────────────────────────────────────────────────────
// A right-click inside a plugin's iframe is invisible to the host (another document, and
// cross-origin under the desktop app), so the PAGE reports it. These pin the host half:
// what it accepts, where the menu lands, what the item does when chosen, and that nothing
// outlives the frame.
describe("PluginView — embedded mode", () => {
  let container: HTMLElement;
  let root: Root;

  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, status: 200 })));
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("routes Escape from the trusted preview frame to its host", async () => {
    const view = { id: "preview", label: "Preview", path: "/plugins/agent_browser/panel?embed=preview" };
    const onEscape = vi.fn();
    await act(async () => root.render(h(PluginView, { view, embedded: true, onEscape })));
    const frame = container.querySelector("iframe")!;
    const escape = (origin: string) => window.dispatchEvent(new MessageEvent("message", {
      source: frame.contentWindow, origin, data: { type: "protoagent:keydown", combo: "escape" },
    }));
    escape("https://foreign.example");
    expect(onEscape).not.toHaveBeenCalled();
    escape(window.location.origin);
    expect(onEscape).toHaveBeenCalledTimes(1);
  });

  it("keeps the iframe bridge but ignores rail background-mount requests", async () => {
    const view: PluginViewType = {
      id: "projects",
      label: "Projects",
      path: "/plugins/boardy/config/projects",
      key: "plugin:boardy:settings:projects",
    };
    await act(async () => {
      root.render(h(PluginView, { view, embedded: true }));
    });
    for (let i = 0; i < 10 && !container.querySelector("iframe"); i++) {
      await act(async () => {
        await Promise.resolve();
      });
    }
    const frame = container.querySelector("iframe")!;
    expect(frame).toBeTruthy();
    expect(container.querySelector(".plugin-view--embedded")).toBeTruthy();
    await act(async () => {
      frame.dispatchEvent(new Event("load"));
      window.dispatchEvent(new MessageEvent("message", {
        source: frame.contentWindow,
        origin: window.location.origin,
        data: { type: "protoagent:subscribe", patterns: ["boardy.#"], background: true },
      }));
    });
    expect(useUI.getState().pluginBackground[view.key!]).toBeUndefined();
  });

  it("isolates Configure shortcuts and rejects a navigated frame's foreign-origin messages", async () => {
    const view: PluginViewType = {
      id: "projects",
      label: "Projects",
      path: "/plugins/boardy/config/projects",
      key: "plugin:boardy:settings:projects",
    };
    await act(async () => {
      root.render(h(PluginView, { view, embedded: true }));
    });
    for (let i = 0; i < 10 && !container.querySelector("iframe"); i++) {
      await act(async () => Promise.resolve());
    }
    const frame = container.querySelector("iframe")!;
    const registration = {
      type: "protoagent:keybindings",
      bindings: [{ id: "refresh", label: "Refresh", keys: "mod+r" }],
    };

    await act(async () => {
      window.dispatchEvent(new MessageEvent("message", {
        source: frame.contentWindow,
        origin: "https://foreign.example",
        data: registration,
      }));
    });
    expect(registeredKeybindings().some((binding) => binding.id.includes("boardy"))).toBe(false);

    await act(async () => {
      window.dispatchEvent(new MessageEvent("message", {
        source: frame.contentWindow,
        origin: window.location.origin,
        data: registration,
      }));
    });
    expect(registeredKeybindings().map((binding) => binding.id)).toContain(
      "plugin.boardy.settings.projects.refresh",
    );

    // Firing the chord posts back to the plugin page's OWN origin, never a "*" wildcard.
    const post = vi.spyOn(frame.contentWindow!, "postMessage");
    registeredKeybindings()
      .find((binding) => binding.id === "plugin.boardy.settings.projects.refresh")!
      .run(new KeyboardEvent("keydown"));
    expect(post).toHaveBeenCalledWith(
      { type: "protoagent:keybinding", id: "refresh" },
      window.location.origin,
    );
    post.mockRestore();
  });

  it("surfaces the owning plugin's unloaded state instead of mounting a 404 page", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: false, status: 404 })));
    const view: PluginViewType = {
      id: "projects",
      label: "Projects",
      path: "/plugins/boardy/config/projects",
      key: "plugin:boardy:settings:projects",
      pluginLoaded: false,
    };
    await act(async () => {
      root.render(h(PluginView, { view, embedded: true }));
      await Promise.resolve();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(600);
    });

    expect(container.querySelector("iframe")).toBeNull();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain("isn’t mounted yet");
  });

  it("retries a failed page probe in place", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({ ok: false, status: 404 })
      .mockResolvedValueOnce({ ok: false, status: 404 })
      .mockResolvedValueOnce({ ok: true, status: 200 });
    vi.stubGlobal("fetch", fetchMock);
    const view: PluginViewType = {
      id: "projects",
      label: "Projects",
      path: "/plugins/boardy/config/projects",
      key: "plugin:boardy:settings:projects",
    };
    await act(async () => {
      root.render(h(PluginView, { view, embedded: true }));
      await Promise.resolve();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(600);
    });
    expect(container.querySelector('[role="alert"]')).toBeTruthy();

    const retry = [...container.querySelectorAll("button")].find((button) => button.textContent === "Retry")!;
    await act(async () => {
      retry.dispatchEvent(new MouseEvent("click", { bubbles: true }));
      await Promise.resolve();
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(container.querySelector("iframe")).toBeTruthy();
  });
});

describe("PluginView — the plugin context-menu bridge (#3030)", () => {
  let container: HTMLElement;
  let root: Root;

  const view: PluginViewType = {
    id: "main", label: "Boardy", path: "/api/plugins/boardy/main", key: "plugin:boardy:main",
  };

  // Mount, flush the reachability probe, and fire the frame's load — the state every
  // bridge message arrives in.
  async function mountLoaded() {
    await act(async () => {
      root.render(h(PluginView, { view }));
    });
    for (let i = 0; i < 10 && !container.querySelector("iframe"); i++) {
      await act(async () => {
        await Promise.resolve();
      });
    }
    const frame = container.querySelector("iframe")!;
    await act(async () => {
      frame.dispatchEvent(new Event("load"));
    });
    // jsdom lays nothing out, so pin a real frame rect: the menu lands in HOST coordinates
    // (rect origin + the page's own clientX/clientY), and a 0×0 frame is treated as hidden.
    vi.spyOn(frame, "getBoundingClientRect").mockReturnValue({
      left: 300, top: 80, width: 900, height: 600,
    } as DOMRect);
    return frame;
  }

  // A message as the console sees it: from THIS frame's window (the host's trust check).
  const fromFrame = (frame: HTMLIFrameElement, data: unknown) =>
    act(() => {
      window.dispatchEvent(new MessageEvent("message", {
        data,
        source: frame.contentWindow,
        origin: window.location.origin,
      }));
    });

  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, status: 200 })));
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    useContextMenuStore.getState().close();
    vi.unstubAllGlobals();
  });

  it("opens the console menu for a right-click the page reported, positioned in the frame", async () => {
    const frame = await mountLoaded();

    await fromFrame(frame, {
      type: "protoagent:contextmenu:open",
      x: 120,
      y: 40,
      items: [{ id: "copy-id", label: "Copy ID", icon: "clipboard" }, { divider: true }, { id: "delete", label: "Delete", danger: true }],
    });

    const state = useContextMenuStore.getState();
    expect(state.open).toBe(true);
    expect(state.type).toBe(pluginMenuType("boardy"));
    expect([state.x, state.y]).toEqual([420, 120]);

    // What the renderer would show: the plugin's items, namespaced, plus the console's own
    // Configure… — a page that suppressed the browser menu never leaves an empty one.
    const entries = resolveMenu(state.type, state.ctx);
    expect(entries.map((e) => e.id)).toEqual([
      "plugin.boardy.copy-id",
      "plugin.boardy.delete.__divider",
      "plugin.boardy.delete",
      "plugin-view-div",
      "plugin-view-configure",
    ]);
  });

  it("clamps a page-supplied position into the frame — a plugin can't menu over the console", async () => {
    const frame = await mountLoaded();

    await fromFrame(frame, { type: "protoagent:contextmenu:open", x: 99999, y: 99999, items: [{ id: "a" }] });

    const state = useContextMenuStore.getState();
    expect([state.x, state.y]).toEqual([300 + 900, 80 + 600]);
  });

  it("posts the chosen item back with the id the PAGE knows, not the namespaced one", async () => {
    const frame = await mountLoaded();
    const post = vi.spyOn(frame.contentWindow!, "postMessage").mockImplementation(() => {});

    await fromFrame(frame, {
      type: "protoagent:contextmenu:open",
      x: 10, y: 10,
      items: [{ id: "copy-id", label: "Copy ID" }],
    });
    const state = useContextMenuStore.getState();
    const item = resolveMenu(state.type, state.ctx).find((e) => e.id === "plugin.boardy.copy-id");
    act(() => {
      (item as { run: (ctx: unknown, helpers: { close: () => void }) => void }).run(state.ctx, {
        close: () => useContextMenuStore.getState().close(),
      });
    });

    expect(post.mock.calls.map((c) => c[0])).toContainEqual({
      type: "protoagent:contextmenu:action",
      itemId: "copy-id",
    });
    expect(useContextMenuStore.getState().open).toBe(false); // choosing an item closes it
  });

  it("a bare open uses the set the page registered earlier; re-registering replaces it", async () => {
    const frame = await mountLoaded();
    await fromFrame(frame, {
      type: "protoagent:contextmenu:register",
      items: [{ id: "one", label: "One" }, { id: "two", label: "Two" }],
    });
    await fromFrame(frame, { type: "protoagent:contextmenu:open", x: 5, y: 5 });
    let state = useContextMenuStore.getState();
    expect(resolveMenu(state.type, state.ctx).map((e) => e.id)).toContain("plugin.boardy.two");

    // A view that drops an item must not leave a ghost entry firing into a page that
    // forgot about it (the keybinding bridge's rule).
    await fromFrame(frame, { type: "protoagent:contextmenu:register", items: [{ id: "one", label: "One" }] });
    await fromFrame(frame, { type: "protoagent:contextmenu:open", x: 5, y: 5 });
    state = useContextMenuStore.getState();
    const ids = resolveMenu(state.type, state.ctx).map((e) => e.id);
    expect(ids).toContain("plugin.boardy.one");
    expect(ids).not.toContain("plugin.boardy.two");
  });

  it("won't open a menu for a hidden view — a background-delivery frame measures 0×0", async () => {
    // `background: true` (#1640) keeps a view mounted while another surface is showing; App
    // display:none's it. Its right-click would otherwise land in the console's top-left.
    const frame = await mountLoaded();
    vi.spyOn(frame, "getBoundingClientRect").mockReturnValue({
      left: 0, top: 0, width: 0, height: 0,
    } as DOMRect);

    await fromFrame(frame, { type: "protoagent:contextmenu:open", x: 5, y: 5, items: [{ id: "a" }] });
    expect(useContextMenuStore.getState().open).toBe(false);
  });

  it("ignores a menu message that didn't come from this frame's window", async () => {
    const frame = await mountLoaded();
    await act(() => {
      // Another frame / an opener page trying to drive this view's menu.
      window.dispatchEvent(
        new MessageEvent("message", {
          data: { type: "protoagent:contextmenu:open", x: 1, y: 1, items: [{ id: "spoofed" }] },
          source: window,
        }),
      );
    });
    expect(useContextMenuStore.getState().open).toBe(false);
    void frame;
  });

  it("closes its menu and drops its registration when the view goes away", async () => {
    const frame = await mountLoaded();
    await fromFrame(frame, { type: "protoagent:contextmenu:open", x: 5, y: 5, items: [{ id: "a" }] });
    const type = useContextMenuStore.getState().type;
    expect(useContextMenuStore.getState().open).toBe(true);

    act(() => root.unmount());
    // An open menu whose items post into a dead frame must not survive it…
    expect(useContextMenuStore.getState().open).toBe(false);
    // …nor the registration that would resolve them.
    expect(resolveMenu(type, { entries: [] })).toEqual([]);

    root = createRoot(container); // afterEach unmounts again — harmless on a fresh root
  });
});

// ── Host → page deliveries (#3617) ──────────────────────────────────────────────────────
// A chat chip queues "show v2" for the Artifact view and opens it; the view may not be
// mounted yet, or mounted but still loading. The host posts the queued message only once
// the page says it is LISTENING (`protoagent:ready`), and straight away after that.
describe("PluginView — the host → page inbox (#3617)", () => {
  let container: HTMLElement;
  let root: Root;

  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, status: 200 })));
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    resetPluginViewInbox();
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
    resetPluginViewInbox();
  });

  const view: PluginViewType = {
    id: "artifact", label: "Artifact", path: "/plugins/artifact/view", key: "plugin:artifact:artifact",
  };

  async function mountFrame() {
    await act(async () => {
      root.render(h(PluginView, { view }));
    });
    for (let i = 0; i < 10 && !container.querySelector("iframe"); i++) {
      await act(async () => Promise.resolve());
    }
    return container.querySelector("iframe")!;
  }

  const ready = (frame: HTMLIFrameElement, origin = window.location.origin) =>
    act(async () => {
      window.dispatchEvent(new MessageEvent("message", { source: frame.contentWindow, origin, data: { type: "protoagent:ready" } }));
    });

  it("holds a message queued before the page is ready, then delivers it on ready", async () => {
    postToPluginView(view.key!, { type: "protoArtifact:select", id: "a-1", ver: 2 });
    const frame = await mountFrame();
    const post = vi.spyOn(frame.contentWindow!, "postMessage").mockImplementation(() => {});
    await act(async () => {
      frame.dispatchEvent(new Event("load"));
    });
    const selects = () => post.mock.calls.filter((c) => (c[0] as { type?: string })?.type === "protoArtifact:select");
    expect(selects()).toHaveLength(0); // loaded ≠ listening
    await ready(frame);
    expect(selects()).toHaveLength(1);
    expect(selects()[0]).toEqual([{ type: "protoArtifact:select", id: "a-1", ver: 2 }, window.location.origin]);
    // Delivered once — drained, not replayed on the next ready ping.
    await ready(frame);
    expect(selects()).toHaveLength(1);
    // Once ready, a new message goes straight in.
    act(() => {
      postToPluginView(view.key!, { type: "protoArtifact:select", id: "a-1", ver: 3 });
    });
    expect(selects()).toHaveLength(2);
    expect(takePluginViewMessages(view.key!)).toEqual([]);
  });

  it("a ready ping from a foreign origin or another window doesn't release the queue", async () => {
    const frame = await mountFrame();
    const post = vi.spyOn(frame.contentWindow!, "postMessage").mockImplementation(() => {});
    postToPluginView(view.key!, { type: "protoArtifact:select", id: "a-1", ver: 1 });
    await ready(frame, "https://foreign.example");
    await act(async () => {
      window.dispatchEvent(new MessageEvent("message", { source: window, origin: window.location.origin, data: { type: "protoagent:ready" } }));
    });
    expect(post.mock.calls.some((c) => (c[0] as { type?: string })?.type === "protoArtifact:select")).toBe(false);
    expect(takePluginViewMessages(view.key!)).toHaveLength(1); // still queued for the real page
  });

  it("another view's queue is left alone", async () => {
    const frame = await mountFrame();
    const post = vi.spyOn(frame.contentWindow!, "postMessage").mockImplementation(() => {});
    await ready(frame);
    act(() => {
      postToPluginView("plugin:other:main", { type: "other:x" });
    });
    expect(post.mock.calls.some((c) => (c[0] as { type?: string })?.type === "other:x")).toBe(false);
    expect(takePluginViewMessages("plugin:other:main")).toEqual([{ type: "other:x" }]);
  });
});


// `protoagent:code:open` (the Artifact panel's code-linked diagrams, ADR 0038 amendment) reaches
// the router only from THIS plugin iframe at its page's origin — never from a nested sandboxed
// frame posting to the top, another window, or a foreign origin.
describe("PluginView — protoagent:code:open", () => {
  let container: HTMLElement;
  let root: Root;
  const view: PluginViewType = {
    id: "artifact", label: "Artifact", path: "/plugins/artifact/view", key: "plugin:artifact:artifact",
  };
  const MSG = { type: "protoagent:code:open", project: "demo", path: "src/a.py", line: 3, end_line: 5, note: "n" };

  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, status: 200 })));
    vi.mocked(routePluginCodeOpen).mockClear();
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
  });

  async function mountFrame() {
    await act(async () => {
      root.render(h(PluginView, { view }));
    });
    for (let i = 0; i < 10 && !container.querySelector("iframe"); i++) {
      await act(async () => Promise.resolve());
    }
    return container.querySelector("iframe")!;
  }
  const post = (source: MessageEventSource | null, origin: string, data: unknown) =>
    act(async () => {
      window.dispatchEvent(new MessageEvent("message", { source, origin, data }));
    });

  it("routes a well-formed target from its own frame", async () => {
    const frame = await mountFrame();
    await post(frame.contentWindow, window.location.origin, MSG);
    expect(routePluginCodeOpen).toHaveBeenCalledTimes(1);
    expect(vi.mocked(routePluginCodeOpen).mock.calls[0][0]).toEqual({
      project: "demo", path: "src/a.py", line: 3, endLine: 5, note: "n",
    });
  });

  it("carries an explicit open_in destination through to the router", async () => {
    const frame = await mountFrame();
    await post(frame.contentWindow, window.location.origin, { ...MSG, open_in: "editor" });
    expect(vi.mocked(routePluginCodeOpen).mock.calls[0][0]).toMatchObject({ openIn: "editor" });
  });

  it("ignores another window, a foreign origin, and a path outside the fence", async () => {
    const frame = await mountFrame();
    await post(window, window.location.origin, MSG); // not the plugin frame (e.g. a nested one posting to top)
    await post(frame.contentWindow, "null", MSG); // an opaque (sandboxed) origin
    await post(frame.contentWindow, "https://foreign.example", MSG);
    await post(frame.contentWindow, window.location.origin, { ...MSG, path: "../../etc/passwd" });
    expect(routePluginCodeOpen).not.toHaveBeenCalled();
  });
});

// `protoagent:chat:compose` — the view DRAFTS a chat message (never sends). Same gate as the
// other messages: THIS iframe, at its page's origin. The seam is the real one: a registered
// visible slot with a session receives the prefill synchronously.
describe("PluginView — protoagent:chat:compose", () => {
  let container: HTMLElement;
  let root: Root;
  let off: () => void;
  let prefill: ReturnType<typeof vi.fn<(text: string) => void>>;
  let run: ReturnType<typeof vi.fn<(raw: string) => boolean>>;
  const view: PluginViewType = { id: "atlas", label: "Atlas", path: "/plugins/atlas/view", key: "plugin:atlas:atlas" };
  const MSG = { type: "protoagent:chat:compose", text: "What does the Login button do?" };

  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, status: 200 })));
    prefill = vi.fn<(text: string) => void>();
    run = vi.fn<(raw: string) => boolean>(() => true);
    off = registerSlashDispatcher({ run, sessionId: "s1", surfaceActive: true, prefillDraft: prefill });
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    off();
    vi.unstubAllGlobals();
  });

  async function mountFrame() {
    await act(async () => {
      root.render(h(PluginView, { view }));
    });
    for (let i = 0; i < 10 && !container.querySelector("iframe"); i++) {
      await act(async () => Promise.resolve());
    }
    return container.querySelector("iframe")!;
  }
  const post = (source: MessageEventSource | null, origin: string, data: unknown) =>
    act(async () => {
      window.dispatchEvent(new MessageEvent("message", { source, origin, data }));
    });

  it("prefills the visible composer from its own frame — and never sends, even when asked", async () => {
    const frame = await mountFrame();
    await post(frame.contentWindow, window.location.origin, { ...MSG, send: true, sessionId: "other", agent: "x" });
    expect(prefill).toHaveBeenCalledTimes(1);
    expect(prefill).toHaveBeenCalledWith(MSG.text);
    expect(run).not.toHaveBeenCalled();
  });

  it("ignores another window, an opaque or foreign origin, and an over-cap payload", async () => {
    const frame = await mountFrame();
    await post(window, window.location.origin, MSG);
    await post(frame.contentWindow, "null", MSG);
    await post(frame.contentWindow, "https://foreign.example", MSG);
    await post(frame.contentWindow, window.location.origin, { ...MSG, text: "x".repeat(4097) });
    expect(prefill).not.toHaveBeenCalled();
  });
});

// `protoagent:run:open` (#4726) — the org chart's "View run". Same gate as the others: THIS
// iframe at its page's origin; the id is shape-checked before the run drawer opens on it.
describe("PluginView — protoagent:run:open", () => {
  let container: HTMLElement;
  let root: Root;
  const view: PluginViewType = {
    id: "orgchart", label: "Org chart", path: "/plugins/orgchart/view", key: "plugin:orgchart:orgchart",
  };
  const MSG = { type: "protoagent:run:open", run_id: "e2" };

  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, status: 200 })));
    closeRunInspector();
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
    closeRunInspector();
  });

  async function mountFrame() {
    await act(async () => {
      root.render(h(PluginView, { view }));
    });
    for (let i = 0; i < 10 && !container.querySelector("iframe"); i++) {
      await act(async () => Promise.resolve());
    }
    return container.querySelector("iframe")!;
  }
  const post = (source: MessageEventSource | null, origin: string, data: unknown) =>
    act(async () => {
      window.dispatchEvent(new MessageEvent("message", { source, origin, data }));
    });

  it("opens the run inspector on the id its own frame names", async () => {
    const frame = await mountFrame();
    await post(frame.contentWindow, window.location.origin, MSG);
    expect(useRunInspector.getState().runId).toBe("e2");
  });

  it("ignores another window, a foreign origin, and an id that isn't one", async () => {
    const frame = await mountFrame();
    await post(window, window.location.origin, MSG);
    await post(frame.contentWindow, "https://foreign.example", MSG);
    await post(frame.contentWindow, window.location.origin, { ...MSG, run_id: "has space" });
    await post(frame.contentWindow, window.location.origin, { ...MSG, run_id: 42 });
    expect(useRunInspector.getState().runId).toBeNull();
  });
});


describe("createPublishThrottle", () => {
  it("coalesces each topic for 100 ms with the last value winning", () => {
    const throttle = createPublishThrottle();
    throttle.push("a.x", { value: 1 }, 0);
    throttle.push("a.x", { value: 2 }, 50);
    throttle.push("a.y", {}, 60);
    expect(throttle.drain(99)).toEqual({ events: [], drops: 1 });
    expect(throttle.drain(100)).toEqual({ events: [
      { topic: "a.x", data: { value: 2 } }, { topic: "a.y", data: {} },
    ], drops: 0 });
    expect(throttle.drain(200).events).toEqual([]);
  });

  it("allows 20 in a burst, drops excess, and refills 10 per second per view", () => {
    const throttle = createPublishThrottle();
    for (let i = 0; i < 25; i++) throttle.push(`a.${i}`, {}, 0);
    const first = throttle.drain(100);
    expect(first.events).toHaveLength(20);
    expect(first.drops).toBe(5);
    for (let i = 0; i < 12; i++) throttle.push(`a.${i}`, {}, 100);
    const next = throttle.drain(1100);
    expect(next.events).toHaveLength(10);
    expect(next.drops).toBe(2);
    const other = createPublishThrottle();
    other.push("a.x", {}, 0);
    expect(other.drain(100).events).toHaveLength(1);
  });

  it("bounds pending distinct topics and caps refill at the burst size", () => {
    const throttle = createPublishThrottle();
    for (let i = 0; i < 300; i++) throttle.push(`a.${i}`, {}, 0);
    expect(throttle.drain(100)).toMatchObject({ drops: 280 });
    for (let i = 0; i < 25; i++) throttle.push(`a.${i}`, {}, 100);
    expect(throttle.drain(100000).events).toHaveLength(20);
  });
});


describe("PluginView publish relay", () => {
  let container: HTMLDivElement;
  let root: Root;
  const response = { ok: true, status: 200, json: async () => ({ token: "view-token" }) };
  const view: PluginViewType = { id: "cadview", label: "CAD", path: "/plugins/cadview/view", key: "plugin:cadview:main" };

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "setTimeout", "clearTimeout", "performance"] });
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  const advance = async () => {
    await act(async () => { await vi.advanceTimersByTimeAsync(200); });
  };
  const post = (value: number, topic = "status") => {
    const frame = container.querySelector("iframe")!;
    window.dispatchEvent(new MessageEvent("message", {
      source: frame.contentWindow, origin: window.location.origin,
      data: { type: "protoagent:publish", topic, data: { value } },
    }));
  };

  it("relays the published kit's publish frames with the plugin-bound token", async () => {
    const fetchMock = vi.fn(async () => response);
    vi.stubGlobal("fetch", fetchMock);
    await act(async () => { root.render(h(PluginView, { view })); });
    const frame = container.querySelector("iframe")!;
    const kitWindow = new EventTarget() as EventTarget & { parent: { postMessage: (data: unknown) => void } };
    kitWindow.parent = { postMessage: (data) => {
      window.dispatchEvent(new MessageEvent("message", {
        source: frame.contentWindow, origin: window.location.origin, data,
      }));
    } };
    const kit = new Function("window", "location", "sessionStorage",
      `${kitSource.replace(/^export /gm, "")}\nreturn window.protoPluginView;`)(
      kitWindow, { pathname: view.path }, { getItem: () => null, setItem: vi.fn() },
    );
    kit.publish("view.status", { value: 1 });
    kit.publish("view.status", { value: 2 });
    kit.publish("other.status", { value: 3 });
    await advance();
    const calls = fetchMock.mock.calls as unknown as Array<[string, RequestInit]>;
    const publishes = calls.filter(([url]) => url.endsWith("/api/events/publish"));
    expect(publishes.map(([, init]) => JSON.parse(init.body as string))).toEqual([
      { topic: "cadview.view.status", data: { value: 2 } },
      { topic: "cadview.other.status", data: { value: 3 } },
    ]);
    for (const [, init] of publishes) {
      expect(init.headers).toMatchObject({ "X-Plugin-View-Token": "view-token" });
    }
  });

  it.each([
    [{ topic: "status", name: "ignored" }, "cadview.status"],
    [{ topic: 123, name: "status" }, "cadview.status"],
    [{ name: "other.status" }, "cadview.other.status"],
    [{ name: "cadview:status" }, "cadview.status"],
    [{ name: "other:status" }, "cadview.other:status"],
    [{ topic: "cadview:status" }, "cadview.cadview:status"],
    [{ topic: 123, name: null }, null],
    [{}, null],
  ])("validates publish topic aliases: %j", async (fields, expected) => {
    const fetchMock = vi.fn(async () => response);
    vi.stubGlobal("fetch", fetchMock);
    await act(async () => { root.render(h(PluginView, { view })); });
    const frame = container.querySelector("iframe")!;
    window.dispatchEvent(new MessageEvent("message", {
      source: frame.contentWindow, origin: window.location.origin,
      data: { type: "protoagent:publish", ...fields, data: { value: 1 } },
    }));
    await advance();
    const calls = fetchMock.mock.calls as unknown as Array<[string, RequestInit]>;
    const publishes = calls.filter(([url]) => url.endsWith("/api/events/publish"));
    expect(publishes.map(([, init]) => JSON.parse(init.body as string))).toEqual(
      expected ? [{ topic: expected, data: { value: 1 } }] : [],
    );
  });

  it("coalesces publishes with the plugin-bound token and cancels on unmount", async () => {
    const fetchMock = vi.fn(async () => response);
    const debug = vi.spyOn(console, "debug").mockImplementation(() => {});
    vi.stubGlobal("fetch", fetchMock);
    await act(async () => { root.render(h(PluginView, { view })); });
    post(1);
    post(2);
    await advance();
    const calls = fetchMock.mock.calls as unknown as Array<[string, RequestInit]>;
    const mint = calls.find(([url]) => url.endsWith("/api/events/publish-token"));
    expect(JSON.parse(mint![1].body as string)).toEqual({ plugin_id: "cadview" });
    const publishes = calls.filter(([url]) => url.endsWith("/api/events/publish"));
    expect(publishes).toHaveLength(1);
    expect(publishes[0][1].headers).toMatchObject({ "X-Plugin-View-Token": "view-token" });
    expect(JSON.parse(publishes[0][1].body as string)).toEqual({ topic: "cadview.status", data: { value: 2 } });
    expect(debug).toHaveBeenCalledWith("[plugin publish] dropped 1 events (cadview)");
    post(3);
    act(() => root.unmount());
    const count = fetchMock.mock.calls.length;
    await advance();
    expect(fetchMock).toHaveBeenCalledTimes(count);
  });

  it("does not publish after unmount while token minting is pending", async () => {
    let finishMint!: (value: typeof response) => void;
    const fetchMock = vi.fn((url: string) => url.endsWith("/api/events/publish-token")
      ? new Promise<typeof response>((resolve) => { finishMint = resolve; })
      : Promise.resolve(response));
    vi.stubGlobal("fetch", fetchMock);
    await act(async () => { root.render(h(PluginView, { view })); });
    post(1);
    await advance();
    act(() => root.unmount());
    await act(async () => { finishMint(response); });
    expect(fetchMock.mock.calls.filter(([url]) => url.endsWith("/api/events/publish"))).toHaveLength(0);
  });

  it("never falls back to bearer-only publishing when minting fails", async () => {
    const fetchMock = vi.fn(async (url: string) => url.endsWith("/api/events/publish-token")
      ? { ...response, ok: false, status: 429 } : response);
    vi.stubGlobal("fetch", fetchMock);
    vi.spyOn(console, "debug").mockImplementation(() => {});
    await act(async () => { root.render(h(PluginView, { view })); });
    post(1);
    await advance();
    expect(fetchMock.mock.calls.some(([url]) => url.endsWith("/api/events/publish-token"))).toBe(true);
    expect(fetchMock.mock.calls.some(([url]) => url.endsWith("/api/events/publish"))).toBe(false);
  });

  it("waits for every POST when one fails and counts only the failed event", async () => {
    let finishPublish!: (value: typeof response) => void;
    const fetchMock = vi.fn((url: string, init?: RequestInit) => {
      if (!url.endsWith("/api/events/publish")) return Promise.resolve(response);
      const { topic } = JSON.parse(init!.body as string);
      if (topic === "cadview.failed") return Promise.reject(new Error("offline"));
      if (topic === "cadview.pending") return new Promise<typeof response>((resolve) => { finishPublish = resolve; });
      return Promise.resolve(response);
    });
    const debug = vi.spyOn(console, "debug").mockImplementation(() => {});
    vi.stubGlobal("fetch", fetchMock);
    await act(async () => { root.render(h(PluginView, { view })); });
    post(1, "failed");
    post(2, "pending");
    await advance();
    post(3, "next");
    await advance();
    const publishes = () => fetchMock.mock.calls.filter(([url]) => url.endsWith("/api/events/publish"));
    expect(publishes()).toHaveLength(2);
    expect(debug).toHaveBeenCalledWith("[plugin publish] dropped 1 event (transport unavailable)");
    await act(async () => { finishPublish(response); });
    await advance();
    expect(publishes()).toHaveLength(3);
  });
});
