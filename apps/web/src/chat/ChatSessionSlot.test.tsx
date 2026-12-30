import { act, type ComponentProps } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { PromptInput } from "@protolabsai/ui/ai";
import { api, ApiError } from "../lib/api";
import { chatStore, registerGoalKickoff } from "./chat-store";
import { ChatSessionSlot } from "./ChatSessionSlot";
import { ChatTranscript } from "./ChatTranscript";
import { quoteEntry, replyContext, replyToHomeEntry } from "./homeReply";
import { useCodeViewer } from "../codeviewer/store";
import { togglePick } from "./pickAttachments";
import { turnPick, turnPicks } from "./turnPicks";
import { notePickBaseline, SEND_CHECK_MS } from "./pickStamps";
import { loadDraftContext } from "./scratchState";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const view = vi.hoisted(() => ({
  composer: null as ComponentProps<typeof PromptInput> | null,
  transcript: null as ComponentProps<typeof ChatTranscript> | null,
}));
vi.mock("@protolabsai/ui/ai", async (original) => {
  const ui = await original<typeof import("@protolabsai/ui/ai")>();
  return {
    ...ui,
    PromptInput: (props: ComponentProps<typeof PromptInput>) => {
      view.composer = props;
      return <ui.PromptInput {...props} />;
    },
  };
});
vi.mock("./ChatTranscript", () => ({
  ChatTranscript: (props: ComponentProps<typeof ChatTranscript>) => {
    view.transcript = props;
    return null;
  },
}));
vi.mock("@tanstack/react-query", async (original) => ({
  ...await original<typeof import("@tanstack/react-query")>(),
  useQuery: () => ({ data: undefined }),
}));
vi.mock("./ComposerModelSelect", () => ({ ComposerModelSelect: () => null }));
vi.mock("./ChatStatusRail", () => ({ ChatStatusRail: () => null }));
vi.mock("./LocalTurnControls", () => ({ LocalTurnControls: () => null }));
vi.mock("./GoalRunStrip", () => ({ GoalRunStrip: () => null }));
vi.mock("./DirectiveStrip", () => ({ DirectiveWorkRequest: () => null }));
vi.mock("./sessionListSync", () => ({ registerSessionOnSend: vi.fn() }));

let host: HTMLDivElement;
let root: Root;
let sessionId: string;
beforeEach(async () => {
  sessionStorage.clear();
  vi.spyOn(api, "rewindChatSession").mockResolvedValue({ found: true } as Awaited<ReturnType<typeof api.rewindChatSession>>);
  // Picked files hold still unless a test moves them (pickStamps.ts send-time check).
  vi.spyOn(api, "fsStamp").mockResolvedValue({ project: "app", is_git: true, stamp: "tree-1", file: "file-1" });
  const session = chatStore.continueConversation({ contextId: "ctx-original", title: "Original", origin: "From Claude Code" });
  sessionId = session.id;
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root.render(
    <ChatSessionSlot sessionId={sessionId} visible surfaceActive={false} onError={vi.fn()} />,
  ));
});
afterEach(() => {
  act(() => root.unmount());
  host.remove();
  sessionStorage.clear();
  vi.useRealTimers();
  vi.restoreAllMocks();
});
async function send(text: string) {
  await act(async () => view.composer!.onChange!(text));
  await act(async () => view.composer!.onSubmit!());
  // A send with picks first re-checks their files' stamps (async, bounded).
  await act(async () => {
    if (vi.isFakeTimers()) await vi.advanceTimersByTimeAsync(0);
    else await new Promise((r) => setTimeout(r, 0));
  });
}

it.each(["failed", "failed-then-done", "throw"] as const)(
  "keeps hidden continuation context through %s and consumes it only after a successful retry",
  async (failure) => {
    expect(host.querySelector("textarea")!.value).not.toContain("<!--");
    const reference = loadDraftContext(sessionId);
    expect(reference).toContain('recall_session(session_id="ctx-original")');
    const stream = vi.spyOn(api, "streamChat").mockImplementationOnce(async (_text, _session, callbacks) => {
      if (failure === "throw") throw new Error("offline");
      callbacks?.onFailed?.("model failed");
      if (failure === "failed-then-done") callbacks?.onDone?.();
    }).mockImplementation(async (_text, _session, callbacks) => {
      callbacks?.onText?.("Answer", false);
      callbacks?.onDone?.();
    });
    await send("What happened?");
    expect(stream.mock.calls[0][0]).toBe(`What happened?\n\n${reference}`);
    expect(stream.mock.calls[0][3]?.display).toBe("What happened?");
    expect(loadDraftContext(sessionId)).toBe(reference);
    await send("Try again");
    expect(stream.mock.calls[1][0]).toBe(`Try again\n\n${reference}`);
    expect(loadDraftContext(sessionId)).toBe("");
    const messages = chatStore.getSnapshot().sessions.find((s) => s.id === sessionId)!.messages;
    expect(messages.filter((m) => m.role === "user").every((m) => !m.content.includes("<!--"))).toBe(true);

    // Rewind discards the server's original turn: regeneration must restore its reference.
    const assistant = messages[messages.length - 1];
    await act(async () => view.transcript!.actions.onRegenerate!(assistant.id!));
    expect(api.rewindChatSession).toHaveBeenCalled();
    expect(stream.mock.calls[2][0]).toBe(`Try again\n\n${reference}`);
    await send("Next question");
    expect(stream.mock.calls[3][0]).toBe("Next question");
  },
);

it("leaves continuation context for the composer when an automatic kickoff sends first", async () => {
  vi.useFakeTimers();
  const reference = loadDraftContext(sessionId);
  const stream = vi.spyOn(api, "streamChat").mockImplementation(async (_text, _session, callbacks) => {
    callbacks?.onDone?.();
  });
  await act(async () => {
    registerGoalKickoff(sessionId, "Start the goal");
    await vi.advanceTimersByTimeAsync(0);
  });
  expect(stream.mock.calls[0][0]).toBe("Start the goal");
  expect(loadDraftContext(sessionId)).toBe(reference);
  await send("Continue the conversation");
  expect(stream.mock.calls[1][0]).toBe(`Continue the conversation\n\n${reference}`);
});

// "Reply" on a Home card (#5545): the hidden reference belongs to the quote it came with.
it("sends a Reply reference only with a message that still carries its quote", async () => {
  const continuation = loadDraftContext(sessionId);
  const reply = { quote: quoteEntry("Fleet member sol stopped", "Check its logs."), context: replyContext("the Home entry \"Fleet member sol stopped\"") };
  const stream = vi.spyOn(api, "streamChat").mockImplementation(async (_text, _session, callbacks) => {
    callbacks?.onText?.("Answer", false);
    callbacks?.onDone?.();
  });

  // The operator deletes the quote and writes something unrelated: no reference goes with it.
  await act(async () => replyToHomeEntry(sessionId, reply));
  expect(view.composer!.value).toContain("> Fleet member sol stopped");
  expect(loadDraftContext(sessionId)).toContain(reply.context);
  await send("What is the weather?");
  expect(stream.mock.calls[0][0]).toBe(`What is the weather?\n\n${continuation}`);
  expect(loadDraftContext(sessionId)).toBe("");

  // With the quote kept, the reference goes along, and is consumed by the successful send.
  await act(async () => replyToHomeEntry(sessionId, reply));
  await send(`${view.composer!.value}restart it`);
  expect(stream.mock.calls[1][0]).toBe(`${reply.quote}restart it\n\n${reply.context}`);
  expect(stream.mock.calls[1][3]?.display).toBe(`${reply.quote}restart it`);
  await send("Thanks");
  expect(stream.mock.calls[2][0]).toBe("Thanks");
});

it("keeps a sent Reply reference for the retry after a failed send", async () => {
  const continuation = loadDraftContext(sessionId);
  const reply = { quote: quoteEntry("Fleet member sol stopped"), context: replyContext("the Home entry \"Fleet member sol stopped\"") };
  const stream = vi.spyOn(api, "streamChat").mockImplementationOnce(async (_text, _session, callbacks) => {
    callbacks?.onFailed?.("model failed");
  }).mockImplementation(async (_text, _session, callbacks) => {
    callbacks?.onDone?.();
  });
  await act(async () => replyToHomeEntry(sessionId, reply));
  // The quote sits above the lead this chat's draft already held.
  const text = `${view.composer!.value} restart it`;
  expect(text.startsWith(reply.quote)).toBe(true);
  await send(text);
  expect(stream.mock.calls[0][0]).toBe(`${text}\n\n${continuation}\n${reply.context}`);
  await send("Try again");
  expect(stream.mock.calls[1][0]).toBe(`Try again\n\n${continuation}\n${reply.context}`);
  expect(loadDraftContext(sessionId)).toBe("");
});

it.each(["working", "TASK_STATE_WORKING", "TASK_STATE_SUBMITTED", "TASK_STATE_COMPLETED", "offline", "silent-close"])(
  "recovers a mobile stream drop without resending the accepted turn (%s)",
  async (state) => {
    const stream = vi.spyOn(api, "streamChat").mockImplementation(async (_text, _session, callbacks) => {
      callbacks?.onTaskId?.("accepted");
      callbacks?.onTaskState?.("TASK_STATE_WORKING");
      if (state === "silent-close") {
        callbacks?.onRoomReply?.({ author: { name: "helper" }, from: "operator", text: "", ok: true });
      }
      if (state === "TASK_STATE_COMPLETED") {
        callbacks?.onToolCall?.({ id: "card", name: "lookup", phase: "start", input: "{}" });
        callbacks?.onRoomReply?.({ author: { name: "helper" }, from: "operator", text: "Result", ok: true });
      }
      // The first server chunk creates the artifact. Later chunks append.
      callbacks?.onText?.("Pa", false);
      callbacks?.onText?.("rt", true);
      if (state === "silent-close") return callbacks?.onDone?.();
      throw new TypeError("Load failed");
    });
    const completed = { state: "TASK_STATE_COMPLETED", text: "Part two" };
    const read = vi.spyOn(api, "getTask").mockResolvedValue(completed);
    if (state === "offline") read.mockRejectedValueOnce(new TypeError("Load failed"));
    else if (state !== completed.state && state !== "silent-close") read.mockResolvedValueOnce({ state, text: "" });
    const resume = vi.spyOn(api, "resumeTask").mockResolvedValue(undefined);
    await send("Run once");
    expect(stream).toHaveBeenCalledTimes(1);
    expect(resume.mock.calls.map(([id]) => id)).toEqual(state === completed.state ? [] : ["accepted"]);
    const messages = chatStore.getSnapshot().sessions.find((s) => s.id === sessionId)!.messages;
    expect(messages[messages.length - 1]).toMatchObject({ status: "done", content: "Part two", taskId: "accepted" });
    if (state === "silent-close") expect(messages[messages.length - 1].author?.name).toBe("helper");
    if (state === completed.state) {
      expect(messages.find((m) => m.splitOf)?.toolCalls?.[0].status).toBe("done");
    }
    expect(chatStore.getSnapshot().sessionStatusMap[sessionId]).toBe("idle");
    expect(loadDraftContext(sessionId)).toBe("");
  },
);

// #5477: the task parked, but the send stream never delivered its park frame.
it.each([
  "input-required", "auth-required", "failed", "read-fails", "http-error", "api-error", "no-task", "post-park", "stop-during-read",
])("settles a dropped send from the durable task (%s)", async (state) => {
  const question = { question: "Which fruit?" };
  const error = state === "http-error" ? new Error("502 network error")
    : state === "api-error" ? new ApiError(502, "network error") : new TypeError("network error");
  let stopStream: AbortSignal | undefined;
  const getTask = vi.spyOn(api, "getTask").mockImplementation(async () => {
    if (state === "stop-during-read") await view.composer!.onStop!();
    if (state === "read-fails") throw new Error("task unavailable");
    return { state, text: "" };
  });
  vi.spyOn(api, "cancelTask").mockResolvedValue({});
  const resume = vi.spyOn(api, "resumeTask").mockImplementation(async (_task, _session, handlers) => {
    handlers?.onInputRequired?.(question);
    handlers?.onTaskState?.(state);
  });
  vi.spyOn(api, "streamChat").mockImplementation(async (_text, _session, callbacks) => {
    stopStream = callbacks?.signal;
    if (state !== "no-task") callbacks?.onTaskId?.("parked-task");
    if (state === "post-park") {
      callbacks?.onInputRequired?.(question);
      callbacks?.onTaskState?.("input-required");
    }
    throw error;
  });
  await send("Ask me a question");
  const messages = chatStore.getSnapshot().sessions.find((s) => s.id === sessionId)!.messages;
  const bubble = messages[messages.length - 1];
  if (["input-required", "auth-required", "post-park"].includes(state)) {
    expect(host.textContent).toContain("Which fruit?");
    expect(bubble).toMatchObject({ status: "streaming", paused: true, taskId: "parked-task" });
    expect(bubble.content).not.toContain("network error");
    expect(chatStore.getSnapshot().sessionStatusMap[sessionId]).toBe("idle");
  } else if (state === "stop-during-read") {
    expect(stopStream?.aborted).toBe(true);
    expect(bubble.status).toBe("done");
    expect(resume).not.toHaveBeenCalled();
  } else {
    expect(bubble).toMatchObject({ status: "error", content: error.message });
    expect(resume).not.toHaveBeenCalled();
  }
  expect(getTask).toHaveBeenCalledTimes(["http-error", "api-error", "no-task", "post-park"].includes(state) ? 0 : 1);
});

function pick(index: number, file: string | null) {
  togglePick(sessionId, "app", "run", {
    cursor: { path: [index], tag: "button", component: "HeroCta", child: false, size: [148, 40], box: [0, 0, 1, 1] },
    untrusted: `--- AGENT_BROWSER_PAGE_CONTENT nonce=abc origin=preview ---\n${JSON.stringify({ file, text: "untrusted copy" })}\n--- END_AGENT_BROWSER_PAGE_CONTENT nonce=abc ---`,
    line: index === 2 ? 9 : 42, line_status: index === 2 ? "approximate" : "exact",
  });
  const items = useCodeViewer.getState().picks.get(sessionId) ?? [];
  notePickBaseline(items[items.length - 1]);
}

it("sends a pick whose file changed right before Send as approximate, in the chip and the fenced text", async () => {
  const stream = vi.spyOn(api, "streamChat").mockImplementation(async (_text, _session, callbacks) => {
    callbacks?.onDone?.();
  });
  act(() => pick(1, "src/Hero.tsx"));
  await act(async () => {});
  expect(view.composer!.attachments?.[0].meta).toBe("Hero.tsx:42");
  // Two lines added above the element in an outside editor: no fs.changed, no poll yet.
  vi.mocked(api.fsStamp).mockResolvedValue({ project: "app", is_git: true, stamp: "tree-2", file: "file-2" });
  await send("Why?");
  expect(stream).toHaveBeenCalledTimes(1);
  expect(stream.mock.calls[0][0]).toContain("Pick 1 (approximate line 42)");
  expect(stream.mock.calls[0][0]).not.toContain("exact line");
});

it("ties the sent picks to the turn's task id, not the draft (a variation flip's element)", async () => {
  vi.spyOn(api, "streamChat").mockImplementation(async (_text, _session, callbacks) => {
    callbacks?.onTaskId?.("task-9");
    callbacks?.onDone?.();
  });
  act(() => { pick(4, "src/Hero.tsx"); pick(1, "src/Hero.tsx"); });
  const [first, second] = useCodeViewer.getState().picks.get(sessionId)!;
  await send("Two versions of this");
  expect(useCodeViewer.getState().picks.get(sessionId) ?? []).toEqual([]);
  expect(turnPicks(sessionId, "task-9")).toEqual([
    { key: first.chip.id, project: "app", path: [4], tag: "button" },
    { key: second.chip.id, project: "app", path: [1], tag: "button" },
  ]);
  expect(turnPick(sessionId, "task-9")?.key).toBe(first.chip.id);
  // A later pick in the draft changes nothing about that turn.
  act(() => pick(2, "src/Hero.tsx"));
  expect(turnPick(sessionId, "task-9")?.key).toBe(first.chip.id);
  expect(turnPick(sessionId, "other-task")).toBeNull();
});

it("keeps an unchanged picked file exact at Send", async () => {
  const stream = vi.spyOn(api, "streamChat").mockImplementation(async (_text, _session, callbacks) => {
    callbacks?.onDone?.();
  });
  act(() => pick(1, "src/Hero.tsx"));
  await send("Why?");
  expect(stream.mock.calls[0][0]).toContain("Pick 1 (exact line 42)");
});

it.each(["fails", "hangs"] as const)("sends as approximate, without waiting past the bound, when the Send check %s", async (mode) => {
  const stream = vi.spyOn(api, "streamChat").mockImplementation(async (_text, _session, callbacks) => {
    callbacks?.onDone?.();
  });
  act(() => pick(1, "src/Hero.tsx"));
  await act(async () => {});
  vi.useFakeTimers();
  vi.mocked(api.fsStamp).mockImplementation(() => mode === "fails"
    ? Promise.reject(new Error("offline")) : new Promise(() => {}));
  await act(async () => view.composer!.onChange!("Why?"));
  await act(async () => view.composer!.onSubmit!());
  await act(async () => { await vi.advanceTimersByTimeAsync(mode === "fails" ? 0 : SEND_CHECK_MS - 1); });
  if (mode === "hangs") {
    expect(stream).not.toHaveBeenCalled();
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  }
  expect(stream).toHaveBeenCalledTimes(1);
  expect(stream.mock.calls[0][0]).toContain("Pick 1 (approximate line 42)");
});

it("keeps numbered picks after rejection before a task id", async () => {
  const stream = vi.spyOn(api, "streamChat").mockRejectedValueOnce(new Error("offline"))
    .mockImplementation(async (_text, _session, callbacks) => { callbacks?.onDone?.(); });
  act(() => {
    for (const n of [1, 2, 3, 2]) pick(n, "src/Hero.tsx");
  });
  await send("Compare 1 and 3");
  expect(view.composer!.attachments?.map(a => a.number)).toEqual([1, 3]);
  await send("Compare 1 and 3");
  expect(stream.mock.calls[1][0]).toBe(stream.mock.calls[0][0]);
  expect(host.querySelector(".pl-prompt__chip")).toBeNull();
});

it("regenerates twice with the original fenced pick and keeps the bubble clean", async () => {
  const stream = vi.spyOn(api, "streamChat").mockImplementation(async (_text, _session, callbacks) => {
    callbacks?.onText?.("Answer", false);
    callbacks?.onDone?.();
  });
  act(() => pick(1, "src/Hero.tsx"));
  await send("Why?");
  const original = stream.mock.calls[0][0];
  expect(original).toContain("untrusted copy");
  const messages = () => chatStore.getSnapshot().sessions.find(s => s.id === sessionId)!.messages;
  const userId = messages().find(m => m.role === "user")!.id;
  act(() => pick(2, "src/Other.tsx"));
  for (const attempt of [1, 2]) {
    const { onRegenerate, lastAssistantId } = view.transcript!.actions;
    await act(async () => onRegenerate!(lastAssistantId!));
    expect(view.transcript!.actions.lastAssistantId).not.toBe(lastAssistantId);
    expect(stream.mock.calls[attempt][0]).toBe(original);
    expect(api.rewindChatSession).toHaveBeenNthCalledWith(attempt, sessionId, "", original, 0, true);
    expect(messages().filter(m => m.role === "user")).toMatchObject([
      { id: userId, content: "Why?\n\nAttached: 1 Button · Hero.tsx:42", pickText: original },
    ]);
    expect(view.composer!.attachments).toMatchObject([{ meta: "Other.tsx:~9" }]);
  }
});

it("keeps draft text, hands focus along the attachment row, and sends a pick alone", async () => {
  const stream = vi.spyOn(api, "streamChat").mockImplementation(async (_text, _session, callbacks) => {
    callbacks?.onDone?.();
  });
  await act(async () => {
    view.composer!.onChange!("shorten 1");
    pick(1, "src/Hero.tsx");
    pick(2, "src/Hero.tsx");
    pick(3, null);
  });
  const field = host.querySelector("textarea")!;
  expect(field.value).toBe("shorten 1");
  const open = host.querySelector<HTMLButtonElement>(".pl-prompt__chip-open")!;
  expect(open.getAttribute("aria-label")).toBe("Pick 1, Button, Hero.tsx line 42. Opens in Code.");
  expect(host.querySelector(".pl-prompt__chip--info")?.textContent).toContain("Hero.tsx:~9");
  const unknown = host.querySelector(".pl-prompt__chip--warning")!;
  expect(unknown.textContent).toContain("Source unknown. Engineer will search for it.");
  expect(unknown.querySelectorAll("button")).toHaveLength(1);

  const removes = host.querySelectorAll<HTMLButtonElement>(".pl-prompt__chip-remove");
  const key = (key: string) => act(() => {
    document.activeElement!.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true }));
  });
  act(() => open.focus());
  key("Delete");
  expect(document.activeElement).toBe(removes[1]);
  act(() => removes[2].focus());
  key("Backspace");
  expect(document.activeElement).toBe(removes[1]);
  key("Delete");
  expect(document.activeElement).toBe(field);

  await act(async () => { view.composer!.onChange!(""); pick(1, "src/Hero.tsx"); });
  const submit = host.querySelector<HTMLButtonElement>(".pl-prompt__send")!;
  expect(submit.disabled).toBe(false);
  await act(async () => submit.click());
  expect(stream.mock.calls[0][0]).toContain("untrusted page content:");
  expect(stream.mock.calls[0][0]).toContain("untrusted copy");
  expect(stream.mock.calls[0][3]?.display).not.toContain("untrusted copy");
  expect(host.querySelector(".pl-prompt__chip")).toBeNull();
  expect(submit.disabled).toBe(true);
});
