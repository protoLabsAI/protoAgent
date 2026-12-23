// The turn result (docs/design/engineer-workspace.md §4.6, §4.6a, §4.7, §6): rendered by the REAL
// ChatTranscript → ChatMessageView path, against a mocked undo API. createRoot/act, like the
// other console UI suites.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, createElement as h } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const openDiff = vi.hoisted(() => vi.fn());
vi.mock("../codeviewer/open", async (importActual) => ({
  ...(await importActual<typeof import("../codeviewer/open")>()),
  openDiff,
}));

import { setCodePaneEnabled } from "../codeviewer/enabled";
import { diffQueryKey } from "../codeviewer/liveRefresh";
import { api, ApiError } from "../lib/api";
import type { UndoTurn } from "../lib/api";
import type { ChatMessage } from "../lib/types";
import { ChatTranscript } from "./ChatTranscript";
import { preloadMarkdown } from "./LazyMarkdown";
import { mapUndoTurns, resetTurnUndoStore } from "./turnUndo";
import { undoToHereCopy } from "./TurnResult";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const SESSION = "s1";
const RUN_REASON = "Commands run with run_command can change files that undo does not track.";

const call = (id: string, name: string, input: Record<string, unknown>) => ({
  id,
  name,
  input: JSON.stringify(input),
  status: "done" as const,
});

const turn1: ChatMessage[] = [
  { id: "u1", role: "user", content: "Make the hero bigger", status: "done" },
  {
    id: "a1",
    role: "assistant",
    content: "Done: the hero is bigger.",
    status: "done",
    toolCalls: [call("c1", "edit_file", { project: "web", path: "src/Hero.tsx" }), call("c1b", "write_file", { project: "web", path: "src/hero.css" })],
  },
];
const turn2: ChatMessage[] = [
  { id: "u2", role: "user", content: "Use clsx", status: "done" },
  {
    id: "a2",
    role: "assistant",
    content: "Switched to clsx.",
    status: "done",
    toolCalls: [
      call("c2", "run_command", { project: "web", command: "pnpm add clsx" }),
      call("c3", "edit_file", { project: "web", path: "src/Button.tsx" }),
    ],
  },
];

const row = (over: Partial<UndoTurn> & Pick<UndoTurn, "turn" | "at" | "paths">): UndoTurn => ({
  project: "web",
  not_undoable: [],
  changed_during_turn: [],
  captured_during_command: [],
  unrecorded: [],
  undone_paths: [],
  redoable: false,
  ...over,
});

const T1 = () => row({ turn: "t1", at: 100, paths: ["src/Hero.tsx", "src/hero.css"] });
const T2 = () => row({ turn: "t2", at: 200, paths: ["src/Button.tsx"], unrecorded: [{ tool: "run_command", reason: RUN_REASON }] });

let server: UndoTurn[];
let container: HTMLElement;
let root: Root;
let qc: QueryClient;
const onDraft = vi.fn();

/** The fake journal: an undo marks the restored paths undone, a redo puts them back. */
function serveJournal() {
  vi.spyOn(api, "fsUndoList").mockImplementation(async () => ({ session: SESSION, turns: structuredClone(server) }));
  vi.spyOn(api, "fsUndoPreview").mockRejectedValue(new ApiError(404, "no preview", "no_preview"));
}

function mark(turns: string[], restored: string[], undone: boolean) {
  server = server.map((r) =>
    turns.includes(r.turn)
      ? {
          ...r,
          undone_paths: undone ? [...new Set([...r.undone_paths, ...r.paths.filter((p) => restored.includes(p))])] : r.undone_paths.filter((p) => !restored.includes(p)),
          redoable: undone,
        }
      : r,
  );
}

async function flush() {
  for (let i = 0; i < 6; i++) await act(async () => { await Promise.resolve(); });
}

async function render(messages: ChatMessage[]) {
  await act(async () =>
    root.render(
      h(
        QueryClientProvider,
        { client: qc },
        h(ChatTranscript, {
          sessionId: SESSION,
          messages,
          dismissedToolCalls: new Set<string>(),
          actions: {},
          steerQueue: [],
          serverTurnLabel: null,
          status: "idle",
          onCancelDelegation: () => {},
          onDismissToolCall: () => {},
          onCancelSteer: () => {},
          onDraft,
        }),
      ),
    ),
  );
  await flush();
}

const block = (n: number) => container.querySelector<HTMLElement>(`section[aria-label="Turn ${n} changes"]`);
const button = (scope: ParentNode | null, name: string) =>
  [...(scope ?? document).querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.trim() === name) ?? null;
const badges = (scope: ParentNode | null) => [...(scope?.querySelectorAll(".pl-badge") ?? [])].map((b) => b.textContent);

async function click(el: HTMLElement | null) {
  expect(el).not.toBeNull();
  await act(async () => el!.click());
  await flush();
}

beforeEach(async () => {
  await preloadMarkdown();
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  window.matchMedia = ((q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {} })) as never;
  Element.prototype.scrollIntoView ??= () => {};
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as never;
  resetTurnUndoStore();
  setCodePaneEnabled(true);
  openDiff.mockClear();
  onDraft.mockClear();
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  document.body.innerHTML = "";
  setCodePaneEnabled(false);
  vi.restoreAllMocks();
});

describe("mapUndoTurns", () => {
  it("pairs each journal turn with the transcript turn whose file tools named its paths", () => {
    const models = mapUndoTurns(SESSION, [...turn1, ...turn2], [T2(), T1()]);
    expect(models.get("a1")).toMatchObject({ number: 1, undoTurns: ["t2", "t1"], undoNumbers: [1, 2], redoTurns: null });
    expect(models.get("a2")).toMatchObject({ number: 2, undoTurns: ["t2"], commands: ["pnpm add clsx"] });
    // A journal turn that matches no transcript turn renders nowhere.
    expect(mapUndoTurns(SESSION, turn1, [row({ turn: "x", at: 1, paths: ["other.ts"] })]).size).toBe(0);
  });

  it("words the undo-to-here confirm as written (§9.5)", () => {
    expect(undoToHereCopy(3, [3, 4], 2)).toEqual({
      title: "Undo turns 3 and 4?",
      body: "This also undoes turn 4, which came after it. Files you saved yourself are not touched.",
      confirm: "Undo both",
    });
  });
});

describe("TurnResult in the existing message view", () => {
  it("keeps Undo on the last conversational reply when a collapsed server result follows", async () => {
    server = [T1()];
    serveJournal();
    await render([
      ...turn1,
      { id: "resume", role: "assistant", status: "done", origin: "background-resume", content: "Hero checks passed." },
      { id: "fire", role: "assistant", status: "done", origin: "scheduler", content: "Scheduled check finished." },
    ]);

    expect(container.querySelector('[data-origin="scheduler"] [aria-expanded="false"]')).not.toBeNull();
    const result = block(1);
    expect(result).not.toBeNull();
    expect(result!.closest(".pl-message--assistant")?.textContent).toContain("Hero checks passed.");
    expect(button(result, "Undo")).not.toBeNull();
  });

  it("renders on the assistant turn; Undo posts, shows Redo (focused) and refreshes the Diff", async () => {
    server = [T1()];
    serveJournal();
    const undo = vi.spyOn(api, "fsUndo").mockImplementation(async (body) => {
      mark(body.turns, ["src/Hero.tsx", "src/hero.css"], true);
      return { restored: ["src/Hero.tsx", "src/hero.css"], not_restored: [], message: "", incomplete: false, incomplete_reasons: [] };
    });
    const invalidate = vi.spyOn(qc, "invalidateQueries");
    await render(turn1);

    const result = block(1);
    expect(result).not.toBeNull();
    // Inside the assistant message, after its text — never a second transcript.
    expect(result!.closest(".pl-message--assistant")?.textContent).toContain("Done: the hero is bigger.");
    expect(container.querySelectorAll(".pl-message--user [data-testid='turn-result']")).toHaveLength(0);
    expect(result!.textContent).toContain("src/Hero.tsx");
    await click(button(result, "src/Hero.tsx"));
    expect(openDiff).toHaveBeenCalledWith("web", "src/Hero.tsx");

    await click(button(result, "Undo"));
    expect(undo).toHaveBeenCalledWith({ session: SESSION, turns: ["t1"] });
    const redo = button(block(1), "Redo");
    expect(redo).not.toBeNull();
    expect(button(block(1), "Undo")).toBeNull();
    expect(document.activeElement).toBe(redo);
    expect(badges(block(1))).toEqual(["undone"]);
    expect(block(1)!.className).toContain("turn-result--undone");
    expect(invalidate).toHaveBeenCalledWith({ queryKey: diffQueryKey("web") });

    // Redo → Undo (§6).
    const redoCall = vi.spyOn(api, "fsRedo").mockImplementation(async (body) => {
      mark(body.turns, ["src/Hero.tsx", "src/hero.css"], false);
      return { restored: ["src/Hero.tsx", "src/hero.css"], not_restored: [], message: "", incomplete: false, incomplete_reasons: [] };
    });
    await click(redo);
    expect(redoCall).toHaveBeenCalledWith({ session: SESSION, turns: ["t1"] });
    expect(document.activeElement).toBe(button(block(1), "Undo"));
    expect(badges(block(1))).toEqual([]);
  });

  it("a 409 names the file, changes nothing, and 'Undo the other files' posts only the unchanged ones", async () => {
    server = [T1()];
    serveJournal();
    const undo = vi
      .spyOn(api, "fsUndo")
      .mockRejectedValueOnce(
        new ApiError(409, "Nothing was restored.", "conflict", {
          code: "conflict",
          conflicts: [{ path: "src/Hero.tsx", reason: "src/Hero.tsx changed after the turn." }],
        }),
      )
      .mockImplementationOnce(async (body) => {
        mark(body.turns, body.paths ?? [], true);
        return { restored: ["src/hero.css"], not_restored: [{ path: "src/Hero.tsx", reason: "not selected" }], message: "", incomplete: false, incomplete_reasons: [] };
      });
    await render(turn1);

    const undoButton = button(block(1), "Undo");
    await click(undoButton);
    const alert = block(1)!.querySelector(".pl-alert")!;
    expect(alert.getAttribute("role")).toBe("alert");
    expect(alert.textContent).toContain("Can't undo: src/Hero.tsx changed after this turn.");
    expect(alert.textContent).toContain("Undo would overwrite that later change. Nothing was changed.");
    // No success state: Undo is still there, no Redo, no badge.
    expect(button(block(1), "Redo")).toBeNull();
    expect(button(block(1), "Undo")).not.toBeNull();
    expect(badges(block(1))).toEqual([]);

    await click(button(alert, "Open in Diff"));
    expect(openDiff).toHaveBeenCalledWith("web", "src/Hero.tsx");

    await click(button(block(1), "Undo the other files"));
    expect(undo).toHaveBeenLastCalledWith({ session: SESSION, turns: ["t1"], paths: ["src/hero.css"] });
    // Focus → the result alert (§6); the turn is partly undone, never "undone".
    const resultAlert = block(1)!.querySelector<HTMLElement>("[data-testid='turn-result-alert']");
    expect(document.activeElement).toBe(resultAlert);
    expect(resultAlert!.textContent).toContain("Partly undone");
    expect(resultAlert!.querySelector(".pl-alert")!.getAttribute("role")).toBe("status");
    expect(badges(block(1))).toEqual(["partly undone"]);
  });

  it("says a command ran before Undo; incomplete shows 'Partly undone' (status), never the undone badge", async () => {
    server = [T1(), T2()];
    serveJournal();
    vi.spyOn(api, "fsUndo").mockImplementation(async (body) => {
      mark(body.turns, ["src/Button.tsx"], true);
      return { restored: ["src/Button.tsx"], not_restored: [], message: "", incomplete: true, incomplete_reasons: [RUN_REASON] };
    });
    await render([...turn1, ...turn2]);

    const note = block(2)!.querySelector(".turn-result__note");
    expect(note?.textContent).toBe("This turn also ran pnpm add clsx. Undo won't cover what that command changed.");
    expect(note?.querySelector("code")?.textContent).toBe("pnpm add clsx");

    await click(button(block(2), "Undo"));
    const alert = block(2)!.querySelector(".pl-alert")!;
    expect(alert.getAttribute("role")).toBe("status");
    expect(alert.textContent).toContain("Partly undone");
    expect(alert.textContent).toContain(
      "Undid 1 file. Not undone: changes made by pnpm add clsx, which weren't recorded. Check Diff for anything left.",
    );
    expect(badges(block(2))).toEqual(["partly undone"]);
    expect(badges(block(2))).not.toContain("undone");
    // Undo that ran a command → "Open in Diff" (§6).
    expect(document.activeElement).toBe(button(alert, "Open in Diff"));

    await click(button(alert, "Ask Engineer to revert it"));
    expect(onDraft).toHaveBeenCalledWith(expect.stringContaining("`pnpm add clsx`"));
  });

  it("'Undo to here' asks with ConfirmDialog first; 'Undo both' posts the range and focuses the later turn's Redo", async () => {
    server = [T1(), row({ turn: "t2", at: 200, paths: ["src/Button.tsx"] })];
    serveJournal();
    const undo = vi.spyOn(api, "fsUndo").mockImplementation(async (body) => {
      mark(body.turns, ["src/Hero.tsx", "src/hero.css", "src/Button.tsx"], true);
      return { restored: ["src/Hero.tsx", "src/hero.css", "src/Button.tsx"], not_restored: [], message: "", incomplete: false, incomplete_reasons: [] };
    });
    await render([...turn1, ...turn2]);

    expect(button(block(2), "Undo")).not.toBeNull();
    await click(button(block(1), "Undo to here"));
    expect(undo).not.toHaveBeenCalled();
    const dialog = document.querySelector<HTMLElement>("[role='dialog']");
    expect(dialog?.textContent).toContain("Undo turns 1 and 2?");
    expect(dialog?.textContent).toContain("This also undoes turn 2, which came after it. Files you saved yourself are not touched.");

    // Cancel: nothing posts, focus goes back to the opener.
    await click(button(dialog, "Cancel"));
    expect(undo).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(button(block(1), "Undo to here"));

    await click(button(block(1), "Undo to here"));
    await click(button(document.querySelector("[role='dialog']"), "Undo both"));
    expect(undo).toHaveBeenCalledWith({ session: SESSION, turns: ["t2", "t1"] });
    // Redo for turns undone together is one request, on the later turn.
    const redo = button(block(2), "Redo");
    expect(redo).not.toBeNull();
    expect(button(block(1), "Redo")).toBeNull();
    expect(document.activeElement).toBe(redo);
    expect(badges(block(1))).toEqual(["undone"]);
    expect(badges(block(2))).toEqual(["undone"]);
  });

  it("renders nothing while the code pane is off", async () => {
    setCodePaneEnabled(false);
    server = [T1()];
    serveJournal();
    await render(turn1);
    expect(block(1)).toBeNull();
    expect(api.fsUndoList).not.toHaveBeenCalled();
  });
});
