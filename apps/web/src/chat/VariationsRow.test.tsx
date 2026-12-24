// The variations row (docs/design/engineer-workspace.md §4.8, §6): rendered by the REAL
// ChatSessionSlot directly above its existing PromptInput, against a mocked variations API and a
// seeded undo journal (what the transcript's TurnUndoFeed mirrors). createRoot/act, like the
// other console UI suites.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, useContext, type ComponentProps } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PromptInput } from "@protolabsai/ui/ai";

const view = vi.hoisted(() => ({ composer: null as ComponentProps<typeof PromptInput> | null }));
vi.mock("@protolabsai/ui/ai", async (original) => ({
  ...await original<typeof import("@protolabsai/ui/ai")>(),
  // The real field's contract the slot relies on: the textarea node lands on `inputRef`.
  PromptInput: (props: ComponentProps<typeof PromptInput>) => {
    view.composer = props;
    return <textarea data-testid="composer" ref={props.inputRef} readOnly value={props.value} placeholder={props.placeholder} />;
  },
}));
vi.mock("./ChatTranscript", () => ({
  ChatTranscript: ({ messages, actions }: ComponentProps<typeof ChatTranscript>) => {
    const artifact = useContext(ArtifactChatSendContext);
    const component = useContext(ComponentChatSendContext);
    return <>
      <button onClick={() => artifact!.send("Artifact send", { artifact_id: "a", version: 1 })}>Artifact</button>
      <button onClick={() => component!.send("Component send", { kind: "report", plugin: null })}>Component</button>
      <button onClick={() => actions.onRegenerate!(actions.lastAssistantId!)}>Regenerate</button>
      <div data-testid="user-message">{messages.find(m => m.role === "user")?.content}</div>
    </>;
  },
}));
// The slot's own reads (runtime status) answer from a fixture; the variations reads are real.
vi.mock("@tanstack/react-query", async (original) => {
  const actual = await original<typeof import("@tanstack/react-query")>();
  return {
    ...actual,
    useQuery: (options: Parameters<typeof actual.useQuery>[0]) =>
      String(options.queryKey[0]).startsWith("fs-undo")
        ? actual.useQuery(options)
        : { data: { identity: { name: "Gina" } } },
  };
});
vi.mock("./ComposerModelSelect", () => ({ ComposerModelSelect: () => null }));
vi.mock("./ChatStatusRail", () => ({ ChatStatusRail: () => null }));
vi.mock("./LocalTurnControls", () => ({ LocalTurnControls: () => null }));
vi.mock("./GoalRunStrip", () => ({ GoalRunStrip: () => null }));
vi.mock("./DirectiveStrip", () => ({ DirectiveWorkRequest: () => null }));
vi.mock("./sessionListSync", () => ({ registerSessionOnSend: vi.fn() }));
vi.mock("../lib/notify", () => ({ notifyIfHidden: vi.fn() }));

import { ArtifactChatSendContext } from "../artifacts/ArtifactRefChip";
import { setCodePaneEnabled } from "../codeviewer/enabled";
import { LOCKED_TEXT, openTextEdit, resetTextEdit, useTextEdit } from "../codeviewer/PreviewTextEdit";
import { api, ApiError } from "../lib/api";
import type { UndoTurn, VariantList, VariantRow } from "../lib/api";
import { chatStore } from "./chat-store";
import { ChatSessionSlot } from "./ChatSessionSlot";
import type { ChatTranscript } from "./ChatTranscript";
import { ComponentChatSendContext } from "./FrameComponentHost";
import { togglePick } from "./pickAttachments";
import { resetTurnUndoStore, useTurnUndoStore } from "./turnUndo";
import { resetVariationsStore, variationsHead } from "./variations";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const row = (over: Partial<UndoTurn> & Pick<UndoTurn, "turn" | "at" | "paths">): UndoTurn => ({
  task: null,
  preview: false,
  project: "web",
  not_undoable: [],
  changed_during_turn: [],
  captured_during_command: [],
  unrecorded: [],
  undone_paths: [],
  redoable: false,
  ...over,
});

const variant = (id: string, label: string, active = false): VariantRow => ({ id, label, at: 1, active, paths: ["src/Hero.tsx"] });

let set: VariantList;
let host: HTMLDivElement;
let root: Root;
let qc: QueryClient;
let sessionId: string;
let stream: ReturnType<typeof vi.spyOn>;

function serve(variants: VariantRow[], turn = "t2") {
  set = { turn, active: variants.find((v) => v.active)?.id ?? null, max: 4, variants, not_included: [] };
}

async function flush() {
  for (let i = 0; i < 4; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
}

async function mount(rows: UndoTurn[] = [row({ turn: "t1", at: 100, paths: ["src/App.tsx"] }), row({ turn: "t2", at: 200, paths: ["src/Hero.tsx"] })]) {
  useTurnUndoStore.setState((s) => ({ rows: { ...s.rows, [sessionId]: rows } }));
  await act(async () => root.render(
    <QueryClientProvider client={qc}>
      <ChatSessionSlot sessionId={sessionId} visible surfaceActive={false} onError={vi.fn()} />
    </QueryClientProvider>,
  ));
  await flush();
}

const rowEl = () => host.querySelector<HTMLElement>("[data-testid=variations-row]");
const position = () => host.querySelector("[data-testid=variations-position]")?.textContent;
function button(name: string): HTMLButtonElement {
  const el = [...host.querySelectorAll("button")].find((b) => (b.getAttribute("aria-label") ?? b.textContent?.trim()) === name);
  if (!el) throw new Error(`Missing button ${name}`);
  return el;
}
const hasButton = (name: string) => [...host.querySelectorAll("button")].some((b) => (b.getAttribute("aria-label") ?? b.textContent?.trim()) === name);
async function click(name: string) {
  await act(async () => button(name).click());
  await flush();
}

beforeEach(() => {
  sessionStorage.clear();
  resetTurnUndoStore();
  resetVariationsStore();
  setCodePaneEnabled(true);
  serve([variant("original", "Original"), variant("a1", "Bigger call to action"), variant("b2", "Tighter hierarchy", true)]);
  vi.spyOn(api, "fsVariants").mockImplementation(async (_s, turn) => (turn === set.turn ? structuredClone(set) : { ...set, turn, variants: [], active: null }));
  vi.spyOn(api, "fsVariantSwitch").mockImplementation(async ({ variant: id }) => {
    set = { ...set, active: id, variants: set.variants.map((v) => ({ ...v, active: v.id === id })) };
    return { variant: id, written: ["src/Hero.tsx"], not_included: [], message: "" };
  });
  vi.spyOn(api, "fsUndoList").mockResolvedValue({ session: "", turns: [] });
  stream = vi.spyOn(api, "streamChat").mockImplementation(async (_text, _session, callbacks) => {
    callbacks?.onText?.("Kept it.", false);
    callbacks?.onDone?.();
  });
  sessionId = chatStore.continueConversation({ contextId: `ctx-${Math.random()}`, title: "Variations", origin: "test" }).id;
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  resetTextEdit();
  host.remove();
  qc.clear();
  setCodePaneEnabled(false);
  sessionStorage.clear();
  vi.restoreAllMocks();
});

describe("the variations row", () => {
  it("renders directly above the existing composer only while a set is showing", async () => {
    serve([]);
    await mount();
    expect(rowEl()).toBeNull();
    expect(host.querySelector("[data-testid=composer]")).not.toBeNull();

    serve([variant("original", "Original"), variant("a1", "Bigger call to action", true)]);
    await act(async () => { await qc.invalidateQueries(); });
    await flush();
    const el = rowEl()!;
    expect(el).not.toBeNull();
    // Above the composer, in the same wrap the picks sit in.
    const composer = host.querySelector("[data-testid=composer]")!;
    expect(el.compareDocumentPosition(composer) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(el.closest(".composer-wrap")).toBe(composer.closest(".composer-wrap"));
    expect(el.getAttribute("aria-keyshortcuts")).toBe("ArrowLeft ArrowRight");
    // Position and count come from the list (Original + saved), never a fixed number.
    expect(position()).toBe("2 of 2 · Bigger call to action");
  });

  it("is absent with the code pane off, and asks only about the newest turn not undone", async () => {
    setCodePaneEnabled(false);
    await mount();
    expect(rowEl()).toBeNull();
    expect(api.fsVariants).not.toHaveBeenCalled();

    expect(variationsHead([
      row({ turn: "t1", at: 100, paths: ["a"] }),
      row({ turn: "t2", at: 200, paths: ["b"], undone_paths: ["b"] }),
      row({ turn: "t3", at: 300, paths: [] }),
    ])?.turn).toBe("t1");
  });

  it("‹ › and ←/→ call the flip route and update 'n of m · name'; the name is live text", async () => {
    await mount();
    expect(position()).toBe("3 of 3 · Tighter hierarchy");
    const live = host.querySelector("[data-testid=variations-position]")!;
    expect(live.tagName).not.toBe("BUTTON");
    expect(live.getAttribute("aria-live")).toBe("polite");

    await click("Previous variation");
    expect(api.fsVariantSwitch).toHaveBeenLastCalledWith({ session: sessionId, turn: "t2", variant: "a1" });
    expect(position()).toBe("2 of 3 · Bigger call to action");

    await act(async () => rowEl()!.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true })));
    await flush();
    expect(api.fsVariantSwitch).toHaveBeenLastCalledWith({ session: sessionId, turn: "t2", variant: "original" });
    expect(position()).toBe("1 of 3 · Original");

    // → from the first wraps forward; ‹ from the first wraps to the last.
    await act(async () => button("Next variation").dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })));
    await flush();
    expect(position()).toBe("2 of 3 · Bigger call to action");
    await click("Next variation");
    expect(position()).toBe("3 of 3 · Tighter hierarchy");
    await click("Next variation");
    expect(position()).toBe("1 of 3 · Original");
    expect(api.fsVariantSwitch).toHaveBeenCalledTimes(5);
  });

  it("locks Use this only while the variation turn includes the project being edited", async () => {
    vi.spyOn(api, "previewTextResolve").mockRejectedValue(new ApiError(409, "Refused"));
    await openTextEdit("web", "run", {
      handle: "h1", path: [1], tag: "h1", component: "", child: false, size: [1, 1], box: [0, 0, 1, 1],
    }, null);
    await mount([row({ turn: "t2", at: 200, project: null, paths: ["api/index.ts", "web/src/Hero.tsx"] })]);
    const use = button("Use this");
    use.focus();
    expect(document.activeElement).toBe(use);
    expect(use.getAttribute("aria-disabled")).toBe("true");
    expect(document.getElementById(use.getAttribute("aria-describedby")!)?.textContent).toBe(LOCKED_TEXT);
    await click("Use this");
    expect(stream).not.toHaveBeenCalled();
    expect(useTextEdit.getState().announce.text).toBe(LOCKED_TEXT);

    const other = row({ turn: "t2", at: 200, project: "api", paths: ["index.ts"] });
    act(() => useTurnUndoStore.setState({ rows: { [sessionId]: [other] } }));
    expect(button("Use this").hasAttribute("aria-disabled")).toBe(false);
    await click("Use this");
    expect(stream).toHaveBeenCalledTimes(1);
    expect(useTextEdit.getState().edit?.project).toBe("web");
  });

  it.each(["Use this", "Artifact", "Component"])("%s leaves text and picks for the next composer send", async (action) => {
    await mount();
    act(() => {
      view.composer!.onChange!("Still typing");
      togglePick(sessionId, "web", "run", {
        cursor: { path: [1], tag: "button", component: "Hero", child: false, size: [1, 1], box: [0, 0, 1, 1] },
        line: null, untrusted: '--- start ---\n{"text":"draft pick"}\n--- end ---',
      });
    });
    await click(action);
    expect(stream).toHaveBeenCalledTimes(1);
    expect(stream.mock.calls[0][0]).not.toMatch(/Still typing|draft pick/);
    expect(view.composer!.value).toBe("Still typing");
    expect(view.composer!.attachments).toMatchObject([{ number: 1 }]);
    await act(async () => view.composer!.onSubmit!());
    await flush();
    expect(stream.mock.calls[1][0]).toContain("draft pick");
    expect(stream.mock.calls[1][0]).toContain("Still typing");
    expect(view.composer!.value).toBe("");
    expect(view.composer!.attachments ?? []).toHaveLength(0);
  });

  it("'Use this' sends a normal message through the send path, focuses the message box, and is hidden on Original", async () => {
    vi.spyOn(api, "rewindChatSession").mockResolvedValue({ found: true } as Awaited<ReturnType<typeof api.rewindChatSession>>);
    await mount();
    await click("Use this");
    expect(stream).toHaveBeenCalledTimes(1);
    const text = stream.mock.calls[0][0] as string;
    const display = 'Use this: keep "Tighter hierarchy" and remove the other variations.';
    expect(text).toContain(display);
    expect(text).toContain("turn t2, variation b2");
    expect(stream.mock.calls[0][3].display).toBe(display);
    expect(host.querySelector("[data-testid=user-message]")!.textContent).toBe(display);
    // Keeping is the agent's job (its own turn, its own Undo): the row never keeps directly.
    expect(api.fsVariantSwitch).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(host.querySelector("[data-testid=composer]"));

    await click("Regenerate");
    expect(api.rewindChatSession).toHaveBeenCalledWith(sessionId, "", text, 0, true);
    expect(stream.mock.calls[1][0]).toBe(text);
    expect(host.querySelector("[data-testid=user-message]")!.textContent).toBe(display);

    await click("Previous variation");
    await click("Previous variation");
    expect(position()).toBe("1 of 3 · Original");
    expect(hasButton("Use this")).toBe(false);
  });

  it("blocks both arrows and shortcuts while busy and clears a racing turn_running refusal on settle", async () => {
    vi.mocked(api.fsVariantSwitch).mockRejectedValueOnce(
      new ApiError(409, "Engineer is still working in this session. Undo when the turn ends.", "turn_running"),
    );
    await mount();
    await click("Next variation");
    const error = () => host.querySelector("[data-testid=variations-error]");
    expect(error()?.textContent).toMatch(/switch when the turn ends/i);
    expect(error()?.textContent).not.toContain("Undo");

    act(() => chatStore.setSessionStatus(sessionId, "streaming"));
    for (const name of ["Previous variation", "Next variation", "Use this"]) expect(button(name).disabled).toBe(true);
    for (const key of ["ArrowLeft", "ArrowRight"]) {
      act(() => { rowEl()!.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true })); });
    }
    expect(api.fsVariantSwitch).toHaveBeenCalledTimes(1);
    act(() => chatStore.setSessionStatus(sessionId, "idle"));
    expect(error()).toBeNull();
    await click("Next variation");
    expect(position()).toBe("1 of 3 · Original");
  });

  it("a 409 lists the conflicting files and changes nothing", async () => {
    vi.mocked(api.fsVariantSwitch).mockRejectedValueOnce(
      new ApiError(409, "Nothing was saved.", "conflict", {
        code: "conflict",
        reason: "src/Hero.tsx no longer matches the turn.",
        conflicts: [
          { path: "src/Hero.tsx", reason: "src/Hero.tsx changed after the turn." },
          { path: "src/hero.css", reason: "src/hero.css changed after the turn." },
        ],
      }),
    );
    await mount();
    const invalidate = vi.spyOn(qc, "invalidateQueries");
    await click("Previous variation");

    const alert = host.querySelector("[data-testid=variations-conflict]")!;
    expect(alert).not.toBeNull();
    expect(alert.textContent).toContain("Can't switch: src/Hero.tsx and src/hero.css changed after this turn.");
    expect(alert.textContent).toContain("Nothing was changed.");
    expect([...alert.querySelectorAll("li")].map((li) => li.textContent)).toEqual(["src/Hero.tsx", "src/hero.css"]);
    // No success state: the position stays, nothing on disk or in the Diff/editor is re-read.
    expect(position()).toBe("3 of 3 · Tighter hierarchy");
    expect(invalidate).not.toHaveBeenCalled();

    // The next successful flip clears it.
    await click("Previous variation");
    expect(host.querySelector("[data-testid=variations-conflict]")).toBeNull();
    expect(position()).toBe("2 of 3 · Bigger call to action");
  });

  it("× hides the set without touching files", async () => {
    await mount();
    await click("Close variations");
    expect(rowEl()).toBeNull();
    expect(api.fsVariantSwitch).not.toHaveBeenCalled();
  });
});
