// Reattach vs paused/rejected task states (#3082). The key invariant: a turn
// PAUSED on the operator (input-required / auth-required) must return the
// SESSION to idle — so the re-rendered HITL form's buttons work — WITHOUT
// finalize(), which would stamp the message "done" for a turn the server still
// owns. And the fallback poller must stop immediately on paused AND rejected
// states instead of continuing to poll with the session stuck
// "streaming". Terminal turns (completed/failed/canceled) keep finalizing
// exactly as before (regression guard).
//
// Mocks only the api transport (importOriginal keeps the rest real, matching
// promptSlashCommand.test.ts); drives the REAL chatStore so session status and
// message status are asserted on actual store behavior.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { landResumedTurn } from "../app/ChatResumeWatch";
import { resumedTurnRender, settleResumedTurn } from "../app/resumedTurn";
import { applyProgressFrame } from "../app/serverTurnProgress";
import { api } from "../lib/api";
import { makeA2ADispatcher } from "../lib/api/a2aStream";
import { foldPlan } from "./parts";
import { chatStore } from "./chat-store";
import {
  noteParkedTurnResumed,
  parkedResumeCount,
  reattachKeyForMessages,
  reattachOrReconcile,
  reattachTurn,
  settleAnsweredPause,
} from "./reattach";
import { liveMessageId, noteTurnFinished, noteTurnStarted, resetServerTurns } from "./server-turn-store";
import { messagesFromDurableTurn } from "./sessionHydration";
import { beginLocalTurn, reconcileSessionStatus } from "./sessionLiveness";
import { removeKey, writeKey } from "../lib/storage";
import { claimTurn, TURN_OWNER_STALE_MS, turnOwnerKey } from "./turnOwner";
import { finalizeStoppedMessages } from "./stopTurn";
import { formResponseText } from "./useHitl";

vi.mock("../lib/api", async (importOriginal) => {
  const mod = await importOriginal<typeof import("../lib/api")>();
  return { ...mod, api: { ...mod.api, resumeTask: vi.fn(), getTask: vi.fn(), replayTask: vi.fn() } };
});

const resumeTask = vi.mocked(api.resumeTask);
const getTask = vi.mocked(api.getTask);
const replayTask = vi.mocked(api.replayTask);

// The mock resolutions are all synchronous promises, so one macrotask drains
// the whole run()/fallbackPoll() chain; a second is cheap insurance.
async function settle() {
  await new Promise((resolve) => setTimeout(resolve, 0));
  await new Promise((resolve) => setTimeout(resolve, 0));
}

const ASSISTANT_ID = "a1";
const TASK_ID = "t1";

it("changes the reattach dependency when hydration fills an already-mounted empty tab", () => {
  expect(reattachKeyForMessages([])).toBe("");
  expect(reattachKeyForMessages([
    { id: ASSISTANT_ID, role: "assistant", content: "partial", status: "streaming", taskId: TASK_ID },
  ])).toBe(`${ASSISTANT_ID}:${TASK_ID}`);
});

/** A session whose last assistant message is stuck `streaming` — the exact
 *  shape the ChatSessionSlot reattach effect hands to reattachTurn. */
function seedStuckSession(): string {
  const session = chatStore.createSession();
  chatStore.updateMessages(session.id, [
    { id: "u1", role: "user", content: "deploy the release", status: "done" },
    { id: ASSISTANT_ID, role: "assistant", content: "partial answer", status: "streaming", taskId: TASK_ID },
  ]);
  chatStore.setSessionStatus(session.id, "streaming");
  return session.id;
}

/** A session whose stuck assistant message already rendered its tool cards but
 *  NOT the trailing prose — the exact shape after toggling fleet agents away
 *  mid-turn: the tool group is an ordered `part`, the answer artifact never
 *  arrived, so the client's `content` is only the pre-tool preamble (if any).
 *  ChatMessageView renders such a bubble FROM its parts, so a finalize that only
 *  patches `content` would leave the transcript stopped at the last tool card. */
function seedStuckMultiPartSession(preamble = ""): string {
  const session = chatStore.createSession();
  chatStore.updateMessages(session.id, [
    { id: "u1", role: "user", content: "deploy the release", status: "done" },
    {
      id: ASSISTANT_ID,
      role: "assistant",
      content: preamble,
      status: "streaming",
      taskId: TASK_ID,
      toolCalls: [{ id: "c1", name: "run_command", status: "running" }],
      parts: preamble
        ? [{ kind: "text", text: preamble }, { kind: "tools", ids: ["c1"] }]
        : [{ kind: "tools", ids: ["c1"] }],
    },
  ]);
  chatStore.setSessionStatus(session.id, "streaming");
  return session.id;
}

function assistantMessage(sessionId: string) {
  return chatStore
    .getSnapshot()
    .sessions.find((s) => s.id === sessionId)
    ?.messages.find((m) => m.id === ASSISTANT_ID);
}

/** The text of the trailing answer run below the tool cards — what actually renders
 *  under the WorkBlock. Empty when the trailing prose part is missing (the bug). */
function trailingText(sessionId: string): string | undefined {
  const parts = assistantMessage(sessionId)?.parts ?? [];
  const last = parts[parts.length - 1];
  return last?.kind === "text" ? last.text : undefined;
}

function sessionStatus(sessionId: string) {
  return chatStore.getSnapshot().sessionStatusMap[sessionId];
}

let cancels: Array<() => void> = [];
function attach(sessionId: string, hooks?: Parameters<typeof reattachTurn>[3]) {
  const cancel = reattachTurn(sessionId, ASSISTANT_ID, TASK_ID, hooks);
  cancels.push(cancel);
  return cancel;
}

beforeEach(() => {
  resumeTask.mockReset();
  getTask.mockReset();
  replayTask.mockReset();
});

afterEach(() => {
  cancels.forEach((cancel) => cancel());
  cancels = [];
});

// ---------------------------------------------------------------------------
// cancelled before it settled: the session status it claimed must not be orphaned
// ---------------------------------------------------------------------------

describe("reattach cancelled before it settles", () => {
  it("hands the session back when another producer settled the bubble first", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockImplementation(() => new Promise<never>(() => {})); // the resubscribe never answers
    const cancel = attach(sessionId);
    await settle();
    expect(sessionStatus(sessionId)).toBe("streaming");

    // The bus's `chat.resumed` replaces the preview with the final answer, so the slot's
    // effect (keyed on the streaming bubble) cancels the reattach. THE BUG: nothing then
    // released the "streaming" run() had set — Stop stayed up and Send disabled for good.
    const cur = chatStore.getSnapshot().sessions.find((s) => s.id === sessionId)!;
    chatStore.updateMessages(
      sessionId,
      cur.messages.map((m) => (m.id === ASSISTANT_ID ? { ...m, content: "final answer", status: "done" as const } : m)),
    );
    cancel();

    expect(sessionStatus(sessionId)).toBe("idle");
    expect(getTask).not.toHaveBeenCalled(); // released by the cancel, not by a finalize
    expect(assistantMessage(sessionId)?.content).toBe("final answer"); // the settled bubble is left alone
  });

  it("leaves a turn that is still live streaming, for the reattach the next mount starts", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockImplementation(() => new Promise<never>(() => {}));
    const cancel = attach(sessionId);
    await settle();
    cancel(); // an unmount mid-turn: the bubble is still streaming
    expect(sessionStatus(sessionId)).toBe("streaming");
    expect(assistantMessage(sessionId)?.status).toBe("streaming");
  });

  it("never releases a status a turn started since holds", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockResolvedValue(undefined);
    getTask.mockResolvedValue({ state: "completed", text: "done" });
    const cancel = attach(sessionId);
    await settle();
    expect(sessionStatus(sessionId)).toBe("idle"); // finalize settled it
    // A local turn has claimed the session since. It is in the window where no bubble reads
    // streaming (its post-stream GetTask reconcile), so only its own registration says live.
    const endTurn = beginLocalTurn(sessionId);
    chatStore.setSessionStatus(sessionId, "streaming");
    cancel();
    expect(sessionStatus(sessionId)).toBe("streaming");
    endTurn();
  });

  // A GetTask that was already out when the cancel landed must not finalize afterwards:
  // the cancel handed the session back, and the turn started since owns it now.
  function deferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((r) => {
      resolve = r;
    });
    return { promise, resolve };
  }

  /** `chat.resumed` settled the bubble; the slot cancels; then the operator (or a ladder
   *  re-send) starts a fresh turn in the same slot. */
  function settleCancelAndStartNewTurn(sessionId: string, cancel: () => void) {
    const cur = chatStore.getSnapshot().sessions.find((s) => s.id === sessionId)!;
    chatStore.updateMessages(
      sessionId,
      cur.messages.map((m) => (m.id === ASSISTANT_ID ? { ...m, content: "final answer", status: "done" as const } : m)),
    );
    cancel();
    expect(sessionStatus(sessionId)).toBe("idle");
    const next = chatStore.getSnapshot().sessions.find((s) => s.id === sessionId)!;
    chatStore.updateMessages(sessionId, [
      ...next.messages,
      { id: "u2", role: "user", content: "and the changelog", status: "done" },
      { id: "a2", role: "assistant", content: "", status: "streaming" },
    ]);
    chatStore.setSessionStatus(sessionId, "streaming");
  }

  it("a late GetTask after the stream closed never finalizes over a turn started since", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockResolvedValue(undefined); // the stream closed: run() confirms off GetTask
    const late = deferred<{ state: string; text: string }>();
    getTask.mockReturnValue(late.promise);
    const cancel = attach(sessionId);
    await settle();
    expect(getTask).toHaveBeenCalledTimes(1);

    settleCancelAndStartNewTurn(sessionId, cancel);
    late.resolve({ state: "completed", text: "late answer" });
    await settle();

    expect(sessionStatus(sessionId)).toBe("streaming"); // the new turn keeps Stop, Send stays locked
    expect(assistantMessage(sessionId)?.content).toBe("final answer"); // nor is the settled bubble rewritten
  });

  it("a late GetTask on the fallback poller never finalizes over a turn started since", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockRejectedValue(new Error("task is not running")); // not cold: fall back to the poller
    replayTask.mockResolvedValue("completed");
    const late = deferred<{ state: string; text: string }>();
    getTask.mockReturnValue(late.promise);
    const cancel = attach(sessionId);
    await settle();
    expect(getTask).toHaveBeenCalledTimes(1);

    settleCancelAndStartNewTurn(sessionId, cancel);
    late.resolve({ state: "completed", text: "late answer" });
    await settle();

    expect(sessionStatus(sessionId)).toBe("streaming");
    expect(assistantMessage(sessionId)?.content).toBe("final answer");
  });
});

// ---------------------------------------------------------------------------
// a participant's row mid-turn is not the turn ending
// ---------------------------------------------------------------------------

describe("reattach key skips participant rows", () => {
  it("a delegate's reply mid-turn keeps the reattach, so the turn's own end releases the session", async () => {
    const session = chatStore.createSession();
    const liveId = liveMessageId(TASK_ID, session.id);
    chatStore.updateMessages(session.id, [
      { id: "u1", role: "user", content: "ask claude-code to check the diff", status: "done" },
      { id: liveId, role: "assistant", content: "Asking claude-code…", status: "streaming", taskId: TASK_ID },
    ]);
    chatStore.setSessionStatus(session.id, "streaming");
    resumeTask.mockImplementation(() => new Promise<never>(() => {})); // the turn is still running
    const messagesOf = () => chatStore.getSnapshot().sessions.find((s) => s.id === session.id)!.messages;

    // The slot: its reattach effect is keyed on reattachKeyForMessages and cancels the
    // reattach whenever that key changes (ChatSessionSlot's `[sessionId, reattachKey]` deps).
    const cancel = reattachTurn(session.id, liveId, TASK_ID);
    cancels.push(cancel);
    let key = reattachKeyForMessages(messagesOf());
    let slotCancelled = false;
    const rerender = () => {
      const next = reattachKeyForMessages(messagesOf());
      if (next === key) return;
      key = next;
      if (!slotCancelled) {
        slotCancelled = true;
        cancel();
      }
    };
    await settle();

    // A participant answers while the lead's turn runs: the bus folds it in as its own row,
    // already settled, AFTER the still-streaming preview. The turn has not ended.
    chatStore.updateMessages(
      session.id,
      applyProgressFrame(messagesOf(), {
        session: session.id,
        taskId: TASK_ID,
        kind: "room",
        id: "r1",
        author: "claude-code",
        text: "The diff is clean.",
        ok: true,
      }),
    );
    rerender();
    expect(slotCancelled).toBe(false);
    expect(sessionStatus(session.id)).toBe("streaming");

    // The turn ends: `chat.resumed` settles the preview, which is what ends the reattach —
    // and with the reattach still the one holding the status, the session is handed back.
    const render = resumedTurnRender({ session_id: session.id, task_id: TASK_ID, text: "Checked: clean.", state: "completed" })!;
    chatStore.updateMessages(session.id, settleResumedTurn(messagesOf(), render, undefined, "resume-1"));
    rerender();
    expect(slotCancelled).toBe(true);
    expect(sessionStatus(session.id)).toBe("idle");
  });
});

describe("two server turns overlapping on one session", () => {
  afterEach(() => resetServerTurns());

  // The sequence a watch reaction produces when it closes a task: the self-improvement review
  // is queued into the same chat and its `turn.started` lands while the reaction still runs.
  // The reaction (origin `watch`) has no `chat.resumed`; the reattach is what settles it.
  it("the first turn's preview is settled when it ends, not left spinning under the second's answer", async () => {
    const session = chatStore.createSession();
    const WATCH = "task-watch";
    const REVIEW = "task-review";
    const watchId = liveMessageId(WATCH, session.id);
    const messagesOf = () => chatStore.getSnapshot().sessions.find((s) => s.id === session.id)!.messages;
    const fold = (taskId: string, text: string) =>
      chatStore.updateMessages(
        session.id,
        applyProgressFrame(messagesOf(), { session: session.id, taskId, kind: "text", text }),
      );
    // The watch turn already ended on the server by the time anything resubscribes.
    resumeTask.mockRejectedValue(new Error("Task is in terminal state"));
    getTask.mockResolvedValue({ state: "completed", text: "Adoption merged." } as never);
    replayTask.mockResolvedValue(undefined as never);

    // The slot's reattach effect, keyed on reattachKeyForMessages.
    let key = "";
    const rerender = () => {
      const next = reattachKeyForMessages(messagesOf(), session.id);
      if (next === key) return;
      key = next;
      const cancel = reattachOrReconcile(session.id);
      if (cancel) cancels.push(cancel);
    };

    noteTurnStarted(session.id, "reacting to a triggered watch…");
    fold(WATCH, "Checking the adoption PR…");
    rerender();
    expect(key).toBe(""); // watched live: the bus feeds it

    noteTurnStarted(session.id, "running a scheduled task…"); // the review, queued behind it
    noteTurnFinished(session.id, WATCH); // the count drops to 1 — the label stays up
    rerender();
    expect(key).toBe(`${watchId}:${WATCH}`);
    await settle();
    expect(messagesOf().find((m) => m.id === watchId)?.status).toBe("done");

    // The review streams and settles through `chat.resumed`, below the reaction's bubble.
    fold(REVIEW, "Reviewing…");
    const render = resumedTurnRender({ session_id: session.id, task_id: REVIEW, text: "No changes.", state: "completed" })!;
    chatStore.updateMessages(session.id, settleResumedTurn(messagesOf(), render, "scheduler", "resume-1"));
    noteTurnFinished(session.id, REVIEW);
    rerender();
    expect(messagesOf().filter((m) => m.status === "streaming")).toEqual([]);
  });

  it("a preview already buried under the later turn's answer is still picked up", () => {
    const session = chatStore.createSession();
    const watchId = liveMessageId("task-watch", session.id);
    chatStore.updateMessages(session.id, [
      { id: watchId, role: "assistant", content: "Checking…", status: "streaming", taskId: "task-watch" },
      { id: "review", role: "assistant", content: "No changes.", status: "done", taskId: "task-review" },
    ]);
    const messagesOf = () => chatStore.getSnapshot().sessions.find((s) => s.id === session.id)!.messages;
    expect(reattachKeyForMessages(messagesOf(), session.id)).toBe("");
    noteTurnStarted(session.id, "reacting to a triggered watch…");
    noteTurnFinished(session.id, "task-watch");
    expect(reattachKeyForMessages(messagesOf(), session.id)).toBe(`${watchId}:task-watch`);
  });
});

// ---------------------------------------------------------------------------
// the session-status reconciler, walked through the paths that end (or don't end) a turn
// ---------------------------------------------------------------------------

describe("the reconciler never idles a live turn, and always idles an ended one", () => {
  const messagesOf = (sessionId: string) =>
    chatStore.getSnapshot().sessions.find((s) => s.id === sessionId)!.messages;

  /** The chat slot's reattach effect, faithfully: keyed on `[sessionId, reattachKey]`, it
   *  runs `reattachOrReconcile` and its cleanup cancels what that started. */
  function mountSlot(sessionId: string) {
    let key = reattachKeyForMessages(messagesOf(sessionId));
    let cleanup = reattachOrReconcile(sessionId);
    const slot = {
      rerender() {
        const next = reattachKeyForMessages(messagesOf(sessionId));
        if (next === key) return;
        key = next;
        cleanup?.();
        cleanup = reattachOrReconcile(sessionId);
      },
      unmount() {
        cleanup?.();
        cleanup = undefined;
      },
    };
    cancels.push(() => slot.unmount());
    return slot;
  }

  function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (reason: unknown) => void;
    const promise = new Promise<T>((res, rej) => {
      resolve = res;
      reject = rej;
    });
    return { promise, resolve, reject };
  }

  /** A session whose server-fired turn is live: its bus preview is still streaming. */
  function seedServerTurn(): { sessionId: string; liveId: string } {
    const session = chatStore.createSession();
    const liveId = liveMessageId(TASK_ID, session.id);
    chatStore.updateMessages(session.id, [
      { id: "u1", role: "user", content: "check the nightly report", status: "done" },
      { id: liveId, role: "assistant", content: "Reading the report…", status: "streaming", taskId: TASK_ID },
    ]);
    chatStore.setSessionStatus(session.id, "streaming");
    return { sessionId: session.id, liveId };
  }

  it("a live reattach keeps the session even after another producer settled its bubble", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockImplementation(() => new Promise<never>(() => {}));
    const cancel = attach(sessionId);
    await settle();
    // The bubble settles on the bus BEFORE the slot's effect gets to cancel the reattach
    // (effects run after the render the settle caused). A reconcile triggered in that gap,
    // by `chat.resumed` itself, must not idle a session whose reattach still runs.
    const cur = messagesOf(sessionId);
    chatStore.updateMessages(
      sessionId,
      cur.map((m) => (m.id === ASSISTANT_ID ? { ...m, content: "final answer", status: "done" as const } : m)),
    );
    expect(reconcileSessionStatus(sessionId)).toBe(false);
    expect(sessionStatus(sessionId)).toBe("streaming");
    cancel(); // the slot's effect catches up: now nothing is live
    expect(sessionStatus(sessionId)).toBe("idle");
  });

  it("the sixth session: opening it with its turn settled while unmounted hands it back", () => {
    // Boot marked it "streaming" (its transcript had a live turn), but only five slots
    // mount, so it never reattached. Its turn then ended: `chat.resumed` settled the preview
    // with no slot to cancel a reattach. Opening it mounts the slot, which finds nothing to
    // reattach. Before, it sat "streaming" (Stop up, Send disabled) for good.
    const { sessionId, liveId } = seedServerTurn();
    chatStore.updateMessages(
      sessionId,
      messagesOf(sessionId).map((m) => (m.id === liveId ? { ...m, content: "Report is clean.", status: "done" as const } : m)),
    );
    expect(sessionStatus(sessionId)).toBe("streaming");

    mountSlot(sessionId);

    expect(sessionStatus(sessionId)).toBe("idle");
    expect(resumeTask).not.toHaveBeenCalled(); // reconciled, not reattached: there was nothing to follow
  });

  it("the sixth session: opening it while its turn still runs reattaches, and keeps it streaming", async () => {
    const { sessionId } = seedServerTurn();
    const stream = deferred<void>();
    resumeTask.mockReturnValue(stream.promise);
    getTask.mockResolvedValue({ state: "completed", text: "Report is clean." });

    mountSlot(sessionId);
    await settle();
    expect(resumeTask).toHaveBeenCalledTimes(1);
    expect(sessionStatus(sessionId)).toBe("streaming");

    stream.resolve(); // the turn ends on the resubscribe stream: GetTask confirms, finalize settles
    await settle();
    expect(sessionStatus(sessionId)).toBe("idle");
  });

  it("a different task's answer landing with no preview leaves the live turn's reattach running, and its end idles", async () => {
    const { sessionId } = seedServerTurn();
    resumeTask.mockImplementation(() => new Promise<never>(() => {})); // the reattach is still waiting
    const slot = mountSlot(sessionId);
    await settle();
    expect(sessionStatus(sessionId)).toBe("streaming");

    // Another turn's `chat.resumed` (a scheduled fire in this chat) has no preview here, so
    // it is appended after the live preview. It is marked out of band, so the reattach key
    // still names the preview and the slot does not cancel that turn's reattach.
    const other = resumedTurnRender({ session_id: sessionId, task_id: "t-other", text: "Backup done.", state: "completed" })!;
    expect(landResumedTurn(other)).toBe(true);
    slot.rerender();
    await settle();
    expect(resumeTask).toHaveBeenCalledTimes(1);
    expect(resumeTask.mock.calls[0]?.[2]?.signal?.aborted).toBe(false);
    expect(sessionStatus(sessionId)).toBe("streaming"); // the preview is still live: never idled

    // The preview's own turn ends: its `chat.resumed` settles the preview, and the session is
    // handed back.
    const own = resumedTurnRender({ session_id: sessionId, task_id: TASK_ID, text: "Report is clean.", state: "completed" })!;
    landResumedTurn(own);
    slot.rerender();
    expect(sessionStatus(sessionId)).toBe("idle");
  });

  it("another task's answer never strands a reattached OPERATOR turn", async () => {
    // Reload mid operator turn: the slot reattaches to a1. An operator turn never gets a
    // `chat.resumed` of its own, so only its reattach can settle it.
    const sessionId = seedStuckSession();
    const stream = deferred<void>();
    resumeTask.mockReturnValue(stream.promise);
    getTask.mockResolvedValue({ state: "completed", text: "Deployed." });
    const slot = mountSlot(sessionId);
    await settle();

    // A scheduled fire's answer lands with no preview. THE BUG: it became the lead row, the
    // key went "", and the slot cancelled a1's reattach. Nothing restarted it, and nothing
    // else would settle a1, so the session stayed "streaming" for good.
    landResumedTurn(resumedTurnRender({ session_id: sessionId, task_id: "t-other", text: "Backup done.", state: "completed" })!);
    slot.rerender();
    await settle();
    expect(reattachKeyForMessages(messagesOf(sessionId))).toBe(`${ASSISTANT_ID}:${TASK_ID}`);
    expect(resumeTask.mock.calls[0]?.[2]?.signal?.aborted).toBe(false);
    expect(sessionStatus(sessionId)).toBe("streaming");

    // a1's own task completes on the resubscribe stream, and the reattach settles it.
    stream.resolve();
    await settle();
    expect(assistantMessage(sessionId)?.status).toBe("done");
    expect(sessionStatus(sessionId)).toBe("idle");
  });

  it("a reattach that settles on its own lets go of the session, so a later reconcile is not blocked", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockResolvedValue(undefined);
    getTask.mockResolvedValue({ state: "completed", text: "done" });
    attach(sessionId); // never cancelled: its run ends by itself, through finalize
    await settle();
    expect(sessionStatus(sessionId)).toBe("idle");
    // Something leaves the session reading "streaming" again with nothing live. A claim the
    // finished run never gave up would make the reconciler treat it as live, for good.
    chatStore.setSessionStatus(sessionId, "streaming");
    expect(reconcileSessionStatus(sessionId)).toBe(true);
    expect(sessionStatus(sessionId)).toBe("idle");
  });

  it("Stop during a reattach, then a new turn: the old reattach unwinding late never idles it", async () => {
    const sessionId = seedStuckSession();
    const stream = deferred<void>();
    resumeTask.mockReturnValue(stream.promise); // ignores the abort, like a slow transport
    const slot = mountSlot(sessionId);
    await settle();
    expect(sessionStatus(sessionId)).toBe("streaming");

    // Stop (ChatSessionSlot.stop): settle every streaming bubble and go idle. The slot's key goes
    // "" and it cancels the reattach.
    chatStore.updateMessages(sessionId, finalizeStoppedMessages(messagesOf(sessionId)));
    chatStore.setSessionStatus(sessionId, "idle");
    slot.rerender();
    expect(sessionStatus(sessionId)).toBe("idle");

    // The operator sends at once (runTurn): a new streaming bubble, a claimed session.
    const endTurn = beginLocalTurn(sessionId);
    chatStore.updateMessages(sessionId, [
      ...messagesOf(sessionId),
      { id: "u2", role: "user", content: "and the changelog", status: "done" },
      { id: "a2", role: "assistant", content: "", status: "streaming" },
    ]);
    chatStore.setSessionStatus(sessionId, "streaming");

    // Only now does the cancelled reattach's transport give up. Its unwind reconciles, and
    // must find the new turn live.
    stream.reject(new Error("aborted"));
    await settle();
    expect(sessionStatus(sessionId)).toBe("streaming");
    expect(getTask).not.toHaveBeenCalled(); // nor did it finalize over the new turn
    endTurn();
  });
});

// ---------------------------------------------------------------------------
// run(): the resubscribe stream closed before the task finished
// ---------------------------------------------------------------------------

it.each(["working", "offline"])("resubscribes after a premature close (%s)", async (state) => {
  vi.useFakeTimers();
  try {
    const sessionId = seedStuckSession();
    resumeTask.mockResolvedValue(undefined);
    if (state === "offline") getTask.mockRejectedValueOnce(new TypeError("Load failed"));
    else getTask.mockResolvedValueOnce({ state: "TASK_STATE_WORKING", text: "partial answer" });
    getTask.mockResolvedValue({ state: "TASK_STATE_COMPLETED", text: "Final answer" });
    attach(sessionId);
    await vi.advanceTimersByTimeAsync(0);
    expect(assistantMessage(sessionId)?.status).toBe("streaming");
    await vi.advanceTimersByTimeAsync(1000);
    expect(resumeTask.mock.calls.map(([id]) => id)).toEqual([TASK_ID, TASK_ID]);
    expect(assistantMessage(sessionId)).toMatchObject({ status: "done", content: "Final answer" });
  } finally {
    vi.useRealTimers();
  }
});

describe("reattach run(): paused states", () => {
  it("applies the first full subscription snapshot exactly once after hydration", async () => {
    const session = chatStore.createSession();
    const messages = messagesFromDurableTurn({
      task_id: TASK_ID,
      state: "TASK_STATE_WORKING",
      last_updated: "2026-08-20T12:00:00Z",
      text: "partial",
      status: { state: "TASK_STATE_WORKING" },
      artifacts: [{ parts: [{ text: "partial" }] }],
      history: [{ role: "ROLE_USER", parts: [{ text: "ship it" }] }],
    });
    const assistant = messages.find((message) => message.role === "assistant")!;
    assistant.reasoning = "checking";
    assistant.components = [{ component: "key-value", props: { version: "1.2.3" } }];
    assistant.toolCalls = [{ id: "call-1", name: "run_command", status: "running" }];
    expect(assistant).toMatchObject({ content: "partial", status: "streaming", durableSnapshotFallback: true });
    chatStore.updateMessages(session.id, messages);
    chatStore.setSessionStatus(session.id, "streaming");
    resumeTask.mockImplementation(async (_taskId, _sessionId, handlers) => {
      handlers?.onTaskSnapshot?.();
      handlers?.onReasoning?.("checking");
      handlers?.onComponent?.({ component: "key-value", props: { version: "1.2.3" } });
      handlers?.onToolCall?.({ id: "call-1", name: "run_command", phase: "start", input: "npm test" });
    });
    getTask.mockResolvedValue({ state: "TASK_STATE_INPUT_REQUIRED", text: "" });

    const cancel = reattachTurn(session.id, assistant.id!, TASK_ID);
    cancels.push(cancel);
    await settle();

    const recovered = chatStore.getSnapshot().sessions
      .find((candidate) => candidate.id === session.id)?.messages
      .find((message) => message.id === assistant.id);
    expect(recovered?.reasoning).toBe("checking");
    expect(recovered?.components).toHaveLength(1);
    expect(recovered?.toolCalls).toHaveLength(1);
    expect(recovered?.durableSnapshotFallback).toBeUndefined();
  });

  it("keeps the durable partial visible when reattach and fallback reads fail", async () => {
    const session = chatStore.createSession();
    const messages = messagesFromDurableTurn({
      task_id: TASK_ID,
      state: "TASK_STATE_WORKING",
      last_updated: "2026-08-20T12:00:00Z",
      text: "durable partial",
      status: { state: "TASK_STATE_WORKING" },
      artifacts: [{ parts: [{ text: "durable partial" }] }],
      history: [{ role: "ROLE_USER", parts: [{ text: "ship it" }] }],
    });
    const assistant = messages.find((message) => message.role === "assistant")!;
    chatStore.updateMessages(session.id, messages);
    resumeTask.mockRejectedValue(new Error("task unavailable"));
    replayTask.mockRejectedValue(new Error("task unavailable"));
    getTask.mockRejectedValue(new Error("task unavailable"));

    const cancel = reattachTurn(session.id, assistant.id!, TASK_ID);
    cancels.push(cancel);
    await settle();

    expect(chatStore.getSnapshot().sessions
      .find((candidate) => candidate.id === session.id)?.messages
      .find((message) => message.id === assistant.id)?.content).toBe("durable partial");
  });

  it("reconciles the same full snapshot exactly once when resume emits then throws", async () => {
    const session = chatStore.createSession();
    const messages = messagesFromDurableTurn({
      task_id: TASK_ID,
      state: "TASK_STATE_WORKING",
      last_updated: "2026-08-20T12:00:00Z",
      text: "partial",
      status: { state: "TASK_STATE_WORKING" },
      artifacts: [{ parts: [{ text: "partial" }] }],
      history: [{ role: "ROLE_USER", parts: [{ text: "ship it" }] }],
    });
    const assistant = messages.find((message) => message.role === "assistant")!;
    chatStore.updateMessages(session.id, messages);
    chatStore.setSessionStatus(session.id, "streaming");
    const emitFullSnapshot = (handlers: Parameters<typeof api.resumeTask>[2]) => {
      handlers?.onTaskSnapshot?.();
      handlers?.onReasoning?.("checking");
      handlers?.onComponent?.({ component: "key-value", props: { version: "1.2.3" } });
      handlers?.onToolCall?.({ id: "call-1", name: "run_command", phase: "start", input: "npm test" });
      handlers?.onText?.("partial", false);
    };
    resumeTask.mockImplementation(async (_taskId, _sessionId, handlers) => {
      emitFullSnapshot(handlers);
      throw new Error("subscription disconnected");
    });
    replayTask.mockImplementation(async (_taskId, _sessionId, handlers) => {
      emitFullSnapshot(handlers);
      return "TASK_STATE_INPUT_REQUIRED";
    });

    const cancel = reattachTurn(session.id, assistant.id!, TASK_ID);
    cancels.push(cancel);
    await settle();

    const recovered = chatStore.getSnapshot().sessions
      .find((candidate) => candidate.id === session.id)?.messages
      .find((message) => message.id === assistant.id);
    expect(recovered?.content).toBe("partial");
    expect(recovered?.reasoning).toBe("checking");
    expect(recovered?.components).toHaveLength(1);
    expect(recovered?.toolCalls).toHaveLength(1);
    expect(recovered?.durableSnapshotFallback).toBeUndefined();
    expect(replayTask).toHaveBeenCalledTimes(1);
  });

  it.each(["TASK_STATE_INPUT_REQUIRED", "input-required", "TASK_STATE_AUTH_REQUIRED", "auth-required"])(
    "goes idle WITHOUT finalizing the message on %s",
    async (state) => {
      const sessionId = seedStuckSession();
      resumeTask.mockResolvedValue(undefined);
      getTask.mockResolvedValue({ state, text: "" });

      attach(sessionId);
      await settle();

      // Session un-busied → HitlForm's busy={status === "streaming"} is false.
      expect(sessionStatus(sessionId)).toBe("idle");
      // finalize() was NOT called: message status and content preserved as-is.
      const msg = assistantMessage(sessionId);
      expect(msg?.status).toBe("streaming");
      expect(msg?.content).toBe("partial answer");
      // Never dropped into the poller for a settled outcome.
      expect(replayTask).not.toHaveBeenCalled();
    },
  );
});

// ---------------------------------------------------------------------------
// run(): the subscription stays OPEN on a paused task (#3930)
// ---------------------------------------------------------------------------
//
// The real server holds `SubscribeToTask` open for an input-required task — spec-correct:
// input-required is interrupted, not terminal, and the stream ends only at a terminal
// state (A2A §3.1.6). These mocks mirror that: the subscription delivers its frames and
// then never resolves until its signal aborts. Waiting for the close held the session
// "streaming" — Stop up, the form's Send/Dismiss disabled — until the operator answered
// the form they could not answer.

/** A subscription the server keeps open: emits `frames`, then settles only on abort. */
function heldOpen(frames: (handlers: NonNullable<Parameters<typeof api.resumeTask>[2]>) => void) {
  return (_taskId: string, _sessionId: string, handlers: Parameters<typeof api.resumeTask>[2] = {}) =>
    new Promise<void>((_resolve, reject) => {
      frames(handlers);
      handlers.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    });
}

describe("reattach run(): a paused task's subscription is held open (#3930)", () => {
  it("settles paused off the INPUT_REQUIRED snapshot without waiting for the stream to close", async () => {
    const sessionId = seedStuckSession();
    let signal: AbortSignal | undefined;
    resumeTask.mockImplementation(
      heldOpen((handlers) => {
        signal = handlers.signal;
        handlers.onTaskSnapshot?.();
        handlers.onText?.("partial answer", false);
        handlers.onInputRequired?.({ kind: "approval", title: "Approve the deploy?" });
        handlers.onTaskState?.("TASK_STATE_INPUT_REQUIRED");
      }),
    );
    const onHitl = vi.fn();

    attach(sessionId, { onHitl });
    await settle();

    // The form is up and ACTIONABLE: the session is idle (HitlForm busy = false)…
    expect(onHitl).toHaveBeenCalledWith(expect.objectContaining({ title: "Approve the deploy?" }));
    expect(sessionStatus(sessionId)).toBe("idle");
    // …without finalizing a turn the server still owns…
    expect(assistantMessage(sessionId)?.status).toBe("streaming");
    expect(assistantMessage(sessionId)?.content).toBe("partial answer");
    expect(getTask).not.toHaveBeenCalled();
    expect(replayTask).not.toHaveBeenCalled();
    // …and the socket the server keeps open for the answer is released.
    expect(signal?.aborted).toBe(true);
  });

  it.each(["input-required", "TASK_STATE_AUTH_REQUIRED"])("settles paused on a %s snapshot", async (state) => {
    const sessionId = seedStuckSession();
    resumeTask.mockImplementation(heldOpen((handlers) => handlers.onTaskState?.(state)));

    attach(sessionId);
    await settle();

    expect(sessionStatus(sessionId)).toBe("idle");
    expect(assistantMessage(sessionId)?.status).toBe("streaming");
  });

  it("settles paused when a running turn PARKS while attached (a live status update)", async () => {
    const sessionId = seedStuckSession();
    let park: () => void = () => {};
    resumeTask.mockImplementation(
      heldOpen((handlers) => {
        handlers.onTaskSnapshot?.();
        handlers.onTaskState?.("TASK_STATE_WORKING");
        park = () => {
          handlers.onInputRequired?.({ question: "Favourite fruit?" });
          handlers.onTaskState?.("TASK_STATE_INPUT_REQUIRED");
        };
      }),
    );
    const onHitl = vi.fn();

    attach(sessionId, { onHitl });
    await settle();
    expect(sessionStatus(sessionId)).toBe("streaming"); // still working: stay attached

    park();
    await settle();
    expect(onHitl).toHaveBeenCalledWith({ question: "Favourite fruit?" });
    expect(sessionStatus(sessionId)).toBe("idle");
    expect(assistantMessage(sessionId)?.status).toBe("streaming");
  });

  it("mutes frames the let-go stream still delivers (the desktop relay cannot be aborted)", async () => {
    const sessionId = seedStuckSession();
    let late: () => void = () => {};
    // The desktop path ignores the abort signal: this subscription NEVER settles.
    resumeTask.mockImplementation((_taskId, _sessionId, handlers = {}) => {
      handlers.onTaskState?.("TASK_STATE_INPUT_REQUIRED");
      late = () => handlers.onText?.("an answer another tab resumed", false);
      return new Promise<void>(() => {});
    });

    attach(sessionId);
    await settle();
    expect(sessionStatus(sessionId)).toBe("idle");

    late();
    expect(assistantMessage(sessionId)?.content).toBe("partial answer");
  });
});

describe("settleAnsweredPause (#3930)", () => {
  it("settles the paused bubble a form answer continues past — no card spinning for good", () => {
    const messages = settleAnsweredPause(
      [
        { id: "u1", role: "user", content: "fruit?", status: "done" },
        {
          id: "a1",
          role: "assistant",
          content: "",
          status: "streaming",
          taskId: "t1",
          durableSnapshotFallback: true,
          toolCalls: [{ id: "ask-1", name: "ask_human", status: "running" }],
        },
      ],
      "a1",
    );
    expect(messages[1]).toMatchObject({ status: "done", toolCalls: [{ name: "ask_human", status: "done" }] });
    expect(messages[1].durableSnapshotFallback).toBeUndefined();
  });

  it("leaves a settled bubble, and every other bubble, alone", () => {
    const done = { id: "a1", role: "assistant" as const, content: "x", status: "error" as const };
    const other = { id: "a2", role: "assistant" as const, content: "", status: "streaming" as const };
    expect(settleAnsweredPause([done, other], "a1")).toEqual([done, other]);
    expect(settleAnsweredPause([done, other], undefined)).toEqual([done, other]);
  });
});

// A parked turn answered ELSEWHERE (bd-nfd6g.17): a decision answered from its card, the API
// or by expiry is resumed by the server on the SAME task, with no browser stream. The bus's
// `turn.resumed` must move the slot's reattach key so the continued turn streams in.
describe("noteParkedTurnResumed (bd-nfd6g.17)", () => {
  function seedParked(): string {
    const session = chatStore.createSession();
    chatStore.updateMessages(session.id, [
      { id: "u1", role: "user", content: "pick a colour", status: "done" },
      {
        id: ASSISTANT_ID,
        role: "assistant",
        content: "",
        status: "streaming",
        taskId: TASK_ID,
        paused: true,
        toolCalls: [{ id: "d-1", name: "request_decision", status: "running", paused: true }],
      },
    ]);
    return session.id;
  }
  const lead = (sessionId: string) =>
    chatStore.getSnapshot().sessions.find((s) => s.id === sessionId)!.messages[1];
  const keyOf = (sessionId: string) =>
    reattachKeyForMessages(chatStore.getSnapshot().sessions.find((s) => s.id === sessionId)!.messages, sessionId);

  it("moves the reattach key and marks the paused bubble running when its task resumes", () => {
    const sessionId = seedParked();
    const before = keyOf(sessionId);
    expect(before).toBe(`${ASSISTANT_ID}:${TASK_ID}`);
    expect(noteParkedTurnResumed(sessionId, TASK_ID)).toBe(true);
    expect(keyOf(sessionId)).not.toBe(before);
    expect(parkedResumeCount(sessionId)).toBe(1);
    expect(lead(sessionId)).toMatchObject({ status: "streaming", paused: undefined });
    expect(lead(sessionId).toolCalls?.[0]).toMatchObject({ status: "running", paused: undefined });
  });

  it("the moved key reattaches: the continued turn is replayed and finalized", async () => {
    const sessionId = seedParked();
    noteParkedTurnResumed(sessionId, TASK_ID);
    // The resumed leg already finished: resubscribe is refused, GetTask has the answer.
    resumeTask.mockRejectedValueOnce(new Error("task is not running"));
    replayTask.mockResolvedValueOnce("completed");
    getTask.mockResolvedValue({ state: "completed", text: "Result: blue", supersededBy: undefined, settledAt: undefined });
    const cancel = reattachOrReconcile(sessionId);
    expect(cancel).toBeTypeOf("function");
    await settle();
    expect(lead(sessionId)).toMatchObject({ status: "done", content: "Result: blue" });
    cancel?.();
  });

  it("ignores a resume for another task, a chat not open here, or a bubble that is not parked", () => {
    const sessionId = seedParked();
    const before = keyOf(sessionId);
    expect(noteParkedTurnResumed(sessionId, "some-other-task")).toBe(false);
    expect(noteParkedTurnResumed("not-open-here", TASK_ID)).toBe(false);
    expect(keyOf(sessionId)).toBe(before);
    expect(lead(sessionId).paused).toBe(true);

    // A turn this window is streaming itself (not parked) is not re-attached under it.
    const live = seedStuckSession();
    const liveKey = keyOf(live);
    expect(noteParkedTurnResumed(live, TASK_ID)).toBe(false);
    expect(keyOf(live)).toBe(liveKey);
  });
});

// ---------------------------------------------------------------------------
// fallbackPoll(): resubscribe rejected, the poller consults the durable task
// ---------------------------------------------------------------------------

it.each(["offline", "working"])("keeps checking a job across a long disconnect (%s)", async (state) => {
  vi.useFakeTimers();
  try {
    const sessionId = seedStuckSession();
    resumeTask.mockRejectedValue(new TypeError("Load failed"));
    if (state === "offline") replayTask.mockRejectedValue(new TypeError("Load failed"));
    else replayTask.mockResolvedValue("TASK_STATE_WORKING");
    getTask.mockRejectedValue(new TypeError("Load failed"));
    attach(sessionId);
    await vi.advanceTimersByTimeAsync(12 * 60_000);
    expect(assistantMessage(sessionId)).toMatchObject({ status: "streaming", content: "partial answer" });
    replayTask.mockResolvedValue("completed");
    getTask.mockResolvedValue({ state: "completed", text: "Recovered" });
    await vi.advanceTimersByTimeAsync(60_000);
    expect(assistantMessage(sessionId)).toMatchObject({ status: "done", content: "Recovered" });
    expect(sessionStatus(sessionId)).toBe("idle");
  } finally {
    vi.useRealTimers();
  }
});

describe("reattach fallbackPoll(): paused and rejected states", () => {
  it("stops polling immediately and goes idle without finalize on input-required", async () => {
    const sessionId = seedStuckSession();
    // Non-cold rejection (the real server's UnsupportedOperationError for a
    // non-running task) → run() breaks straight into fallbackPoll().
    resumeTask.mockRejectedValue(new Error("task is not running (UnsupportedOperationError)"));
    replayTask.mockResolvedValue("TASK_STATE_INPUT_REQUIRED");

    attach(sessionId);
    await settle();

    expect(sessionStatus(sessionId)).toBe("idle");
    expect(assistantMessage(sessionId)?.status).toBe("streaming");
    // One poll is enough once the task pauses.
    expect(replayTask).toHaveBeenCalledTimes(1);
    // The paused branch returns before the finalize branch's GetTask.
    expect(getTask).not.toHaveBeenCalled();
  });

  it("re-renders the pending HITL form through the snapshot replay hooks", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockRejectedValue(new Error("task is not running (UnsupportedOperationError)"));
    replayTask.mockImplementation(async (_taskId, _sessionId, handlers) => {
      handlers?.onInputRequired?.({ kind: "approval", title: "Approve the deploy?" });
      return "TASK_STATE_INPUT_REQUIRED";
    });
    const onHitl = vi.fn();

    attach(sessionId, { onHitl });
    await settle();

    expect(onHitl).toHaveBeenCalledWith(expect.objectContaining({ title: "Approve the deploy?" }));
    expect(sessionStatus(sessionId)).toBe("idle");
  });

  it("treats rejected as TERMINAL and FAILED: finalizes on the first poll as an error (#3957)", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockRejectedValue(new Error("task is not running (UnsupportedOperationError)"));
    replayTask.mockResolvedValue("TASK_STATE_REJECTED");
    getTask.mockResolvedValue({ state: "TASK_STATE_REJECTED", text: "" });

    attach(sessionId);
    await settle();

    expect(replayTask).toHaveBeenCalledTimes(1);
    // Rejected is settled — the bubble must not stay `streaming` — and it is a failure,
    // not a clean "done": the TERMINAL set held `rejected` but the failure check read
    // `/fail|cancel/`, so a rejected turn used to settle as done (#3957).
    expect(assistantMessage(sessionId)?.status).toBe("error");
    expect(sessionStatus(sessionId)).toBe("error");
  });

  it("settles a rejected 0.3 `rejected` state the stream-close path reads as an error too", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockResolvedValue(undefined);
    getTask.mockResolvedValue({ state: "rejected", text: "" });

    attach(sessionId);
    await settle();

    expect(assistantMessage(sessionId)?.status).toBe("error");
    expect(sessionStatus(sessionId)).toBe("error");
  });

  it("stops polling on auth-required like input-required: paused, idle, not finalized", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockRejectedValue(new Error("task is not running (UnsupportedOperationError)"));
    replayTask.mockResolvedValue("TASK_STATE_AUTH_REQUIRED");

    attach(sessionId);
    await settle();

    expect(replayTask).toHaveBeenCalledTimes(1);
    expect(getTask).not.toHaveBeenCalled();
    expect(sessionStatus(sessionId)).toBe("idle");
    expect(assistantMessage(sessionId)?.status).toBe("streaming");
    expect(assistantMessage(sessionId)?.paused).toBe(true);
  });

  for (const state of ["unknown", "TASK_STATE_UNSPECIFIED"]) {
    it(`settles a task whose state is ${state} on the first poll (#3957)`, async () => {
      const sessionId = seedStuckSession();
      resumeTask.mockRejectedValue(new Error("task is not running (UnsupportedOperationError)"));
      replayTask.mockResolvedValue(state);
      getTask.mockResolvedValue({ state, text: "" });

      attach(sessionId);
      await settle();

      // One poll, then settled like a task that is gone: nothing will ever move an
      // indeterminate task on, so the session is not held "streaming" for 10 minutes.
      expect(replayTask).toHaveBeenCalledTimes(1);
      expect(getTask).toHaveBeenCalledTimes(1);
      expect(assistantMessage(sessionId)?.status).toBe("done");
      expect(sessionStatus(sessionId)).toBe("idle");
    });
  }
});

// ---------------------------------------------------------------------------
// Regression guard: terminal turns finalize exactly as before
// ---------------------------------------------------------------------------

describe("reattach: terminal turns are unchanged", () => {
  it("completed → finalize lands the answer, message done, session idle", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockResolvedValue(undefined);
    getTask.mockResolvedValue({ state: "TASK_STATE_COMPLETED", text: "the full answer" });

    attach(sessionId);
    await settle();

    const msg = assistantMessage(sessionId);
    expect(msg?.status).toBe("done");
    expect(msg?.content).toBe("the full answer");
    expect(sessionStatus(sessionId)).toBe("idle");
  });

  it("failed → message error, session error", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockResolvedValue(undefined);
    getTask.mockResolvedValue({ state: "TASK_STATE_FAILED", text: "boom" });

    attach(sessionId);
    await settle();

    expect(assistantMessage(sessionId)?.status).toBe("error");
    expect(sessionStatus(sessionId)).toBe("error");
  });

  it("canceled (via the poller) → a neutral STOPPED message, session idle (#4076)", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockRejectedValue(new Error("task is not running (UnsupportedOperationError)"));
    replayTask.mockResolvedValue("TASK_STATE_CANCELLED");
    getTask.mockResolvedValue({ state: "TASK_STATE_CANCELLED", text: "" });

    attach(sessionId);
    await settle();

    expect(replayTask).toHaveBeenCalledTimes(1);
    // A stop is not a failure: settled, marked stopped — not an error bubble.
    expect(assistantMessage(sessionId)?.status).toBe("done");
    expect(assistantMessage(sessionId)?.stopped).toBe(true);
    expect(sessionStatus(sessionId)).toBe("idle");
  });
});

// ---------------------------------------------------------------------------
// The bug: a COMPLETED multi-part turn (tool calls + trailing prose) must
// replay in FULL on reattach — finalize reconciles ordered `parts`, not just
// the flat `content` a parts-bearing bubble never renders (#3082 sibling).
// ---------------------------------------------------------------------------

describe("reattach: a completed multi-part turn replays its trailing text", () => {
  const ANSWER = "All three files updated — the deploy is ready to ship.";

  it("run() finalize: the resubscribe stream closed after the tool cards; the answer lands as a trailing part", async () => {
    // The turn was still working at reattach, so resubscribe streamed the tool
    // snapshot then closed — but the terminal answer artifact was stranded on the
    // wire (settling race). GetTask carries the authoritative, complete answer.
    const sessionId = seedStuckMultiPartSession();
    resumeTask.mockResolvedValue(undefined);
    getTask.mockResolvedValue({ state: "TASK_STATE_COMPLETED", text: ANSWER });

    attach(sessionId);
    await settle();

    const msg = assistantMessage(sessionId);
    // The transcript is NOT stopped at the last tool card: the trailing prose part exists.
    expect(trailingText(sessionId)).toBe(ANSWER);
    // Tool group is still present and its card flipped running → done.
    expect(msg?.parts?.some((p) => p.kind === "tools")).toBe(true);
    expect(msg?.toolCalls?.[0]?.status).toBe("done");
    // Bubble settled; content mirrors the answer; session freed.
    expect(msg?.status).toBe("done");
    expect(msg?.content).toBe(ANSWER);
    expect(sessionStatus(sessionId)).toBe("idle");
  });

  it("fallbackPoll finalize: resubscribe rejected the terminal task; the snapshot replay + finalize still lands the answer", async () => {
    const sessionId = seedStuckMultiPartSession();
    resumeTask.mockRejectedValue(new Error("task is not running (UnsupportedOperationError)"));
    // The snapshot replay reports COMPLETED (terminal) → the poller finalizes off GetTask.
    replayTask.mockResolvedValue("TASK_STATE_COMPLETED");
    getTask.mockResolvedValue({ state: "TASK_STATE_COMPLETED", text: ANSWER });

    attach(sessionId);
    await settle();

    expect(replayTask).toHaveBeenCalledTimes(1);
    expect(trailingText(sessionId)).toBe(ANSWER);
    expect(assistantMessage(sessionId)?.parts?.some((p) => p.kind === "tools")).toBe(true);
    expect(assistantMessage(sessionId)?.status).toBe("done");
  });

  it("does not double or move a pre-tool preamble: the answer lands after the tools, the preamble stays put", async () => {
    // The client had rendered a preamble text part BEFORE the tools; the canonical
    // answer re-sends it. It must appear exactly once — and, being already on screen, stay
    // where it is (above the tools), with only the unstreamed tail landing after them.
    const preamble = "Deploying now. ";
    // The server opens each model call after a tool with a paragraph break
    // (server/turn_stream.py), so the post-tool answer is NEW text below the tools.
    const full = `${preamble.trim()}\n\n${ANSWER}`;
    const sessionId = seedStuckMultiPartSession(preamble);
    resumeTask.mockResolvedValue(undefined);
    getTask.mockResolvedValue({ state: "TASK_STATE_COMPLETED", text: full });

    attach(sessionId);
    await settle();

    const parts = assistantMessage(sessionId)?.parts ?? [];
    const textParts = parts.filter((p) => p.kind === "text");
    expect(textParts.map((p) => (p.kind === "text" ? p.text : ""))).toEqual([preamble, ANSWER]);
    expect(parts[0]).toEqual({ kind: "text", text: preamble });
    expect(trailingText(sessionId)).toBe(ANSWER);
  });

  it("a preamble cut off mid-paragraph is completed IN PLACE above the tools — never split across them", async () => {
    // Only "Deploying no" streamed before the tool; the canonical text continues the same
    // paragraph. Completing the run above the card beats "…no" above it and "w. …" below.
    const sessionId = seedStuckMultiPartSession("Deploying no");
    resumeTask.mockResolvedValue(undefined);
    getTask.mockResolvedValue({ state: "TASK_STATE_COMPLETED", text: `Deploying now.\n\n${ANSWER}` });

    attach(sessionId);
    await settle();

    const parts = assistantMessage(sessionId)?.parts ?? [];
    expect(parts).toEqual([
      { kind: "text", text: "Deploying now." },
      { kind: "tools", ids: ["c1"] },
      { kind: "text", text: ANSWER },
    ]);
  });

});

// ---------------------------------------------------------------------------
// Regression guard: a PAUSED reattach still must NOT touch the message's parts
// (finalize is never reached), preserving #3082/#3088 HITL behavior.
// ---------------------------------------------------------------------------

describe("reattach: paused states leave the ordered parts untouched", () => {
  it("input-required via the poller: parts are preserved, no trailing answer injected", async () => {
    const sessionId = seedStuckMultiPartSession();
    resumeTask.mockRejectedValue(new Error("task is not running (UnsupportedOperationError)"));
    replayTask.mockResolvedValue("TASK_STATE_INPUT_REQUIRED");

    attach(sessionId);
    await settle();

    // finalize never ran: the tool group is the last part, no answer stamped in.
    const parts = assistantMessage(sessionId)?.parts ?? [];
    expect(parts).toHaveLength(1);
    expect(parts[0]?.kind).toBe("tools");
    expect(assistantMessage(sessionId)?.status).toBe("streaming");
    expect(sessionStatus(sessionId)).toBe("idle");
    expect(getTask).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// #3946: the paused settle marks the BUBBLE paused, not just the session idle
// ---------------------------------------------------------------------------

describe("reattach: a paused settle renders the bubble as waiting (#3946)", () => {
  it("marks the replayed ask_human card and its bubble paused — still streaming, never finalized", async () => {
    const sessionId = seedStuckSession();
    resumeTask.mockImplementation(
      heldOpen((handlers) => {
        handlers.onTaskSnapshot?.();
        handlers.onToolCall?.({ id: "ask-1", name: "ask_human", phase: "start", input: "{}" });
        handlers.onInputRequired?.({ question: "Favourite fruit?" });
        handlers.onTaskState?.("TASK_STATE_INPUT_REQUIRED");
      }),
    );

    attach(sessionId);
    await settle();

    const msg = assistantMessage(sessionId);
    expect(sessionStatus(sessionId)).toBe("idle");
    expect(msg?.status).toBe("streaming");
    expect(msg?.paused).toBe(true);
    expect(msg?.toolCalls?.[0]).toMatchObject({ name: "ask_human", status: "running", paused: true });
  });

  it("the fallback poller's paused branch marks it too", async () => {
    const sessionId = seedStuckMultiPartSession();
    resumeTask.mockRejectedValue(new Error("task is not running (UnsupportedOperationError)"));
    replayTask.mockResolvedValue("TASK_STATE_INPUT_REQUIRED");

    attach(sessionId);
    await settle();

    expect(assistantMessage(sessionId)?.paused).toBe(true);
    expect(assistantMessage(sessionId)?.toolCalls?.[0].paused).toBe(true);
  });

  it("a snapshot of a turn that is WORKING again clears a stale pause", async () => {
    const sessionId = seedStuckSession();
    chatStore.updateMessages(
      sessionId,
      chatStore.getSnapshot().sessions.find((s) => s.id === sessionId)!.messages.map((m) =>
        m.id === ASSISTANT_ID ? { ...m, paused: true } : m,
      ),
    );
    resumeTask.mockImplementation(
      heldOpen((handlers) => {
        handlers.onTaskSnapshot?.();
        handlers.onTaskState?.("TASK_STATE_WORKING");
      }),
    );

    attach(sessionId);
    await settle();

    expect(assistantMessage(sessionId)?.paused).toBeUndefined();
  });
});

// ---------------------------------------------------------------------------
// Reattach MID-TURN keeps stream order: the pre-tool sentence stays the lead
// ---------------------------------------------------------------------------

describe("reattach: a mid-turn snapshot replays text in stream order", () => {
  it("the sentence that streamed before the running tool comes back ABOVE it, not folded into Working…", async () => {
    const SENTENCE = "I am protoAgent, a desktop agent.";
    const sessionId = seedStuckSession();
    resumeTask.mockImplementation(async (_taskId, sid, handlers) => {
      // The REAL snapshot replay (a2aStream replayTaskSnapshot) into reattach's handlers.
      makeA2ADispatcher(sid, handlers ?? {})({
        result: {
          task: {
            id: TASK_ID,
            contextId: sid,
            status: { state: "TASK_STATE_WORKING" },
            artifacts: [{ parts: [{ text: SENTENCE }] }],
            history: [
              { role: "ROLE_USER", parts: [{ text: "deploy the release" }] },
              {
                role: "ROLE_AGENT",
                parts: [{ data: { text: "plan" }, metadata: { mimeType: "application/vnd.protolabs.reasoning-v1+json" } }],
                metadata: { "protoagent/textOffset": 0 },
              },
              {
                role: "ROLE_AGENT",
                metadata: {
                  "https://proto-labs.ai/a2a/ext/tool-call-v1": { toolCallId: "n1", name: "append_note", phase: "started", args: "{}" },
                  "protoagent/textOffset": SENTENCE.length,
                },
              },
            ],
          },
        },
      } as never);
      return new Promise(() => {}); // the stream stays open — the turn is still running
    });

    cancels.push(reattachTurn(sessionId, ASSISTANT_ID, TASK_ID));
    await settle();

    const parts = assistantMessage(sessionId)?.parts ?? [];
    expect(parts).toEqual([
      { kind: "reasoning", text: "plan" },
      { kind: "text", text: SENTENCE },
      { kind: "tools", ids: ["n1"] },
    ]);
    expect(foldPlan(parts, true).leadParts).toEqual([
      { kind: "reasoning", text: "plan" },
      { kind: "text", text: SENTENCE },
    ]);
  });
});

// ---------------------------------------------------------------------------
// footer time: a reattach settles at the task's OWN settle instant (#4154 review)
// ---------------------------------------------------------------------------

describe("reattach footer time matches a reload", () => {
  const HYDRATED_AT = Date.parse("2026-10-11T09:00:00Z"); // when the WORKING turn was hydrated
  const SETTLED_AT = Date.parse("2026-10-11T09:03:21Z"); // the task's status timestamp = last_updated

  function seedHydrated(): string {
    const sessionId = seedStuckSession();
    const cur = chatStore.getSnapshot().sessions.find((s) => s.id === sessionId)!;
    chatStore.updateMessages(
      sessionId,
      cur.messages.map((m) => (m.id === ASSISTANT_ID ? { ...m, createdAt: HYDRATED_AT } : m)),
    );
    return sessionId;
  }

  it("a completed turn stamps the task's settle time, not the hydration-time createdAt", async () => {
    const sessionId = seedHydrated();
    resumeTask.mockResolvedValue(undefined);
    getTask.mockResolvedValue({ state: "completed", text: "done", settledAt: SETTLED_AT });
    attach(sessionId);
    await settle();
    expect(assistantMessage(sessionId)).toMatchObject({ status: "done", createdAt: SETTLED_AT });
  });

  it("a cancelled turn (stopped) stamps the task's settle time too", async () => {
    const sessionId = seedHydrated();
    resumeTask.mockResolvedValue(undefined);
    getTask.mockResolvedValue({ state: "TASK_STATE_CANCELED", text: "", settledAt: SETTLED_AT });
    attach(sessionId);
    await settle();
    expect(assistantMessage(sessionId)).toMatchObject({ status: "done", stopped: true, createdAt: SETTLED_AT });
  });

  it("with no server timestamp it stamps when the reattach saw the end — never the hydration time", async () => {
    const sessionId = seedHydrated();
    resumeTask.mockResolvedValue(undefined);
    getTask.mockResolvedValue({ state: "completed", text: "done" });
    const before = Date.now();
    attach(sessionId);
    await settle();
    expect(assistantMessage(sessionId)!.createdAt).toBeGreaterThanOrEqual(before);
  });
});

describe("reattach preserves each decision pause", () => {
  const messagesOf = (id: string) => chatStore.getSnapshot().sessions.find((s) => s.id === id)!.messages;
  it.each([
    ["working", true], ["completed", true], ["input-required", true], ["working", false],
  ] as const)("rebuilds continuation boundaries through repeated %s snapshots (hydrated=%s)", async (state, restored) => {
    const decision = (id: string) => ({
      role: "ROLE_AGENT",
      parts: [{ data: { kind: "decision", decision_id: id, question: "Ship?" }, metadata: { mimeType: "application/vnd.protolabs.hitl-v1+json" } }],
    });
    const history = [
      { role: "ROLE_USER", parts: [{ text: "Release" }] },
      ...(restored ? [{ role: "ROLE_AGENT", parts: [], metadata: { "https://proto-labs.ai/a2a/ext/tool-call-v1": { toolCallId: "decision-tool", name: "request_decision", phase: "started", args: "{}" } } }] : []),
      decision("decision-A"), decision("decision-A"),
      { role: "ROLE_USER", parts: [{ text: "Ship" }], metadata: { hitl_resume: true } },
      decision("decision-B"), decision("decision-B"),
    ];
    const turn = {
      task_id: TASK_ID, state, last_updated: "2026-08-20T12:00:00Z", text: "answer",
      status: { state }, history, artifacts: [{ parts: [{ text: "answer" }] }],
    };
    const hydrated = messagesFromDurableTurn(turn);
    const session = chatStore.createSession();
    const anchor = hydrated[hydrated.length - 1].id!;
    chatStore.updateMessages(session.id, restored ? hydrated : [hydrated[0], {
      id: anchor, role: "assistant", content: "", status: "streaming", taskId: TASK_ID,
    }]);
    const shape = (messages: typeof hydrated) => messages.map((m) => ({
      role: m.role, content: m.content, decisionId: m.decisionId,
      tools: m.toolCalls?.map((c) => ({ id: c.id, status: c.status })),
    }));
    const snapshots: ReturnType<typeof shape>[] = [];
    resumeTask.mockImplementation(async (_taskId, _sessionId, handlers) => {
      const dispatch = makeA2ADispatcher(session.id, handlers!);
      for (let i = 0; i < 2; i += 1) {
        dispatch({ result: { task: { id: TASK_ID, ...turn } } });
        snapshots.push(shape(messagesOf(session.id)));
      }
    });
    getTask.mockResolvedValue({ state, text: "answer" });
    const cancel = reattachTurn(session.id, anchor, TASK_ID);
    await settle();
    expect(snapshots).toEqual([shape(hydrated), shape(hydrated)]);
    expect(shape(messagesOf(session.id))).toEqual(shape(hydrated));
    expect(messagesOf(session.id).filter((m) => m.decisionId).map((m) => m.decisionId)).toEqual(["decision-A", "decision-B"]);
    expect(messagesOf(session.id).filter((m) => m.role === "user").map((m) => m.content)).toEqual(["Release", "Ship"]);
    cancel();
  });
});

describe("decision replay after a local visible answer", () => {
  it.each([
    ["decision", "plain"], ["form", "plain"],
    ["form", "display"], ["form", "stored-text"],
  ] as const)("rebuilds %s (%s) then decision B without duplicating local answers or leaking B", async (kind, wire) => {
    const formResponse = { title: "Release", groups: [{ fields: [{ label: "Action", value: "Ship" }] }] };
    const rawAnswer = JSON.stringify({ action: "Ship" });
    const display = formResponseText(formResponse);
    const content = wire === "plain" ? "Ship" : rawAnswer;
    const durableAnswer = wire === "plain" ? "Ship" : display;
    const pause = (payload: object) => ({
      role: "ROLE_AGENT",
      parts: [{ data: payload, metadata: { mimeType: "application/vnd.protolabs.hitl-v1+json" } }],
    });
    const turn = {
      task_id: TASK_ID, state: "completed", last_updated: "2026-08-20T12:00:00Z", text: "",
      status: { state: "completed" }, artifacts: [],
      history: [
        { role: "ROLE_USER", parts: [{ text: "Release" }] },
        pause({ kind, question: "Ship?", ...(kind === "decision" ? { decision_id: "decision-A" } : {}) }),
        { role: "ROLE_USER", parts: [{ text: wire === "display" ? rawAnswer : durableAnswer }],
          metadata: { hitl_resume: true, ...(wire === "display" ? { display } : {}) } },
        pause({ kind: "decision", decision_id: "decision-B", question: "Deploy?" }),
      ],
    };
    const session = chatStore.createSession();
    // runTurn settles the pause and appends a random answer/new assistant id.
    const answer = { id: "local-answer", role: "user" as const, content, status: "done" as const, formResponse };
    chatStore.updateMessages(session.id, [
      { id: "older", role: "assistant", content: "Earlier task", taskId: "unrelated", decisionId: "older-id" },
      { id: "prompt", role: "user", content: "Release" },
      { id: "local-pause", role: "assistant", content: "", taskId: TASK_ID,
        ...(kind === "decision" ? { decisionId: "decision-A" } : {}) },
      answer,
      { id: ASSISTANT_ID, role: "assistant", content: "", status: "streaming", taskId: TASK_ID, decisionId: "decision-B" },
    ]);
    const shape = (messages: ReturnType<typeof messagesFromDurableTurn>) => messages.map((m) =>
      [m.role, m.content, m.decisionId]);
    const expected = shape(messagesFromDurableTurn(turn)).map((row) =>
      row[0] === "user" && row[1] === durableAnswer ? [row[0], content, row[2]] : row);
    const snapshots: ReturnType<typeof shape>[] = [];
    resumeTask.mockImplementation(async (_taskId, _sessionId, handlers) => {
      const dispatch = makeA2ADispatcher(session.id, handlers!);
      for (let i = 0; i < 2; i += 1) {
        dispatch({ result: { task: { id: TASK_ID, ...turn } } });
        snapshots.push(shape(chatStore.getSnapshot().sessions.find((s) => s.id === session.id)!.messages.slice(1)));
      }
    });
    getTask.mockResolvedValue({ state: "completed", text: "" });
    const cancel = reattachTurn(session.id, ASSISTANT_ID, TASK_ID);
    await settle();
    const messages = chatStore.getSnapshot().sessions.find((s) => s.id === session.id)!.messages;
    expect(snapshots).toEqual([expected, expected]);
    expect(shape(messages.slice(1))).toEqual(expected);
    expect(messages.find((m) => m.id === answer.id)).toEqual({ ...answer, taskId: TASK_ID });
    expect(messages.filter((m) => m.role === "user").map((m) => m.content)).toEqual(["Release", content]);
    expect(messages[0]).toMatchObject({ id: "older", content: "Earlier task", decisionId: "older-id" });
    expect(messages.filter((m) => m.decisionId === "decision-B")).toHaveLength(1);
    cancel();
  });
});

// ---------------------------------------------------------------------------
// a turn another live tab is streaming (#5514)
// ---------------------------------------------------------------------------
//
// A second tab sees the first's turn as "streaming with a task id, no local stream". While
// the first holds the owner marker it must not resubscribe and replace the finished reply.
describe("reattachOrReconcile and a turn another tab owns", () => {
  function otherTabOwns(sessionId: string, at = Date.now()) {
    writeKey("local", turnOwnerKey(sessionId, TASK_ID), JSON.stringify({ tab: "the-other-tab", at }));
  }
  /** The owning tab's stream ended: its marker is removed, and this tab hears of it. */
  function otherTabReleases(sessionId: string) {
    const key = turnOwnerKey(sessionId, TASK_ID);
    removeKey("local", key);
    window.dispatchEvent(new StorageEvent("storage", { key, newValue: null }));
  }
  function start(sessionId: string) {
    const cancel = reattachOrReconcile(sessionId);
    if (cancel) cancels.push(cancel);
    return cancel;
  }

  let sessionId = "";
  beforeEach(() => {
    sessionId = seedStuckSession();
    resumeTask.mockResolvedValue(undefined);
    getTask.mockResolvedValue({ state: "completed", text: "the whole answer" });
  });
  afterEach(() => {
    vi.useRealTimers();
    removeKey("local", turnOwnerKey(sessionId, TASK_ID));
  });

  it.each<[string, (id: string) => void]>([
    ["no marker (unchanged)", () => {}],
    ["this tab's own marker", (id) => void cancels.push(claimTurn(id, TASK_ID))],
    ["a marker already stale at mount", (id) => otherTabOwns(id, Date.now() - TURN_OWNER_STALE_MS)],
  ])("reattaches at once with %s", async (_name, arrange) => {
    arrange(sessionId);
    start(sessionId);
    await settle();
    expect(resumeTask).toHaveBeenCalledTimes(1);
    expect(resumeTask.mock.calls[0].slice(0, 2)).toEqual([TASK_ID, sessionId]);
    expect(assistantMessage(sessionId)).toMatchObject({ status: "done", content: "the whole answer" });
    expect(sessionStatus(sessionId)).toBe("idle");
  });

  it("does not reattach while another live tab owns the task, and leaves the turn as it is", async () => {
    otherTabOwns(sessionId);
    const cancel = start(sessionId);
    await settle();
    expect(cancel).toBeTypeOf("function");
    expect(resumeTask).not.toHaveBeenCalled();
    expect(replayTask).not.toHaveBeenCalled();
    expect(getTask).not.toHaveBeenCalled();
    // The other tab's turn is still running: nothing here settles or unlocks it.
    expect(assistantMessage(sessionId)).toMatchObject({ status: "streaming", content: "partial answer" });
    expect(sessionStatus(sessionId)).toBe("streaming");
  });

  it("reattaches once the owner releases its marker", async () => {
    otherTabOwns(sessionId);
    start(sessionId);
    await settle();
    expect(resumeTask).not.toHaveBeenCalled();
    otherTabReleases(sessionId);
    await settle();
    expect(resumeTask).toHaveBeenCalledTimes(1);
    expect(assistantMessage(sessionId)).toMatchObject({ status: "done", content: "the whole answer" });
    expect(sessionStatus(sessionId)).toBe("idle");
  });

  it("reattaches once the owner's heartbeat goes stale", async () => {
    // Only the interval and the clock are faked: settle() still drains on real timeouts.
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"] });
    otherTabOwns(sessionId);
    start(sessionId);
    await settle();
    expect(resumeTask).not.toHaveBeenCalled();
    vi.advanceTimersByTime(TURN_OWNER_STALE_MS); // the owner died: no renewal, no release
    await settle();
    expect(resumeTask).toHaveBeenCalledTimes(1);
    expect(assistantMessage(sessionId)).toMatchObject({ status: "done", content: "the whole answer" });
  });

  it("does not reattach after release when the owner's finished reply already landed here", async () => {
    otherTabOwns(sessionId);
    start(sessionId);
    // The owner's saved transcript reached this tab (chat-store's cross-tab merge) first.
    chatStore.updateMessages(sessionId, [
      { id: "u1", role: "user", content: "deploy the release", status: "done" },
      { id: ASSISTANT_ID, role: "assistant", content: "the owner's reply", status: "done", taskId: TASK_ID },
    ]);
    otherTabReleases(sessionId);
    await settle();
    expect(resumeTask).not.toHaveBeenCalled();
    expect(assistantMessage(sessionId)).toMatchObject({ status: "done", content: "the owner's reply" });
    expect(sessionStatus(sessionId)).toBe("idle"); // reconciled: nothing is streaming here
  });

  it("adopts the owner's saved finished reply on release, though this tab still reads the turn streaming", async () => {
    otherTabOwns(sessionId);
    start(sessionId);
    await settle();
    // The owner saved its finished reply. This tab, marked streaming while it waits, refuses
    // it in an ordinary cross-tab merge; the catch-up on release must take it (#5514).
    const saved = JSON.parse(window.localStorage.getItem("protoagent.chat.sessions")!);
    const mine = saved.sessions.find((s: { id: string }) => s.id === sessionId);
    mine.updatedAt = Date.now() + 1_000;
    mine.messages = [
      { id: "u1", role: "user", content: "deploy the release", status: "done" },
      { id: ASSISTANT_ID, role: "assistant", content: "the owner's saved reply", status: "done", taskId: TASK_ID },
    ];
    window.localStorage.setItem("protoagent.chat.sessions", JSON.stringify(saved));
    expect(sessionStatus(sessionId)).toBe("streaming");
    otherTabReleases(sessionId);
    await settle();
    expect(resumeTask).not.toHaveBeenCalled();
    expect(getTask).not.toHaveBeenCalled();
    expect(assistantMessage(sessionId)).toMatchObject({ status: "done", content: "the owner's saved reply" });
    expect(sessionStatus(sessionId)).toBe("idle");
  });

  it("cancelling while it waits means a later release reattaches nothing", async () => {
    otherTabOwns(sessionId);
    const cancel = start(sessionId)!;
    cancel();
    otherTabReleases(sessionId);
    await settle();
    expect(resumeTask).not.toHaveBeenCalled();
  });

  it("cancelling after the wait ended cancels the reattach it started", async () => {
    otherTabOwns(sessionId);
    let finish: () => void = () => {};
    resumeTask.mockImplementation(() => new Promise<void>((resolve) => { finish = resolve; }));
    const cancel = start(sessionId)!;
    otherTabReleases(sessionId);
    await settle();
    expect(resumeTask).toHaveBeenCalledTimes(1);
    cancel();
    finish();
    await settle();
    // The cancelled reattach must not settle the bubble.
    expect(assistantMessage(sessionId)).toMatchObject({ status: "streaming", content: "partial answer" });
  });
});
