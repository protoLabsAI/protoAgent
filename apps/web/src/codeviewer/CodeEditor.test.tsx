import { EditorView } from "@codemirror/view";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api, type FsFile } from "../lib/api";
import * as clipboard from "../lib/clipboard";
import { fileId, useBuffers } from "./buffers";
import CodeEditor from "./CodeEditor";
import { FileTabs } from "./Explorer";
import { resetCodeViewer, showCodeRef, useCodeViewer } from "./store";

vi.mock("@protolabsai/ui/overlays", () => ({ useToast: () => vi.fn() }));

const current = { project: "app", path: "notes.txt", source: "link" } as const;
const base: FsFile = {
  ...current, language: "text", text: "line\r\n", size: 6, revision: "original",
  binary: false, start: 1, end: 1, truncated: false, line_count: 1,
};
const id = fileId(current);
let root: Root;
let host: HTMLElement;
let client: QueryClient;
const reload = vi.fn();

function ActiveTab({ disk }: { disk: FsFile }) {
  const active = useCodeViewer((s) => s.current);
  return active && <CodeEditor current={active} seq={1} disk={disk} reload={reload} />;
}

function render(disk: FsFile) {
  act(() => root.render(
    <QueryClientProvider client={client}>
      <FileTabs />
      <ActiveTab disk={disk} />
    </QueryClientProvider>,
  ));
}

function button(name: string) {
  const el = Array.from(host.querySelectorAll("button")).find((b) =>
    (b.getAttribute("aria-label") ?? b.textContent) === name);
  if (!el) throw new Error(`Missing button ${name}`);
  return el;
}

const scrollIntoView = HTMLElement.prototype.scrollIntoView;

beforeEach(() => {
  HTMLElement.prototype.scrollIntoView = vi.fn();
  // jsdom has no layout engine. CodeMirror measures its text on the next frame.
  vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame"] });
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  client = new QueryClient();
  reload.mockClear();
  showCodeRef(current);
  render(base);
  const view = EditorView.findFromDOM(host.querySelector(".cm-content")!)!;
  act(() => view.dispatch({ changes: { from: 0, insert: "my " } }));
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  client.clear();
  resetCodeViewer();
  useBuffers.setState({ files: {}, tabs: [] });
  HTMLElement.prototype.scrollIntoView = scrollIntoView;
  vi.restoreAllMocks();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("retains edits after save fails and requires confirmation to close a dirty tab", async () => {
  vi.spyOn(api, "fsSave").mockRejectedValueOnce(new Error("Disk full"));
  await act(async () => button("Save").click());
  expect(host.querySelector('[role="alert"]')?.textContent).toContain("Disk full");
  act(() => button("Close notes.txt").click());
  act(() => button("Cancel").click());
  expect(useBuffers.getState().files[id].state.doc.toString()).toBe("my line\n");
  act(() => button("Close notes.txt").click());
  act(() => button("Discard").click());
  expect(useBuffers.getState().tabs).toHaveLength(0);
  expect(useBuffers.getState().files[id]).toBeUndefined();
});

it("recovers a draft when the disk copy turns binary and reloads only after confirmation", async () => {
  const copy = vi.spyOn(clipboard, "copyText").mockResolvedValue(true);
  render({ ...base, binary: true, text: null, revision: undefined });
  expect(button("Save").disabled).toBe(true);
  await act(async () => button("Copy draft").click());
  expect(copy).toHaveBeenCalledWith("my line\r\n");
  act(() => button("Reload disk").click());
  expect(reload).not.toHaveBeenCalled();
  act(() => button("Discard draft and reload").click());
  expect(reload).toHaveBeenCalledOnce();
  expect(useBuffers.getState().tabs).toHaveLength(1);
  expect(useBuffers.getState().files[id]).toBeUndefined();
});
