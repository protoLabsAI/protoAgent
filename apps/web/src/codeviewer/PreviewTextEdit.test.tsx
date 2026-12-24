// Text edit in Preview (docs/design/engineer-workspace.md §4.9): entry (double-click, F2),
// refusals with the server's reason, the stale-file conflict that keeps the typed text, the
// one Undo (which sends the Code pane's unsaved drafts like save does), and the four locks.
import { EditorState, Text } from "@codemirror/state";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { chatStore } from "../chat/chat-store";
import { api, ApiError, type PreviewServer, type PreviewState, type PreviewTextResolve } from "../lib/api";
import { useBuffers } from "./buffers";
import PreviewTab, { resetPreviewOpens } from "./PreviewTab";
import { LOCKED_TEXT, placePanel, resetTextEdit, useTextEdit } from "./PreviewTextEdit";
import { resetCodeViewer, useCodeViewer } from "./store";

const mocks = vi.hoisted(() => ({ prefill: vi.fn((_text: string) => true) }));

vi.mock("@protolabsai/ui/overlays", () => ({
  useToast: () => vi.fn(),
  Tooltip: ({ children }: { children: ReactNode }) => <>{children}</>,
}));
vi.mock("../app/PluginView", () => ({
  PluginView: ({ view }: { view: { path: string } }) => <iframe title="Preview" src={view.path} data-testid="preview-stream" />,
}));
vi.mock("../app/chatSlashPalette", () => ({ onChatReady: (run: () => void) => run() }));
vi.mock("../chat/slashDispatch", () => ({ prefillChatDraft: mocks.prefill }));
vi.mock("../lib/useIsMobile", () => ({ useIsMobile: () => false }));

const URL_ = "http://localhost:5173/";
const server = (): PreviewServer => ({
  running: true, url_confirmed: true, url: URL_, framework: "vite", command: "pnpm run dev", pid: 42,
  exit_code: null, log: [], started_at: 1000, package_json_revision: "rev-1", scripts: { dev: "vite" },
});
const state = (): PreviewState => ({ project: "app", device: "fit", presets: {}, server: server() });

const CURSOR = { handle: "h1", path: [1], tag: "h1", component: "", size: [300, 40], child: false, box: [.1, .1, .6, .2] };
const RESOLVED: PreviewTextResolve = {
  file: "src/Hero.tsx", line: 9, line_status: "exact", revision: "rev-a", tag: "h1", first_editable: 0,
  runs: [
    { index: 0, editable: true, text: "To get started, edit the " },
    { index: 1, editable: false, text: " ", code: "space", reason: "" },
    { index: 2, editable: true, text: " file." },
  ],
};

let root: Root;
let host: HTMLElement;
let client: QueryClient;
const raf = globalThis.requestAnimationFrame;

async function flush() {
  for (let i = 0; i < 4; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
}

function button(name: string): HTMLButtonElement {
  const el = Array.from(host.querySelectorAll("button")).find((b) =>
    (b.getAttribute("aria-label") ?? b.textContent?.trim()) === name);
  if (!el) throw new Error(`Missing button ${name}`);
  return el;
}
const panel = () => host.querySelector<HTMLElement>("[data-testid=preview-text-edit]");
const field = () => host.querySelector<HTMLTextAreaElement>("[data-testid=preview-text-edit-field]")!;
const status = () => host.querySelector("[data-testid=preview-text-edit-status]")?.textContent;
const live = () => host.querySelector("[data-testid=preview-text-edit-live]")?.textContent?.replace(/ $/, "");

function type(text: string) {
  const el = field();
  const set = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
  act(() => {
    set.call(el, text);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
function key(target: Element, key: string, init: KeyboardEventInit = {}) {
  act(() => { target.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true, ...init })); });
}

function stream() {
  const iframe = host.querySelector("iframe")!;
  const post = vi.spyOn(iframe.contentWindow!, "postMessage").mockImplementation(() => {});
  const overlay = host.querySelector<HTMLElement>(".preview-picks__overlay")!;
  function reply(overrides: Record<string, unknown> = {}) {
    const request = post.mock.calls[post.mock.calls.length - 1][0] as { request: number; t: string };
    act(() => {
      window.dispatchEvent(new MessageEvent("message", {
        source: iframe.contentWindow, origin: new URL(iframe.src).origin,
        data: { type: "preview-pick-reply", reply: { ...request, cursor: CURSOR, line: 9, line_status: "exact",
          untrusted: '--- AGENT_BROWSER_PAGE_CONTENT nonce=abc ---\n{"file":"src/Hero.tsx"}\n--- END_AGENT_BROWSER_PAGE_CONTENT nonce=abc ---',
          ...overrides } },
      }));
    });
  }
  const last = (t: string) => post.mock.calls.map((c) => c[0] as { t: string; request: number }).filter((m) => m.t === t).pop();
  return { overlay, post, reply, last };
}

async function openPreview() {
  vi.spyOn(api, "previewBindProject").mockResolvedValue(state());
  vi.spyOn(api, "previewState").mockResolvedValue(state());
  vi.spyOn(api, "previewNav").mockResolvedValue({ ok: true });
  await act(async () => root.render(<QueryClientProvider client={client}><PreviewTab project="app" /></QueryClientProvider>));
  await flush();
  act(() => button("Pick").click());
  return stream();
}

/** F2 on the outlined element opens the editor on its first editable run. */
async function editWithF2(s: ReturnType<typeof stream>) {
  act(() => s.overlay.focus());
  s.reply();   // the hover on focus outlines the heading
  key(s.overlay, "F2");
  await flush();
}

const draftPicks = () => [...useCodeViewer.getState().picks.values()].flat();

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  globalThis.requestAnimationFrame = ((fn: FrameRequestCallback) => { fn(0); return 0; }) as typeof requestAnimationFrame;
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  Object.defineProperty(HTMLElement.prototype, "clientWidth", { configurable: true, get: () => 1100 });
  resetCodeViewer();
  resetPreviewOpens();
  resetTextEdit();
  useBuffers.setState({ tabs: [], files: {} });
  mocks.prefill.mockClear();
});

afterEach(() => {
  act(() => root.unmount());
  client.clear();
  host.remove();
  globalThis.requestAnimationFrame = raf;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it.each([
  { index: 2, text: " file.", position: 2 },
  { index: undefined, text: "To get started, edit the ", position: 1 },
])("double-click opens text $position of the mixed heading and preserves the numbered picks", async ({ index, text, position }) => {
  const resolve = vi.spyOn(api, "previewTextResolve").mockResolvedValue(RESOLVED);
  const s = await openPreview();
  act(() => s.overlay.click());
  s.reply();                                   // pick 1: the heading
  const before = draftPicks();
  expect(before.map((p) => p.chip.number)).toEqual([1]);

  // The double-click's first click toggles the heading off; the second never picks.
  act(() => { s.overlay.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 1 })); });
  s.reply();
  expect(draftPicks()).toEqual([]);
  act(() => { s.overlay.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 2 })); });
  act(() => { s.overlay.dispatchEvent(new MouseEvent("dblclick", { bubbles: true, detail: 2 })); });
  expect(draftPicks()).toEqual(before);
  expect(s.last("pick")).toBeDefined();
  expect(s.post.mock.calls.filter((c) => (c[0] as { t: string }).t === "pick")).toHaveLength(2);
  s.reply({ cursor: { ...CURSOR, run_index: index } });
  await flush();

  expect(resolve).toHaveBeenCalledWith({ handle: "h1", run: index });
  expect(panel()?.dataset.phase).toBe("editing");
  expect(field().value).toBe(text);
  expect(document.activeElement).toBe(field());
  expect(host.textContent).toContain("src/Hero.tsx:9");
  // Two editable runs (the whitespace one is skipped): the run row shows.
  expect(host.textContent).toContain(`Text ${position} of 2`);
  expect(draftPicks()).toEqual(before);

  // Page picking is suspended while the editor is open.
  const picks = s.post.mock.calls.length;
  act(() => s.overlay.click());
  expect(s.post.mock.calls.length).toBe(picks);
});

it.each([
  { index: 0, text: "Ada", code: "variable", reason: "This text comes from a variable, not a literal in the source." },
  { index: 1, text: " ", code: "space", reason: "This is only the spacing between elements, not text to edit." },
])("double-click shows the pointed run's $code refusal even with an editable sibling", async (target) => {
  const runs = RESOLVED.runs.map(r => r.index === target.index ? { ...target, editable: false } : r);
  vi.spyOn(api, "previewTextResolve").mockResolvedValue({ ...RESOLVED, runs, first_editable: target.index === 0 ? 2 : 0 });
  const s = await openPreview();
  act(() => { s.overlay.dispatchEvent(new MouseEvent("dblclick", { bubbles: true, detail: 2 })); });
  s.reply({ cursor: { ...CURSOR, run_index: target.index } });
  await flush();

  expect(field()).toBeNull();
  expect(panel()?.dataset.phase).toBe("refused");
  expect(live()).toBe(`Can't edit this text here. ${target.reason}`);
});

it.each(["F2", "Edit text"])("%s ignores the pointer's run and opens the first editable text", async (entry) => {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query === "(pointer: coarse)", addEventListener() {}, removeEventListener() {},
  }));
  vi.spyOn(api, "previewTextResolve").mockResolvedValue(RESOLVED);
  const s = await openPreview();
  if (entry === "F2") act(() => s.overlay.focus());
  else act(() => s.overlay.click());
  s.reply({ cursor: { ...CURSOR, run_index: 2 } });
  if (entry === "F2") key(s.overlay, "F2");
  else act(() => button("Edit text").click());
  await flush();
  expect(field().value).toBe("To get started, edit the ");
});

it("refuses text that is not a source literal with the server's reason under the heading (r1)", async () => {
  const reason = "This text comes from a variable, not a literal in the source.";
  vi.spyOn(api, "previewTextResolve").mockResolvedValue({
    ...RESOLVED, first_editable: null,
    runs: [{ index: 0, editable: false, text: "Ada", code: "variable", reason }],
  });
  const s = await openPreview();
  await editWithF2(s);

  expect(panel()?.dataset.phase).toBe("refused");
  const refused = host.querySelector("[data-testid=preview-text-edit-refused]")!;
  expect(refused.textContent).toBe(`Can't edit this text here.${reason}`);
  expect(document.activeElement?.textContent).toBe("Can't edit this text here.");
  expect(field()).toBeNull();
  expect(button("Ask Engineer")).toBeTruthy();
  expect(live()).toBe(`Can't edit this text here. ${reason}`);

  // A refusal from save shows the same way: the heading and the reason as sent.
  act(() => button("Cancel").click());
  expect(panel()).toBeNull();
});

it("Ask Engineer adds the element once to the existing picks and focuses the message box", async () => {
  vi.spyOn(api, "previewTextResolve").mockResolvedValue({
    ...RESOLVED, runs: [{ index: 0, editable: false, text: "x", code: "component", reason: "Rendered elsewhere." }],
  });
  const s = await openPreview();
  await editWithF2(s);
  // The stream can still be opening when returning to a refused edit.
  const frame = vi.spyOn(host.querySelector("iframe")!, "contentWindow", "get").mockReturnValue(null);
  act(() => button("Ask Engineer").click());
  expect(host.textContent).toContain("Preview is still opening.");
  expect(panel()?.dataset.phase).toBe("refused");
  expect(draftPicks()).toEqual([]);
  expect(mocks.prefill).not.toHaveBeenCalled();
  frame.mockRestore();

  act(() => button("Ask Engineer").click());
  expect(s.last("pick")).toMatchObject({ handle: "h1" });
  expect(panel()?.dataset.phase).toBe("refused");
  expect(mocks.prefill).not.toHaveBeenCalled();
  const first = s.last("pick")!;
  act(() => button("Ask Engineer").click());
  s.reply();
  s.reply(first);  // a late reply cannot toggle the pick back off
  expect(draftPicks().map((p) => p.chip.number)).toEqual([1]);
  expect(panel()).toBeNull();
  expect(mocks.prefill).toHaveBeenCalledWith("");

  // Already a pick: Ask Engineer adds nothing (never drops it).
  await editWithF2(s);
  const sent = s.post.mock.calls.length;
  act(() => button("Ask Engineer").click());
  expect(s.post.mock.calls.length).toBe(sent);
  expect(draftPicks().map((p) => p.chip.number)).toEqual([1]);
  expect(panel()).toBeNull();
  expect(mocks.prefill).toHaveBeenCalledTimes(2);
});

it("ignores a late Ask Engineer pick after Cancel", async () => {
  vi.spyOn(api, "previewTextResolve").mockRejectedValue(new ApiError(409, "Refused"));
  const s = await openPreview();
  await editWithF2(s);
  act(() => button("Ask Engineer").click());
  act(() => button("Cancel").click());
  s.reply(s.last("pick")!);
  expect(draftPicks()).toEqual([]);
  expect(mocks.prefill).not.toHaveBeenCalled();
});

it("a stale file returns a conflict and keeps the operator's text, with no stale Save (r2)", async () => {
  vi.spyOn(api, "previewTextResolve").mockResolvedValue(RESOLVED);
  const save = vi.spyOn(api, "previewTextSave").mockRejectedValue(new ApiError(409,
    "src/Hero.tsx changed on disk since you started editing; your text was not saved.", "conflict",
    { code: "conflict", reason: "src/Hero.tsx changed on disk since you started editing; your text was not saved.", file: "src/Hero.tsx", text: "Start here " }));
  const s = await openPreview();
  await editWithF2(s);
  type("Start here ");
  key(field(), "Enter");
  await flush();

  expect(save).toHaveBeenCalledWith({
    handle: "h1", run: 0, expected_text: "To get started, edit the ", new_text: "Start here ", revision: "rev-a", dirty_files: [],
  });
  expect(panel()?.dataset.phase).toBe("conflict");
  expect(status()).toBe("Hero.tsx changed after editing started. Your text is kept. Nothing was overwritten.");
  expect(field().value).toBe("Start here ");
  expect(field().readOnly).toBe(false);
  expect(Array.from(host.querySelectorAll("button")).some((b) => /^(Save|Retry)$/.test(b.textContent ?? ""))).toBe(false);
  expect(button("Open in Code")).toBeTruthy();
  // Enter in a conflict state never re-sends against the old revision.
  key(field(), "Enter");
  await flush();
  expect(save).toHaveBeenCalledTimes(1);
  expect(useTextEdit.getState().undo).toBeNull();
});

it("saves, offers one Undo, and Undo sends the unsaved Code drafts like save does (r3)", async () => {
  vi.spyOn(api, "previewTextResolve").mockResolvedValue(RESOLVED);
  const save = vi.spyOn(api, "previewTextSave").mockResolvedValue({ file: "src/Hero.tsx", line: 9, revision: "rev-b", undo: true });
  const undo = vi.spyOn(api, "previewTextUndo")
    .mockRejectedValueOnce(new ApiError(409, "dirty", "dirty", { code: "dirty", reason: "src/Hero.tsx has unsaved changes.", file: "src/Hero.tsx" }))
    .mockResolvedValueOnce({ file: "src/Hero.tsx", revision: "rev-c", undone: true });
  // A draft of another file in Code: it rides along, the server decides.
  const doc = EditorState.create({ doc: "changed" });
  const buf = { session: Symbol("s"), base: { revision: "r" } as never, original: Text.of(["orig"]), state: doc };
  useBuffers.setState({ tabs: [], files: { [JSON.stringify(["app", "src/Other.tsx"])]: buf } });
  const s = await openPreview();
  const navCalls = vi.mocked(api.previewNav).mock.calls.length;
  await editWithF2(s);
  type("Start here ");
  key(field(), "Enter");
  await flush();

  expect(save.mock.calls[0][0].dirty_files).toEqual(["src/Other.tsx"]);
  // Hot reload shows the change: no reload or navigate, so the page's own state (an open
  // dialog, a half-filled form) survives the save.
  expect(vi.mocked(api.previewNav).mock.calls.length).toBe(navCalls);
  expect(panel()).toBeNull();
  expect(live()).toBe("Text updated · Hero.tsx");
  expect(document.activeElement).toBe(s.overlay);
  const undoButton = button("Undo text edit in Hero.tsx");

  // A draft of the edited file itself: the server refuses and nothing is restored.
  useBuffers.setState({ tabs: [], files: { ...useBuffers.getState().files, [JSON.stringify(["app", "src/Hero.tsx"])]: buf } });
  await act(async () => undoButton.click());
  await flush();
  expect(undo).toHaveBeenLastCalledWith({ dirty_files: ["src/Other.tsx", "src/Hero.tsx"] });
  expect(host.textContent).toContain("Can't undo: Hero.tsx has unsaved changes in Code.");
  expect(button("Open in Diff")).toBeTruthy();
  expect(button("Undo text edit in Hero.tsx")).toBeTruthy();   // the record survives

  useBuffers.setState({ tabs: [], files: {} });
  act(() => button("Undo text edit in Hero.tsx").focus());
  await act(async () => button("Undo text edit in Hero.tsx").click());
  await flush();
  expect(undo).toHaveBeenLastCalledWith({ dirty_files: [] });
  expect(live()).toBe("Text edit undone · Hero.tsx");
  expect(vi.mocked(api.previewNav).mock.calls.length).toBe(navCalls);   // nor after undo
  expect(host.querySelector("[data-testid=preview-text-undo]")).toBeNull();
  expect(document.activeElement).toBe(button("Pick"));
});

it("Tab moves between runs only while unchanged; IME Enter never saves; Esc cancels and focus returns", async () => {
  vi.spyOn(api, "previewTextResolve").mockResolvedValue(RESOLVED);
  const save = vi.spyOn(api, "previewTextSave");
  const s = await openPreview();
  await editWithF2(s);
  key(field(), "Tab");
  expect(field().value).toBe(" file.");
  expect(host.textContent).toContain("Text 2 of 2");
  expect(live()).toBe("Text 2 of 2");
  key(field(), "Tab", { shiftKey: true });
  expect(field().value).toBe("To get started, edit the ");

  type("Typed");
  const tab = new KeyboardEvent("keydown", { key: "Tab", bubbles: true, cancelable: true });
  act(() => { field().dispatchEvent(tab); });
  expect(tab.defaultPrevented).toBe(false);   // a typed draft is never discarded by Tab
  expect(field().value).toBe("Typed");

  key(field(), "Enter", { isComposing: true });
  key(field(), "Enter", { keyCode: 229 });
  await flush();
  expect(save).not.toHaveBeenCalled();

  // Pasted line breaks and empty text are refused in the field.
  const paste = new Event("paste", { bubbles: true, cancelable: true }) as Event & { clipboardData: unknown };
  paste.clipboardData = { getData: () => "two\nlines" };
  act(() => { field().dispatchEvent(paste); });
  expect(status()).toBe("Enter one line of text.");
  type("");
  key(field(), "Enter");
  expect(status()).toBe("Enter some text. To remove it, Ask Engineer.");

  key(field(), "Escape");
  expect(panel()).toBeNull();
  expect(document.activeElement).toBe(s.overlay);
  expect(button("Pick").getAttribute("aria-pressed")).toBe("true");   // Esc only closed the editor
  expect(save).not.toHaveBeenCalled();
});

it("an open edit locks only Pick off (focusable, described, announced) and survives leaving Preview", async () => {
  vi.spyOn(api, "previewTextResolve").mockResolvedValue(RESOLVED);
  const s = await openPreview();
  await editWithF2(s);
  type("Kept");
  const pick = button("Pick");
  expect(pick.disabled).toBe(false);
  expect(pick.getAttribute("aria-disabled")).toBe("true");
  expect(document.getElementById(pick.getAttribute("aria-describedby")!)?.textContent).toBe(LOCKED_TEXT);
  act(() => pick.click());
  expect(pick.getAttribute("aria-pressed")).toBe("true");
  expect(live()).toBe(LOCKED_TEXT);
  // The chat stays usable: nothing about the edit locks the composer or sending.
  expect(chatStore.getSnapshot().currentSessionId).toBeTruthy();

  // Leaving Preview (File / Diff) and coming back shows the panel with the typed text.
  act(() => root.unmount());
  root = createRoot(host);
  await act(async () => root.render(<QueryClientProvider client={client}><PreviewTab project="app" /></QueryClientProvider>));
  await flush();
  expect(field().value).toBe("Kept");
  expect(button("Pick").getAttribute("aria-pressed")).toBe("true");
  act(() => button("Cancel").click());
  expect(button("Pick").hasAttribute("aria-disabled")).toBe(false);
});

it("a refusal at save that carries a reason (read_only 403, no_project 409) shows the reason, keeps the text, offers no Retry", async () => {
  vi.spyOn(api, "previewTextResolve").mockResolvedValue(RESOLVED);
  const reason = "This project is read-only here.";
  const save = vi.spyOn(api, "previewTextSave")
    .mockRejectedValueOnce(new ApiError(403, reason, "read_only", { code: "read_only", reason }))
    .mockRejectedValueOnce(new ApiError(409, "No project.", "no_project", { code: "no_project", reason: "No project is open." }));
  const s = await openPreview();
  await editWithF2(s);
  type("Start here ");
  key(field(), "Enter");
  await flush();

  expect(panel()?.dataset.phase).toBe("refused");
  expect(host.querySelector("[data-testid=preview-text-edit-refused]")!.textContent).toBe(`Can't edit this text here.${reason}`);
  expect(live()).toBe(`Can't edit this text here. ${reason}`);
  expect(field().value).toBe("Start here ");      // the typed text is kept
  expect(field().readOnly).toBe(true);
  expect(host.textContent).not.toContain("Couldn't save");
  expect(Array.from(host.querySelectorAll("button")).some((b) => /^(Save|Retry)$/.test(b.textContent ?? ""))).toBe(false);
  expect(save).toHaveBeenCalledTimes(1);

  // no_project (409, not a conflict) reads the same way.
  act(() => button("Cancel").click());
  await editWithF2(s);
  type("Again");
  key(field(), "Enter");
  await flush();
  expect(host.querySelector("[data-testid=preview-text-edit-refused]")!.textContent).toBe("Can't edit this text here.No project is open.");
  expect(field().value).toBe("Again");
  expect(Array.from(host.querySelectorAll("button")).some((b) => b.textContent === "Retry")).toBe(false);
});

it("a failed write with no reason says Couldn't save and offers Retry, keeping the text", async () => {
  vi.spyOn(api, "previewTextResolve").mockResolvedValue(RESOLVED);
  const save = vi.spyOn(api, "previewTextSave")
    .mockRejectedValueOnce(new ApiError(500, "Internal Server Error"))
    .mockResolvedValueOnce({ file: "src/Hero.tsx", line: 9, revision: "rev-b", undo: true });
  const s = await openPreview();
  await editWithF2(s);
  type("Start here ");
  key(field(), "Enter");
  await flush();

  expect(panel()?.dataset.phase).toBe("failed");
  expect(status()).toBe("Couldn't save. Your text is kept.");
  expect(field().value).toBe("Start here ");
  expect(host.querySelector("[data-testid=preview-text-edit-refused]")).toBeNull();
  await act(async () => button("Retry").click());
  await flush();
  expect(save).toHaveBeenCalledTimes(2);
  expect(panel()).toBeNull();
});

// The Next.js starter's two-line heading (§4.9 acceptance), as fractions of the stream.
const HEADING: [number, number, number, number] = [0.08, 0.3, 0.9, 0.46];

it("places the measured panel below the text when it fits, else above, else scrolls, and covers only as a last resort", () => {
  // Desktop, full width: a 640px pane with room under the heading — below, never over it.
  expect(placePanel(HEADING, 190, 640)).toEqual({ kind: "below", top: 0.46 * 640 + 8 });
  // Phone (360px wide, a 520px pane): the taller wrapped panel still fits below.
  expect(placePanel(HEADING, 240, 520)).toEqual({ kind: "below", top: 0.46 * 520 + 8 });
  // No room below, room above: above.
  const low: [number, number, number, number] = [0.08, 0.7, 0.9, 0.82];
  const above = placePanel(low, 240, 520);
  expect(above).toEqual({ kind: "above", top: 0.7 * 520 - 8 - 240 });
  // Neither fits: scroll the page so the heading sits at the top, the panel under it.
  expect(placePanel(HEADING, 300, 520)).toEqual({ kind: "scroll", dy: 0.3 * 520 - 8 });
  // Already scrolled (or the text plus panel can never fit): cover, clamped inside the pane.
  const cover = placePanel(HEADING, 300, 520, true);
  expect(cover.kind).toBe("cover");
  expect((cover as { top: number }).top).toBeGreaterThanOrEqual(8);
  expect((cover as { top: number }).top + 300).toBeLessThanOrEqual(520 - 8);
  // Off screen or unmeasured: docked at the bottom.
  expect(placePanel([0, 1.2, 1, 1.4], 200, 520)).toEqual({ kind: "dock" });
  expect(placePanel(HEADING, 200, 0)).toEqual({ kind: "dock" });
});

it("measures the panel, opens below the heading, and scrolls the page once when neither side fits", async () => {
  const proto = HTMLElement.prototype;
  const stubs = {
    offsetParent: { configurable: true, get(this: HTMLElement) { return this.classList.contains("preview-text-edit") ? host : null; } },
    offsetHeight: { configurable: true, get(this: HTMLElement) { return this.classList.contains("preview-text-edit") ? 200 : 0; } },
    clientHeight: { configurable: true, get: () => 400 },
  };
  for (const [k, v] of Object.entries(stubs)) Object.defineProperty(proto, k, v);
  try {
    vi.spyOn(api, "previewTextResolve").mockResolvedValue(RESOLVED);
    const s = await openPreview();
    await editWithF2(s);   // CURSOR box: 40–80px of a 400px pane, room below
    expect(panel()?.dataset.place).toBe("below");
    expect(panel()?.style.top).toBe("88px");
    act(() => button("Cancel").click());

    // A heading mid-pane: 200px fits neither below (240 + 8 + 200 > 392) nor above.
    key(s.overlay, "ArrowDown");   // a fresh hover outlines the next element
    s.reply({ cursor: { ...CURSOR, box: [.1, .45, .6, .6] } });
    key(s.overlay, "F2");
    await flush();
    const scrolls = s.post.mock.calls.map((c) => c[0] as { t: string; dy?: number }).filter((m) => m.t === "pick-scroll");
    expect(scrolls).toHaveLength(1);
    expect(scrolls[0].dy).toBe(0.45 * 400 - 8);
    // The heading now sits at the top: the panel goes below it, not over it.
    expect(panel()?.dataset.place).toBe("below");
    expect(parseFloat(panel()!.style.top)).toBeCloseTo((0.6 - (0.45 * 400 - 8) / 400) * 400 + 8);
  } finally {
    for (const k of Object.keys(stubs)) delete (proto as unknown as Record<string, unknown>)[k];
  }
});
