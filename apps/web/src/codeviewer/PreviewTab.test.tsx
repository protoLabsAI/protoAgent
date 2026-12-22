import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api, ApiError, type PreviewServer, type PreviewState } from "../lib/api";
import PreviewTab, { frameFit, PREVIEW_STREAM_PATH, previewLayout, scaleLabel } from "./PreviewTab";
import { resetCodeViewer, setDiffProject } from "./store";

const mocks = vi.hoisted(() => ({ prefill: vi.fn((_text: string) => true), mobile: false }));

vi.mock("@protolabsai/ui/overlays", () => ({
  useToast: () => vi.fn(),
  Tooltip: ({ children }: { children: ReactNode }) => <>{children}</>,
}));
// The stream client is the agent_browser panel page; the frame host itself is PluginView's to test.
vi.mock("../app/PluginView", () => ({
  PluginView: ({ view }: { view: { path: string } }) => <div data-testid="preview-stream" data-path={view.path} />,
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
  for (let i = 0; i < 4; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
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
  mocks.prefill.mockClear();
  Object.defineProperty(HTMLElement.prototype, "clientWidth", { configurable: true, get: () => width });
  resetCodeViewer();
});

afterEach(() => {
  act(() => root.unmount());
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
    const { bind } = fakeSession(stateOf(null, ""));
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
    expect(bind).toHaveBeenLastCalledWith("app");
    expect(host.textContent).toContain("pnpm run dev");

    // Switching project switches the preview (and binds the plugin session to it).
    await act(async () => setDiffProject("web"));
    await flush();
    expect(bind).toHaveBeenLastCalledWith("web");
    expect(tab().dataset.phase).toBe("idle");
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
  it("loading shows the last log line and an unconfirmed address, with no bar controls", async () => {
    fakeSession(stateOf(server({ running: false, url_confirmed: false, log: ["> vite", "compiling…"] })));
    await render(<PreviewTab project="app" />);

    expect(tab().dataset.phase).toBe("loading");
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
    expect(nav).toHaveBeenCalledWith("open", "http://localhost:5173/");

    await act(async () => button("Reload").click());
    expect(nav).toHaveBeenLastCalledWith("reload");

    const pick = host.querySelector<HTMLButtonElement>("[data-testid=preview-pick]")!;
    expect(pick.getAttribute("aria-pressed")).toBe("false");
    await act(async () => pick.click());
    expect(pick.getAttribute("aria-pressed")).toBe("true");
    expect(host.querySelector("[aria-live=polite]")?.textContent).toBe("Pick on. Click an element, Esc to stop.");

    expect(host.querySelector('[aria-label="Device size"]')?.textContent).toContain("Fit");
    expect(device).not.toHaveBeenCalled();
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

  it("Retry re-runs the approved command; a changed command brings the Start card back", async () => {
    const session = fakeSession(stateOf(server({ running: false, exit_code: 1, log })));
    const command = vi.spyOn(api, "previewCommand").mockResolvedValue(CMD);
    const start = vi.spyOn(api, "previewStart").mockImplementation(async () => {
      const next = stateOf(server({ running: false, url_confirmed: false, log: ["compiling…"] }));
      session.set(next);
      return { ok: true, ...next };
    });
    await render(<PreviewTab project="app" />);
    await act(async () => button("Retry").click());
    await flush();
    expect(command).toHaveBeenCalled();
    expect(start).toHaveBeenCalledWith({ command: "pnpm run dev", package_json_revision: "rev-1" });
    expect(tab().dataset.phase).toBe("loading");

    session.set(stateOf(server({ running: false, exit_code: 1, log })));
    await act(async () => { await client.invalidateQueries(); });
    await flush();
    command.mockResolvedValue({ ...CMD, command: "npm run dev" });
    start.mockClear();
    await act(async () => button("Retry").click());
    await flush();
    expect(start).not.toHaveBeenCalled();
    expect(tab().dataset.phase).toBe("idle");
    expect(host.querySelector("[data-testid=preview-command]")?.textContent).toBe("npm run dev");
    // The session still reports the exited server; a later poll must not hide the card again.
    await act(async () => { await client.invalidateQueries(); });
    await flush();
    expect(tab().dataset.phase).toBe("idle");
  });
});

describe("plugin missing", () => {
  it("explains that Preview needs the Browser plugin", async () => {
    vi.spyOn(api, "previewBindProject").mockRejectedValue(new ApiError(404, "Not Found"));
    vi.spyOn(api, "previewState").mockRejectedValue(new ApiError(404, "Not Found"));
    await render(<PreviewTab project="app" />);
    expect(host.textContent).toContain("Preview needs the Browser plugin");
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
