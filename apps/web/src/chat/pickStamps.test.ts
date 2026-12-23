// pickStamps: an exact pick stays exact only while its file holds still — caught by the
// stamp poll (edits nothing reports) and once more at send, bounded so Send never waits.
import { act, createElement as h } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { STAMP_POLL_MS } from "../codeviewer/liveRefresh";
import { resetCodeViewer, useCodeViewer } from "../codeviewer/store";
import { api, type FsStamp } from "../lib/api";
import { togglePick, type DraftPick, type PickReply } from "./pickAttachments";
import { freshPickLines, notePickBaseline, SEND_CHECK_MS, usePickStampPoll } from "./pickStamps";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const files: Record<string, string> = {};
let fsStamp: ReturnType<typeof vi.spyOn>;

function reply(file: string, index = 1): PickReply {
  const content = JSON.stringify({ tag: "button", file });
  return {
    line: 9, line_status: "exact",
    cursor: { handle: `${file}-${index}`, path: [index], tag: "button", component: "HeroCta", child: false, size: [1, 1], box: [0, 0, 1, 1] },
    untrusted: `--- AGENT_BROWSER_PAGE_CONTENT nonce=abc origin=preview ---\n${content}\n--- END_AGENT_BROWSER_PAGE_CONTENT nonce=abc ---`,
  };
}

function pick(file: string, index = 1): DraftPick {
  const picked = togglePick("chat", "app", "run", reply(file, index))!;
  notePickBaseline(picked);
  return picked;
}

const live = () => useCodeViewer.getState().picks.get("chat") ?? [];
const meta = () => live().map(p => p.chip.meta);

beforeEach(() => {
  for (const k of Object.keys(files)) delete files[k];
  files["src/Hero.tsx"] = "hero-1";
  files["src/Other.tsx"] = "other-1";
  let tree = 0;
  fsStamp = vi.spyOn(api, "fsStamp").mockImplementation(async (project: string, path?: string): Promise<FsStamp> =>
    ({ project, is_git: true, stamp: `tree-${tree++}`, file: files[path ?? ""] }));
});

afterEach(() => {
  resetCodeViewer();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("turns a pick approximate when its file changes on disk with no fs.changed event", async () => {
  vi.useFakeTimers();
  const host = document.createElement("div");
  const root: Root = createRoot(host);
  function Probe() {
    usePickStampPoll(useCodeViewer(s => s.picks.get("chat") ?? []));
    return null;
  }
  pick("src/Hero.tsx", 1);
  pick("src/Other.tsx", 2);
  await act(async () => root.render(h(Probe)));
  await act(async () => { await vi.advanceTimersByTimeAsync(STAMP_POLL_MS); });
  // Every poll moves the whole-tree stamp; only the file's own signature counts.
  expect(meta()).toEqual(["Hero.tsx:9", "Other.tsx:9"]);
  files["src/Hero.tsx"] = "hero-2"; // two lines added above the element in another editor
  await act(async () => { await vi.advanceTimersByTimeAsync(STAMP_POLL_MS); });
  expect(meta()).toEqual(["Hero.tsx:~9", "Other.tsx:9"]);
  expect(live()[0].chip).toMatchObject({ number: 1, status: "Approximate" });
  expect(live()[0].source).toMatchObject({ line: 8, endLine: 10, approximate: true });
  expect(live()[0].attachment.context).toContain("Pick 1 (approximate line 9)");
  act(() => root.unmount());
});

it("keeps an unchanged file exact at send", async () => {
  const picked = pick("src/Hero.tsx");
  const sent = await freshPickLines([picked]);
  expect(sent).toEqual([picked]);
  expect(sent[0].attachment.context).toContain("Pick 1 (exact line 9)");
  expect(meta()).toEqual(["Hero.tsx:9"]);
});

it("sends a pick whose file changed right before send as approximate", async () => {
  const picked = pick("src/Hero.tsx");
  const other = pick("src/Other.tsx", 2);
  await Promise.resolve();
  files["src/Hero.tsx"] = "hero-2";
  const sent = await freshPickLines([picked, other]);
  expect(sent.map(p => p.chip.meta)).toEqual(["Hero.tsx:~9", "Other.tsx:9"]);
  expect(sent[0].chip.id).toBe(picked.chip.id);
  expect(sent[0].attachment.context).toContain("Pick 1 (approximate line 9)");
  expect(meta()).toEqual(["Hero.tsx:~9", "Other.tsx:9"]);
});

it("sends as approximate when the check fails", async () => {
  const picked = pick("src/Hero.tsx");
  fsStamp.mockRejectedValue(new Error("offline"));
  const [sent] = await freshPickLines([picked]);
  expect(sent.chip.meta).toBe("Hero.tsx:~9");
  expect(sent.attachment.context).toContain("approximate line 9");
});

it("sends as approximate after the bound when the check hangs, never later", async () => {
  vi.useFakeTimers();
  const picked = pick("src/Hero.tsx");
  fsStamp.mockImplementation(() => new Promise(() => {}));
  let done: DraftPick[] | undefined;
  void freshPickLines([picked]).then(r => { done = r; });
  await vi.advanceTimersByTimeAsync(SEND_CHECK_MS - 1);
  expect(done).toBeUndefined();
  await vi.advanceTimersByTimeAsync(1);
  expect(done?.[0].chip.meta).toBe("Hero.tsx:~9");
});

it("never upgrades an approximate pick", async () => {
  const content = reply("src/Hero.tsx");
  const approximate = togglePick("chat", "app", "run", { ...content, line_status: "approximate" })!;
  notePickBaseline(approximate);
  expect(fsStamp).not.toHaveBeenCalled();
  expect(await freshPickLines([approximate])).toEqual([approximate]);
});
