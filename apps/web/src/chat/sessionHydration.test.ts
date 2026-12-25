// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api, type DurableChatSession, type DurableChatTurn } from "../lib/api";
import {
  chatStore,
  DEFAULT_SESSION_TITLE,
  mergeHydratedSessions,
  needsDurableHydration,
  type ChatSession,
} from "./chat-store";
import type { ChatMessage } from "../lib/types";
import {
  HYDRATION_CONCURRENCY,
  SESSION_INDEX_LIMIT,
  SESSION_PARKED_LIMIT,
  SESSION_TURN_LIMIT,
  hasStaleStreamingTurn,
  hydrateDurableChatSessions,
  placeHomeEntries,
  isBehindServer,
  localTurnIds,
  messagesFromDurableTurn,
  parseServerInstant,
  RESTART_INTERRUPTED_TEXT,
  pinParkedSessions,
  reconcileServerTurns,
  sessionFromDurableTurns,
} from "./sessionHydration";
import { MAX_SESSIONS } from "./chat-store";
import { MAX_THUMB_LENGTH } from "./imageThumbnails";
import { applyText, applyToolEvent } from "./turnReducers";
import {
  labelForOrigin,
  noteTurnStarted,
  resetServerTurns,
  serverTurnLabel,
} from "./server-turn-store";
import { foldPlan, textRuns } from "./parts";
import { normaliseMediaText, utf16Fnv1a } from "../lib/api/a2aStream";
import { applyCanonicalTurnText } from "./turnText";
import { sentTimestamp } from "./ChatMessageView";

const TOOL = "https://proto-labs.ai/a2a/ext/tool-call-v1";
const COST = "https://proto-labs.ai/a2a/ext/cost-v1";
const REASONING = "application/vnd.protolabs.reasoning-v1+json";
const COMPONENT = "application/vnd.protolabs.component-v1+json";
const CONTEXT = "application/vnd.protolabs.context-v1+json";
const STEER = "application/vnd.protolabs.steer-consumed-v1+json";

function turn(overrides: Partial<DurableChatTurn> = {}): DurableChatTurn {
  return {
    task_id: "task-1",
    state: "TASK_STATE_COMPLETED",
    last_updated: "2026-08-20T12:00:00Z",
    text: "answer",
    status: { state: "TASK_STATE_COMPLETED" },
    artifacts: [{ parts: [{ text: "answer" }] }],
    history: [{ role: "ROLE_USER", parts: [{ text: "How do I ship this?" }] }],
    ...overrides,
  };
}

function summary(id = "chat-server"): DurableChatSession {
  return { session_id: id, last_updated: "2026-08-20T12:00:00Z", turn_count: 1 };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

beforeEach(() => { vi.spyOn(api, "homeEntries").mockRejectedValue(new Error("Home disabled")); });
afterEach(() => vi.restoreAllMocks());

describe("server timestamps are UTC, zoned or not (#4145)", () => {
  // 23:11 on Oct 9 at UTC-7 (PDT) is 06:11 UTC on Oct 10. Read as LOCAL time, the zoneless
  // spelling an older server sent showed that chat at "6:11 AM".
  const INSTANT = Date.UTC(2026, 9, 10, 6, 11, 4);
  const SPELLINGS = ["2026-10-10T06:11:04", "2026-10-10T06:11:04Z", "2026-10-10T06:11:04+00:00", "2026-10-10 06:11:04"];
  // A fixed operator zone (Node re-reads TZ when it changes), restored after each case.
  afterEach(() => vi.unstubAllEnvs());

  it("parses a zoneless and a zoned timestamp as the same instant", () => {
    vi.stubEnv("TZ", "America/Los_Angeles");
    for (const value of SPELLINGS) expect(parseServerInstant(value)).toBe(INSTANT);
    expect(parseServerInstant("2026-10-10T08:11:04+02:00")).toBe(INSTANT); // an explicit zone is kept
    expect(parseServerInstant(null)).toBeNaN();
    expect(parseServerInstant("not a date")).toBeNaN();
  });

  it("renders a hydrated answer and session in the operator's local zone, for either spelling", () => {
    vi.stubEnv("TZ", "America/Los_Angeles");
    for (const value of ["2026-10-10T06:11:04", "2026-10-10T06:11:04+00:00"]) {
      const answer = messagesFromDurableTurn(turn({ last_updated: value })).find((m) => m.role === "assistant");
      expect(answer?.createdAt).toBe(INSTANT);
      const local = new Date(answer!.createdAt!);
      expect([local.getDate(), local.getHours(), local.getMinutes()]).toEqual([9, 23, 11]);
      expect(sentTimestamp(answer!.createdAt)?.label).toMatch(/11:11/);

      const session = sessionFromDurableTurns({ ...summary(), last_updated: value }, [turn({ last_updated: value })]);
      expect([session?.createdAt, session?.updatedAt]).toEqual([INSTANT, INSTANT]);
    }
  });
});

describe("durable turn sent times (the chat footer's sent-time widget reads createdAt)", () => {
  const LANDED = Date.parse("2026-08-20T12:00:00Z");

  it("gives a finished turn's answer the time it landed, and the prompt no borrowed time", () => {
    const [user, assistant] = messagesFromDurableTurn(turn());
    expect(user.role).toBe("user");
    // The store never recorded when the prompt was sent — only when the turn last changed.
    expect(user.createdAt).toBeUndefined();
    expect(assistant).toMatchObject({ role: "assistant", status: "done", createdAt: LANDED });
  });

  it("keeps a steered turn's interjection and frozen half untimed; only the answer is timed", () => {
    const messages = messagesFromDurableTurn(
      turn({
        history: [
          { role: "ROLE_USER", parts: [{ text: "Start" }] },
          { role: "ROLE_AGENT", metadata: { [TOOL]: { toolCallId: "c1", name: "a", phase: "completed", result: "ok" } } },
          { role: "ROLE_AGENT", parts: [{ data: { items: [{ id: "s1", text: "aside" }] }, metadata: { mimeType: STEER } }] },
        ],
      }),
    );
    expect(messages.map((m) => [m.role, m.createdAt])).toEqual([
      ["user", undefined],
      ["assistant", undefined], // the half frozen at the interjection — sent earlier, time unknown
      ["user", undefined],
      ["assistant", LANDED],
    ]);
  });

  it("never fabricates a message time when the store has none — but the session still sorts", () => {
    const untimed = turn({ last_updated: null });
    expect(messagesFromDurableTurn(untimed).map((m) => m.createdAt)).toEqual([undefined, undefined]);
    const session = sessionFromDurableTurns({ ...summary(), last_updated: null }, [untimed]);
    expect(typeof session?.createdAt).toBe("number"); // session ordering keeps its fallback
  });

  it("leaves an unfinished turn's streaming bubble untimed", () => {
    const messages = messagesFromDurableTurn(turn({ state: "TASK_STATE_WORKING", status: { state: "TASK_STATE_WORKING" } }));
    const last = messages[messages.length - 1];
    expect(last).toMatchObject({ role: "assistant", status: "streaming" });
    expect(last.createdAt).toBeUndefined();
  });
});

describe("durable turn conversion", () => {
  it("splits a turn at the HITL answer that continued it on the same task (#3930)", () => {
    // A form answer continues its parked task (A2A §3.4.3), so ONE durable task holds the
    // question, the operator's answer, and the work after it. The rebuild draws the answer
    // where it was sent — not dropped, not merged into the opening prompt.
    const messages = messagesFromDurableTurn(
      turn({
        text: "You like banana.",
        artifacts: [{ parts: [{ text: "You like banana." }] }],
        history: [
          { role: "ROLE_USER", parts: [{ text: "Ask me my favourite fruit" }] },
          {
            role: "ROLE_AGENT",
            parts: [],
            metadata: { [TOOL]: { toolCallId: "ask-1", name: "ask_human", phase: "started", args: "" } },
          },
          { role: "ROLE_AGENT", parts: [{ text: "Favourite fruit?" }] },
          { role: "ROLE_USER", parts: [{ text: "banana" }], metadata: { hitl_resume: true } },
          {
            role: "ROLE_AGENT",
            parts: [],
            metadata: { [TOOL]: { toolCallId: "ask-1", name: "ask_human", phase: "completed", result: "banana" } },
          },
        ],
      }),
    );
    expect(messages.map((m) => [m.role, m.content])).toEqual([
      ["user", "Ask me my favourite fruit"],
      ["assistant", ""],
      ["user", "banana"],
      ["assistant", "You like banana."],
    ]);
    expect(messages[1]).toMatchObject({ status: "done", splitOf: "durable-task-1-assistant" });
    expect(messages[1].toolCalls?.[0]).toMatchObject({ name: "ask_human", status: "done" });
    expect(messages[3]).toMatchObject({ id: "durable-task-1-assistant", status: "done" });
  });

  it("a hidden continuation (an approval, a dismissal, a superseded-task settle) splits nothing", () => {
    const messages = messagesFromDurableTurn(
      turn({
        history: [
          { role: "ROLE_USER", parts: [{ text: "deploy it" }] },
          { role: "ROLE_USER", parts: [{ text: "approved" }], metadata: { hidden: true, hitl_resume: true } },
        ],
      }),
    );
    expect(messages.map((m) => [m.role, m.content])).toEqual([
      ["user", "deploy it"],
      ["assistant", "answer"],
    ]);
  });

  it("rebuilds the user bubble and drives assistant text/tools through shared reducers", () => {
    const messages = messagesFromDurableTurn(
      turn({
        history: [
          { role: "ROLE_USER", parts: [{ text: "How do I ship this?" }] },
          {
            role: "ROLE_AGENT",
            parts: [],
            metadata: { [TOOL]: { toolCallId: "call-1", name: "run_command", phase: "started", args: "npm test" } },
          },
          {
            role: "ROLE_AGENT",
            parts: [],
            metadata: { [TOOL]: { toolCallId: "call-1", name: "run_command", phase: "completed", result: "ok" } },
          },
        ],
      }),
    );
    expect(messages[0]).toMatchObject({ role: "user", content: "How do I ship this?", status: "done" });
    expect(messages[1]).toMatchObject({
      role: "assistant",
      content: "answer",
      status: "done",
      taskId: "task-1",
      toolCalls: [{ id: "call-1", name: "run_command", input: "npm test", output: "ok", status: "done" }],
    });
  });

  it("replays reasoning, components, cost, and context through the shared snapshot path", () => {
    const messages = messagesFromDurableTurn(
      turn({
        // `text` is the server's join of the artifact text parts
        // (operator_api/chat_routes.py `_text`), so it MUST match them: leaving the
        // fixture's default "answer" against a "ready" artifact described a response
        // the server cannot produce, and #3340's reconciliation reasonably trusts
        // `text` over the replay.
        text: "ready",
        history: [
          { role: "ROLE_USER", parts: [{ text: "Show the release" }] },
          { role: "ROLE_AGENT", parts: [{ data: { text: "checking" }, metadata: { mimeType: REASONING } }] },
          {
            role: "ROLE_AGENT",
            parts: [{ data: { component: "key-value", props: { version: "1.2.3" } }, metadata: { mimeType: COMPONENT } }],
          },
        ],
        artifacts: [{
          parts: [
            { text: "ready" },
            { data: { contextTokens: 1200, maxTokens: 8000 }, metadata: { mimeType: CONTEXT } },
          ],
          metadata: {
            [COST]: { usage: { input_tokens: 100, output_tokens: 20 }, costUsd: 0.012, durationMs: 450 },
          },
        }],
      }),
    );
    expect(messages[1]).toMatchObject({
      content: "ready",
      reasoning: "checking",
      components: [{ component: "key-value", props: { version: "1.2.3" } }],
      usage: { inputTokens: 100, outputTokens: 20, totalTokens: 120, costUsd: 0.012, durationMs: 450 },
      contextWindow: { contextTokens: 1200, maxTokens: 8000 },
    });
  });

  it("keeps the rehydrated reply below the tool cards when the replay surfaces no answer text (#3340)", () => {
    // A completed turn the operator switched away from and returned to: the tool
    // frames live in `history`, and the durable store's joined answer is in `text`,
    // but the answer artifact part is not one the snapshot replay reads as text
    // (the console's `textFromParts` is stricter than the server's join, which
    // ignores `kind`). Before #3340 the bubble rehydrated with the tool cards but
    // NO reply — ChatMessageView draws a parts-bearing bubble from its ordered
    // parts and never falls back to `content`, so the answer vanished on return.
    const messages = messagesFromDurableTurn(
      turn({
        text: "Shipped — the release is live.",
        artifacts: [{ parts: [{ kind: "data", text: "Shipped — the release is live.", data: { ok: true } }] }],
        history: [
          { role: "ROLE_USER", parts: [{ text: "Ship the release" }] },
          {
            role: "ROLE_AGENT",
            parts: [],
            metadata: { [TOOL]: { toolCallId: "call-1", name: "run_command", phase: "started", args: "make release" } },
          },
          {
            role: "ROLE_AGENT",
            parts: [],
            metadata: { [TOOL]: { toolCallId: "call-1", name: "run_command", phase: "completed", result: "done" } },
          },
        ],
      }),
    );
    const assistant = messages[messages.length - 1];
    expect(assistant).toMatchObject({
      role: "assistant",
      status: "done",
      content: "Shipped — the release is live.",
      toolCalls: [{ id: "call-1", name: "run_command", status: "done" }],
    });
    // The reply must be an ORDERED trailing text run AFTER the tool group — a bubble
    // that keeps only the tool cards is exactly the regression.
    const parts = assistant.parts ?? [];
    expect(parts.some((part) => part.kind === "tools")).toBe(true);
    expect(parts[parts.length - 1]).toMatchObject({ kind: "text", text: "Shipped — the release is live." });
  });

  it("recovers the reply prose while preserving component/table output on rehydrate (#3340)", () => {
    // r2: the persisted turn rendered a component (table/timeline/key-value) AND
    // trailing prose. The component must survive the switch/return, and the prose
    // must land as the trailing answer run below it — not be dropped with `content`.
    const messages = messagesFromDurableTurn(
      turn({
        text: "Here is the latest release.",
        artifacts: [{ parts: [{ kind: "data", text: "Here is the latest release.", data: {} }] }],
        history: [
          { role: "ROLE_USER", parts: [{ text: "show the release" }] },
          {
            role: "ROLE_AGENT",
            parts: [{ data: { component: "key-value", props: { version: "1.2.3" } }, metadata: { mimeType: COMPONENT } }],
          },
        ],
      }),
    );
    const assistant = messages[messages.length - 1];
    expect(assistant.content).toBe("Here is the latest release.");
    expect(assistant.components).toEqual([{ component: "key-value", props: { version: "1.2.3" } }]);
    const parts = assistant.parts ?? [];
    expect(parts.some((part) => part.kind === "component")).toBe(true);
    expect(parts[parts.length - 1]).toMatchObject({ kind: "text", text: "Here is the latest release." });
  });

  it("keeps a nonterminal assistant reattachable", () => {
    const messages = messagesFromDurableTurn(
      turn({ state: "TASK_STATE_WORKING", status: { state: "TASK_STATE_WORKING" } }),
    );
    expect(messages[messages.length - 1]).toMatchObject({
      role: "assistant",
      content: "answer",
      status: "streaming",
      taskId: "task-1",
      durableSnapshotFallback: true,
    });
  });

  it("derives a fixed-id session and title from the first durable prompt", () => {
    const session = sessionFromDurableTurns(summary(), [turn()]);
    expect(session).toMatchObject({ id: "chat-server", title: "How do I ship this?" });
    expect(session?.messages).toHaveLength(2);
  });

  it("falls back to the default title when a server turn has no visible user text", () => {
    const session = sessionFromDurableTurns(summary(), [turn({ history: [] })]);
    expect(session?.title).toBe(DEFAULT_SESSION_TITLE);
  });

  it("rebuilds a turn stored before the server kept prompts — answer and interjection, no prompt", () => {
    // The exact row shape the v0.164.0 hub returned (QA 2026-09-11): agent frames only —
    // tool-call metadata on part-less messages and a steer marker — and no ROLE_USER.
    // Those rows age out with the task store's retention; until then they must still
    // render the answer, its tool cards and the interjection the agent read.
    const legacy = turn({
      text: "The workspace root contained two entries.",
      artifacts: [{ parts: [{ text: "The workspace root contained two entries." }] }],
      history: [
        {
          role: "ROLE_AGENT",
          metadata: { [TOOL]: { toolCallId: "call-1", name: "list_dir", phase: "started", args: "" } },
        },
        {
          role: "ROLE_AGENT",
          metadata: { [TOOL]: { toolCallId: "call-1", name: "list_dir", phase: "completed", result: "AGENTS.md" } },
        },
        {
          role: "ROLE_AGENT",
          parts: [{ data: { items: [{ id: "msg-1", text: "Also count them." }] }, metadata: { mimeType: STEER } }],
        },
      ],
    });
    const session = sessionFromDurableTurns(summary(), [legacy]);
    expect(session?.messages.map((message) => [message.role, message.content])).toEqual([
      ["assistant", ""],
      ["user", "Also count them."],
      ["assistant", "The workspace root contained two entries."],
    ]);
    expect(session?.messages[0]).toMatchObject({
      status: "done",
      toolCalls: [{ id: "call-1", name: "list_dir", status: "done" }],
    });
    // No prompt survives in such a row, so the tab is named after what does.
    expect(session?.title).toBe("Also count them.");
  });

  it("rebuilds a mid-turn interjection as a user message where the agent read it", () => {
    // A steered turn: the agent worked, the operator interjected, the agent read it and
    // carried on. #3446 settles that into the LIVE transcript as a user bubble at the
    // split; a rebuilt transcript has to agree, or the interjection vanishes on a new
    // device. The flattened answer lands on the trailing bubble — the durable artifacts
    // cannot say how much of the prose came before the interjection.
    const steered = turn({
      task_id: "task-steered",
      text: "Two entries, and the time is noon.",
      artifacts: [{ parts: [{ text: "Two entries, and the time is noon." }] }],
      history: [
        { role: "ROLE_USER", parts: [{ text: "List the workspace" }] },
        {
          role: "ROLE_AGENT",
          metadata: { [TOOL]: { toolCallId: "call-1", name: "list_dir", phase: "completed", result: "AGENTS.md" } },
        },
        {
          role: "ROLE_AGENT",
          parts: [{ data: { items: [{ id: "msg-steer-1", text: "Also tell me the time." }] }, metadata: { mimeType: STEER } }],
        },
        {
          role: "ROLE_AGENT",
          metadata: { [TOOL]: { toolCallId: "call-2", name: "current_time", phase: "completed", result: "12:00" } },
        },
      ],
    });
    const messages = messagesFromDurableTurn(steered);
    expect(messages.map((message) => [message.id, message.role, message.content])).toEqual([
      ["durable-task-steered-user", "user", "List the workspace"],
      ["durable-task-steered-assistant-0", "assistant", ""],
      ["msg-steer-1", "user", "Also tell me the time."], // the steer's own id — a later live settle is a no-op
      ["durable-task-steered-assistant", "assistant", "Two entries, and the time is noon."],
    ]);
    // The halves are one turn: the frozen one names the trailing bubble (turnText.ts).
    expect(messages[1]).toMatchObject({ splitOf: "durable-task-steered-assistant", status: "done" });
    // Work done before the interjection stays above it; work after it, below.
    expect(messages[1].toolCalls?.map((call) => call.id)).toEqual(["call-1"]);
    expect(messages[3].toolCalls?.map((call) => call.id)).toEqual(["call-2"]);
  });

  it("keeps several interjections in the order the agent read them", () => {
    const messages = messagesFromDurableTurn(
      turn({
        task_id: "task-two",
        history: [
          { role: "ROLE_USER", parts: [{ text: "Start" }] },
          { role: "ROLE_AGENT", metadata: { [TOOL]: { toolCallId: "c1", name: "a", phase: "completed", result: "ok" } } },
          { role: "ROLE_AGENT", parts: [{ data: { items: [{ id: "s1", text: "first aside" }] }, metadata: { mimeType: STEER } }] },
          { role: "ROLE_AGENT", metadata: { [TOOL]: { toolCallId: "c2", name: "b", phase: "completed", result: "ok" } } },
          { role: "ROLE_AGENT", parts: [{ data: { items: [{ id: "s2", text: "second aside" }] }, metadata: { mimeType: STEER } }] },
        ],
      }),
    );
    expect(messages.map((message) => message.content)).toEqual([
      "Start",
      "",
      "first aside",
      "",
      "second aside",
      "answer",
    ]);
  });

  it("adds no blank bubble around an interjection that opened or closed the turn", () => {
    // Read before the agent did anything: nothing to freeze above it. And when the agent
    // says nothing after the last one, the trailing bubble is dropped rather than settled
    // as a blank row (the live path's settleTurnBubbles folds the same case).
    const opening = messagesFromDurableTurn(
      turn({
        task_id: "task-open",
        history: [
          { role: "ROLE_USER", parts: [{ text: "Go" }] },
          { role: "ROLE_AGENT", parts: [{ data: { items: [{ id: "s1", text: "wait — also this" }] }, metadata: { mimeType: STEER } }] },
        ],
      }),
    );
    expect(opening.map((message) => [message.role, message.content])).toEqual([
      ["user", "Go"],
      ["user", "wait — also this"],
      ["assistant", "answer"],
    ]);

    const closing = messagesFromDurableTurn(
      turn({
        task_id: "task-close",
        text: "",
        artifacts: [],
        history: [
          { role: "ROLE_USER", parts: [{ text: "Go" }] },
          { role: "ROLE_AGENT", metadata: { [TOOL]: { toolCallId: "c1", name: "a", phase: "completed", result: "ok" } } },
          { role: "ROLE_AGENT", parts: [{ data: { items: [{ id: "s2", text: "never mind" }] }, metadata: { mimeType: STEER } }] },
        ],
      }),
    );
    expect(closing.map((message) => [message.role, message.content])).toEqual([
      ["user", "Go"],
      ["assistant", ""],
      ["user", "never mind"],
    ]);
    expect(closing[1].toolCalls?.map((call) => call.id)).toEqual(["c1"]);
  });

  it("draws no operator bubble for a hidden send and titles the tab from the first visible prompt", () => {
    // A dismissal/approval resume, a regenerate or a goal kickoff is sent `hidden`: the
    // live transcript never showed it, so the rebuilt one must not invent it — least of
    // all as the tab's title.
    const dismissed = turn({
      task_id: "task-dismissed",
      history: [{
        role: "ROLE_USER",
        parts: [{ text: "[dismissed] The operator dismissed this request without providing input." }],
        metadata: { hitl_resume: true, hidden: true },
      }],
    });
    const visible = turn({
      task_id: "task-visible",
      last_updated: "2026-08-20T12:01:00Z",
      history: [{ role: "ROLE_USER", parts: [{ text: "Ship the release" }] }],
    });
    const session = sessionFromDurableTurns(summary(), [dismissed, visible]);
    expect(session?.messages.map((message) => message.role)).toEqual(["assistant", "user", "assistant"]);
    expect(session?.messages[1]).toMatchObject({ role: "user", content: "Ship the release" });
    expect(session?.title).toBe("Ship the release");
  });

  it("rebuilds a server-fired turn as its answer, without the machine prompt that fired it", () => {
    const fired = turn({
      history: [{
        role: "ROLE_USER",
        parts: [{ text: "[Autonomous wake — a wait you scheduled has elapsed. Continue:]\n\ncheck the deploy" }],
        metadata: { origin: "scheduler", scheduler_job_id: "job-1" },
      }],
    });
    const messages = messagesFromDurableTurn(fired);
    expect(messages).toHaveLength(1);
    expect(messages[0]).toMatchObject({ role: "assistant", content: "answer" });
    expect(sessionFromDurableTurns(summary(), [fired])?.title).toBe(DEFAULT_SESSION_TITLE);
  });

  it("shows an attachment send as the bubble it was, not the document context it carried", () => {
    // The model receives the pipeline context prepended; the bubble only ever showed the
    // typed text + 📎 list ("never a raw doc/data dump"). The console records that bubble.
    const attached = turn({
      history: [{
        role: "ROLE_USER",
        parts: [{ text: "[Attached file: notes.txt]\nline one\nline two\n[end of notes.txt]\n\nSummarize it" }],
        metadata: { display: "Summarize it\n\nAttached: notes.txt" },
      }],
    });
    const [user] = messagesFromDurableTurn(attached);
    expect(user).toMatchObject({ role: "user", content: "Summarize it\n\nAttached: notes.txt" });
    expect(sessionFromDurableTurns(summary(), [attached])?.title).toBe("Summarize it\n\nAttached: notes.txt");
  });

  // ── Image thumbnails survive a rebuild from durable server state (bd-62xi) ──────────────
  const THUMB = "data:image/jpeg;base64,YQ==";

  it("restores stored thumbnails onto the rebuilt bubble and strips their names from its text", () => {
    // A chat reopened in another browser rebuilds from durable state (ADR 0104): the stored
    // thumbnails come back inline, and the names it now SHOWS drop off the "Attached:" line so
    // the bubble reads as it did live — never naming an image it also shows.
    const attached = turn({
      history: [{
        role: "ROLE_USER",
        parts: [{ text: "[image bytes elided]\n\nWhat's in this?" }],
        metadata: {
          display: "What's in this?\n\nAttached: notes.txt, mug-desk-snapshot.png",
          thumbnails: [{ name: "mug-desk-snapshot.png", mime: "image/png", thumb: THUMB }],
        },
      }],
    });
    const [user] = messagesFromDurableTurn(attached);
    expect(user).toMatchObject({
      role: "user",
      // the thumbnailed image's name is gone; the piped file (no thumbnail) stays named
      content: "What's in this?\n\nAttached: notes.txt",
      attachments: [{ name: "mug-desk-snapshot.png", mime: "image/png", thumb: THUMB }],
    });
  });

  it("rebuilds an image-only send as its thumbnail, titled from the attachment name", () => {
    const imageOnly = turn({
      history: [{
        role: "ROLE_USER",
        parts: [{ text: "" }],
        metadata: { display: "Attached: photo.png", thumbnails: [{ name: "photo.png", mime: "image/png", thumb: THUMB }] },
      }],
    });
    const [user] = messagesFromDurableTurn(imageOnly);
    // The picture is shown inline, so the bubble text is empty — not a redundant "Attached:" line.
    expect(user).toMatchObject({ role: "user", content: "", attachments: [{ name: "photo.png", mime: "image/png", thumb: THUMB }] });
    // …and the tab titles from the attachment name rather than falling back to "New chat".
    expect(sessionFromDurableTurns(summary(), [imageOnly])?.title).toBe("Attached: photo.png");
  });

  it("keeps the 'Attached: name' text fallback for a turn that stored no thumbnail (older chats)", () => {
    // A chat from before this shipped, or one whose preview failed, has no durable thumbnail:
    // the display names the image, that text stands, and no inline preview is invented.
    const legacy = turn({
      history: [{
        role: "ROLE_USER",
        parts: [{ text: "[image bytes elided]\n\nWhat's in this?" }],
        metadata: { display: "What's in this?\n\nAttached: mug-desk-snapshot.png" },
      }],
    });
    const [user] = messagesFromDurableTurn(legacy);
    expect(user).toMatchObject({ role: "user", content: "What's in this?\n\nAttached: mug-desk-snapshot.png" });
    expect(user.attachments).toBeUndefined();
  });

  it("ignores a full-size or malformed stored preview, falling back to the name text", () => {
    // validThumbnails is the client's own backstop: an oversized data URL (a full image that
    // somehow reached the metadata) or a non-image value is dropped, and the name text stands.
    const huge = `data:image/jpeg;base64,${"A".repeat(MAX_THUMB_LENGTH)}`;
    const bad = turn({
      history: [{
        role: "ROLE_USER",
        parts: [{ text: "x" }],
        metadata: {
          display: "look\n\nAttached: big.png",
          thumbnails: [{ name: "big.png", mime: "image/png", thumb: huge }],
        },
      }],
    });
    const [user] = messagesFromDurableTurn(bad);
    expect(user.attachments).toBeUndefined();
    expect(user).toMatchObject({ content: "look\n\nAttached: big.png" });
  });

  it("recovers incognito from the newest OPERATOR message, not a later server-fired one", () => {
    // A scheduled fire into a private chat carries no incognito flag of its own; reading
    // it as the newest "user" frame would reopen the recovered tab as ordinary.
    const privateTurn = turn({
      task_id: "task-private",
      history: [{ role: "ROLE_USER", parts: [{ text: "private" }], metadata: { incognito: true } }],
    });
    const scheduled = turn({
      task_id: "task-scheduled",
      last_updated: "2026-08-20T12:05:00Z",
      history: [{ role: "ROLE_USER", parts: [{ text: "[Autonomous wake]" }], metadata: { origin: "scheduler" } }],
    });
    expect(sessionFromDurableTurns(summary(), [privateTurn, scheduled])?.incognito).toBe(true);
  });

  it("restores incognito from the newest durable operator message", () => {
    const privateTurn = turn({
      task_id: "task-private",
      history: [{ role: "ROLE_USER", parts: [{ text: "private" }], metadata: { incognito: true } }],
    });
    expect(sessionFromDurableTurns(summary(), [privateTurn])?.incognito).toBe(true);

    const laterOrdinaryTurn = turn({
      task_id: "task-ordinary",
      last_updated: "2026-08-20T12:01:00Z",
      history: [{ role: "ROLE_USER", parts: [{ text: "ordinary now" }] }],
    });
    expect(sessionFromDurableTurns(summary(), [privateTurn, laterOrdinaryTurn])?.incognito).toBeUndefined();
  });
});

describe("boot hydration", () => {
  it("inherits recovered incognito for an existing empty tab without a local choice", () => {
    const existing = {
      id: "chat-private",
      title: DEFAULT_SESSION_TITLE,
      messages: [],
      createdAt: 1,
      updatedAt: 1,
    } as ChatSession;
    const recovered = { ...existing, messages: [{ role: "user", content: "secret" }], incognito: true } as ChatSession;
    const current = {
      version: 1,
      sessions: [existing],
      currentSessionId: existing.id,
      activeSessions: [existing.id],
      sessionStatusMap: {},
      pendingDeleteRequest: null,
      pendingClearRequest: null,
      serverTurnControls: {},
    };
    expect(mergeHydratedSessions(current, [recovered]).sessions[0].incognito).toBe(true);
  });

  it("retains rendered assistant text when switching back to a hydrated durable tab (#3340)", () => {
    const original = {
      id: "chat-original",
      title: DEFAULT_SESSION_TITLE,
      messages: [],
      createdAt: 1,
      updatedAt: 1,
    } as ChatSession;
    const other = {
      id: "chat-other",
      title: "Other agent",
      messages: [
        { id: "other-user", role: "user", content: "meanwhile", status: "done" },
      ],
      createdAt: 2,
      updatedAt: 2,
    } as ChatSession;
    const recovered = sessionFromDurableTurns(summary(original.id), [
      turn({
        text: "Shipped — the release is live.",
        artifacts: [
          { parts: [{ kind: "data", text: "Shipped — the release is live.", data: { ok: true } }] },
        ],
        history: [
          { role: "ROLE_USER", parts: [{ text: "Ship the release" }] },
          {
            role: "ROLE_AGENT",
            parts: [],
            metadata: { [TOOL]: { toolCallId: "call-1", name: "run_command", phase: "started", args: "make release" } },
          },
          {
            role: "ROLE_AGENT",
            parts: [],
            metadata: { [TOOL]: { toolCallId: "call-1", name: "run_command", phase: "completed", result: "done" } },
          },
        ],
      }),
    ]);
    if (!recovered) throw new Error("durable turn should produce a recovered session");

    const hydrated = mergeHydratedSessions(
      {
        version: 1,
        sessions: [original, other],
        currentSessionId: other.id,
        activeSessions: [other.id],
        sessionStatusMap: {},
        pendingDeleteRequest: null,
        pendingClearRequest: null,
        serverTurnControls: {},
      },
      [recovered],
    );
    const switchedBack = { ...hydrated, currentSessionId: original.id };
    const assistant = switchedBack.sessions
      .find((session) => session.id === switchedBack.currentSessionId)
      ?.messages.find((message) => message.role === "assistant");

    expect(assistant?.toolCalls).toEqual([
      expect.objectContaining({ id: "call-1", name: "run_command", status: "done" }),
    ]);
    expect(assistant?.content).toBe("Shipped — the release is live.");
    expect(assistant?.parts?.some((part) => part.kind === "tools")).toBe(true);
    expect(assistant?.parts?.slice(-1)[0]).toMatchObject({
      kind: "text",
      text: "Shipped — the release is live.",
    });
  });

  it("repairs a stale non-empty switched-back tab from the durable answer (#3340)", () => {
    const staleOriginal = {
      id: "chat-original",
      title: "Ship the release",
      messages: [
        { id: "local-user", role: "user", content: "Ship the release", status: "done" },
        {
          id: "local-assistant",
          role: "assistant",
          content: "The release is live.",
          status: "done",
          taskId: "task-1",
          toolCalls: [{ id: "call-1", name: "run_command", input: "make release", output: "done", status: "done" }],
          parts: [{ kind: "tools", ids: ["call-1"] }],
        },
      ],
      createdAt: 1,
      updatedAt: 1,
    } as ChatSession;
    const other = {
      id: "chat-other",
      title: "Other agent",
      messages: [{ id: "other-user", role: "user", content: "meanwhile", status: "done" }],
      createdAt: 2,
      updatedAt: 2,
    } as ChatSession;
    const recovered = sessionFromDurableTurns(summary(staleOriginal.id), [
      turn({
        text: "The release is live.",
        artifacts: [{ parts: [{ kind: "data", text: "The release is live.", data: { ok: true } }] }],
        history: [
          { role: "ROLE_USER", parts: [{ text: "Ship the release" }] },
          {
            role: "ROLE_AGENT",
            parts: [],
            metadata: { [TOOL]: { toolCallId: "call-1", name: "run_command", phase: "started", args: "make release" } },
          },
          {
            role: "ROLE_AGENT",
            parts: [],
            metadata: { [TOOL]: { toolCallId: "call-1", name: "run_command", phase: "completed", result: "done" } },
          },
        ],
      }),
    ]);
    if (!recovered) throw new Error("durable turn should produce a recovered session");

    const hydrated = mergeHydratedSessions(
      {
        version: 1,
        sessions: [staleOriginal, other],
        currentSessionId: other.id,
        activeSessions: [other.id],
        sessionStatusMap: {},
        pendingDeleteRequest: null,
        pendingClearRequest: null,
        serverTurnControls: {},
      },
      [recovered],
    );
    const switchedBack = { ...hydrated, currentSessionId: staleOriginal.id };
    const assistant = switchedBack.sessions
      .find((session) => session.id === switchedBack.currentSessionId)
      ?.messages.find((message) => message.id === "local-assistant");

    expect(assistant?.toolCalls).toEqual([
      expect.objectContaining({ id: "call-1", name: "run_command", status: "done" }),
    ]);
    expect(assistant?.parts?.some((part) => part.kind === "tools")).toBe(true);
    expect(assistant?.parts?.slice(-1)[0]).toMatchObject({ kind: "text", text: "The release is live." });
  });

  it("repairs switched-back component output without dropping the component (#3340)", () => {
    const staleOriginal = {
      id: "chat-original",
      title: "Release status",
      messages: [
        { id: "local-user", role: "user", content: "show release status", status: "done" },
        {
          id: "local-assistant",
          role: "assistant",
          content: "Here is the latest release.",
          status: "done",
          taskId: "task-1",
          components: [{ component: "key-value", props: { version: "1.2.3" } }],
          parts: [{ kind: "component", spec: { component: "key-value", props: { version: "1.2.3" } } }],
        },
      ],
      createdAt: 1,
      updatedAt: 1,
    } as ChatSession;
    const recovered = sessionFromDurableTurns(summary(staleOriginal.id), [
      turn({
        text: "Here is the latest release.",
        artifacts: [{ parts: [{ kind: "data", text: "Here is the latest release.", data: {} }] }],
        history: [
          { role: "ROLE_USER", parts: [{ text: "show release status" }] },
          {
            role: "ROLE_AGENT",
            parts: [{ data: { component: "key-value", props: { version: "1.2.3" } }, metadata: { mimeType: COMPONENT } }],
          },
        ],
      }),
    ]);
    if (!recovered) throw new Error("durable turn should produce a recovered session");

    const hydrated = mergeHydratedSessions(
      {
        version: 1,
        sessions: [staleOriginal],
        currentSessionId: staleOriginal.id,
        activeSessions: [staleOriginal.id],
        sessionStatusMap: {},
        pendingDeleteRequest: null,
        pendingClearRequest: null,
        serverTurnControls: {},
      },
      [recovered],
    );
    const assistant = hydrated.sessions[0].messages.find((message) => message.id === "local-assistant");

    expect(assistant?.components).toEqual([{ component: "key-value", props: { version: "1.2.3" } }]);
    expect(assistant?.parts?.some((part) => part.kind === "component")).toBe(true);
    expect(assistant?.parts?.slice(-1)[0]).toMatchObject({ kind: "text", text: "Here is the latest release." });
  });

  it("flags a session whose EARLIER turn lost its prose even when the last reply is healthy (#3340)", () => {
    // The eligibility gate must scan every assistant turn, not just the last one.
    // Here the tail reply rendered fine, but an earlier tool turn kept only its
    // cards. A last-assistant-only check reads the healthy tail and reports the
    // session as up to date, so the earlier turn's answer stays stripped forever.
    const mixed = {
      id: "chat-mixed",
      title: "Releases",
      messages: [
        { id: "u1", role: "user", content: "Ship v1", status: "done" },
        {
          id: "a1",
          role: "assistant",
          content: "v1 is live.",
          status: "done",
          taskId: "task-a",
          toolCalls: [{ id: "call-1", name: "run_command", status: "done" }],
          parts: [{ kind: "tools", ids: ["call-1"] }],
        },
        { id: "u2", role: "user", content: "Ship v2", status: "done" },
        {
          id: "a2",
          role: "assistant",
          content: "v2 is live.",
          status: "done",
          taskId: "task-b",
          parts: [{ kind: "text", text: "v2 is live." }],
        },
      ],
      createdAt: 1,
      updatedAt: 1,
    } as ChatSession;
    expect(needsDurableHydration(mixed)).toBe(true);
  });

  it("repairs a stale EARLIER turn on switch-back and leaves the healthy later reply intact (#3340)", () => {
    const staleEarlier = {
      id: "chat-original",
      title: "Releases",
      messages: [
        { id: "u1", role: "user", content: "Ship v1", status: "done" },
        {
          id: "a1",
          role: "assistant",
          content: "v1 is live.",
          status: "done",
          taskId: "task-a",
          toolCalls: [{ id: "call-1", name: "run_command", status: "done" }],
          parts: [{ kind: "tools", ids: ["call-1"] }],
        },
        { id: "u2", role: "user", content: "Ship v2", status: "done" },
        {
          id: "a2",
          role: "assistant",
          content: "v2 is live.",
          status: "done",
          taskId: "task-b",
          parts: [{ kind: "text", text: "v2 is live." }],
        },
      ],
      createdAt: 1,
      updatedAt: 1,
    } as ChatSession;
    const recovered = {
      id: staleEarlier.id,
      title: "Releases",
      messages: [
        { id: "durable-task-a-assistant", role: "assistant", content: "v1 is live.", status: "done", taskId: "task-a" },
        { id: "durable-task-b-assistant", role: "assistant", content: "v2 is live.", status: "done", taskId: "task-b" },
      ],
      createdAt: 1,
      updatedAt: 2,
    } as ChatSession;

    const hydrated = mergeHydratedSessions(
      {
        version: 1,
        sessions: [staleEarlier],
        currentSessionId: staleEarlier.id,
        activeSessions: [staleEarlier.id],
        sessionStatusMap: {},
        pendingDeleteRequest: null,
        pendingClearRequest: null,
        serverTurnControls: {},
      },
      [recovered],
    );
    const messages = hydrated.sessions[0].messages;
    const earlier = messages.find((message) => message.id === "a1");
    const later = messages.find((message) => message.id === "a2");
    // Earlier turn: tool card kept, prose reconciled in as the trailing run.
    expect(earlier?.parts?.some((part) => part.kind === "tools")).toBe(true);
    expect(earlier?.parts?.slice(-1)[0]).toMatchObject({ kind: "text", text: "v1 is live." });
    // Later turn was already whole — untouched.
    expect(later?.parts).toEqual([{ kind: "text", text: "v2 is live." }]);
  });

  it("never flags — or rewrites — a HEALTHY narrate → tool → narrate turn (#3439 review)", () => {
    // Built from the frames the server streams: the post-tool narration opens with the
    // paragraph break inside its delta, so the settled bubble's flat `content` reads
    // "A\n\nB" while its parts render "A" + "B". Compared byte-for-byte, every such turn
    // looked stripped, so each boot re-downloaded up to 50 sessions and rewrote them.
    let bubble: ChatMessage = { id: "a1", role: "assistant", content: "", createdAt: 1, status: "streaming", taskId: "task-1" };
    bubble = applyText(bubble, "I'll check the time first.", true);
    bubble = applyToolEvent(bubble, { id: "t1", name: "current_time", phase: "start" });
    bubble = applyToolEvent(bubble, { id: "t1", name: "current_time", phase: "end", output: "12:00" });
    bubble = applyText(bubble, "\n\nIt is noon.", true);
    const canonical = "I'll check the time first.\n\nIt is noon.";
    const [, settled] = applyCanonicalTurnText([{ id: "u", role: "user", content: "hi" } as ChatMessage, bubble], "a1", canonical);
    const healthy = {
      id: "chat-healthy",
      title: "hi",
      messages: [{ id: "u", role: "user", content: "hi", status: "done" }, { ...settled, status: "done" }],
      createdAt: 1,
      updatedAt: 1,
    } as ChatSession;
    expect(needsDurableHydration(healthy)).toBe(false);

    // And when a durable read does come back for it, nothing is rewritten.
    const current = {
      version: 1,
      sessions: [healthy],
      currentSessionId: healthy.id,
      activeSessions: [healthy.id],
      sessionStatusMap: {},
      pendingDeleteRequest: null,
      pendingClearRequest: null,
      serverTurnControls: {},
    };
    const recovered = sessionFromDurableTurns(summary(healthy.id), [turn({ text: canonical })]);
    if (!recovered) throw new Error("durable turn should produce a recovered session");
    expect(mergeHydratedSessions(current, [recovered]).sessions[0]).toBe(healthy);
  });

  it("fetches only missing/empty sessions, tolerates one failure, and commits successful siblings", async () => {
    const nonEmpty = {
      id: "chat-local",
      title: "Local",
      messages: [{ role: "user", content: "local" }],
      createdAt: 1,
      updatedAt: 1,
    } as ChatSession;
    const empty = { id: "chat-empty", title: "Empty", messages: [], createdAt: 1, updatedAt: 1 } as ChatSession;
    vi.spyOn(chatStore, "getSnapshot").mockReturnValue({ sessions: [nonEmpty, empty] } as never);
    const commit = vi.spyOn(chatStore, "hydrateSessions").mockImplementation(() => {});
    vi.spyOn(api, "chatSessions").mockResolvedValue({
      sessions: [summary("chat-local"), summary("chat-empty"), summary("chat-new"), summary("chat-fails")],
    });
    const reads = vi.spyOn(api, "chatSessionTurns").mockImplementation(async (id) => {
      if (id === "chat-fails") throw new Error("member cold");
      return { turns: [turn({ task_id: `task-${id}` })] };
    });

    await hydrateDurableChatSessions();

    expect(reads.mock.calls.map(([id]) => id).sort()).toEqual(["chat-empty", "chat-fails", "chat-new"]);
    expect(commit).toHaveBeenCalledTimes(1);
    expect(commit.mock.calls[0][0].map((session) => session.id).sort()).toEqual(["chat-empty", "chat-new"]);
  });

  it("leaves a warm-cache PARKED turn to its reattach: not re-fetched, not clobbered (#3956)", async () => {
    // Hydration skips a session already in the local cache on purpose — the local copy is
    // the richer one. That is only safe because the live close now persists a parked turn
    // as streaming + paused (settleStreamEnd): the boot sees a live turn, mounts the slot,
    // and the reattach resubscribes to the session's OWN task and brings the form back.
    const parked = {
      id: "chat-parked",
      title: "Fruit",
      messages: [
        { id: "u1", role: "user", content: "pick a fruit", status: "done" },
        {
          id: "a1",
          role: "assistant",
          content: "",
          status: "streaming",
          paused: true,
          taskId: "task-parked",
          toolCalls: [{ id: "ask-1", name: "ask_human", status: "running", paused: true }],
          parts: [{ kind: "tools", ids: ["ask-1"] }],
        },
      ],
      createdAt: 1,
      updatedAt: 1,
    } as ChatSession;
    expect(needsDurableHydration(parked)).toBe(false);
    vi.spyOn(chatStore, "getSnapshot").mockReturnValue({ sessions: [parked] } as never);
    const commit = vi.spyOn(chatStore, "hydrateSessions").mockImplementation(() => {});
    vi.spyOn(api, "chatSessions").mockResolvedValue({ sessions: [summary(parked.id)] });
    const reads = vi.spyOn(api, "chatSessionTurns").mockResolvedValue({ turns: [] });

    await hydrateDurableChatSessions();

    expect(reads).not.toHaveBeenCalled();
    expect(commit).not.toHaveBeenCalled();
    // And a merge that did carry the recovered copy keeps the local parked bubble as is.
    const current = {
      sessions: [parked],
      currentSessionId: parked.id,
      activeSessions: [parked.id],
      sessionStatusMap: {},
      pendingDeleteRequest: null,
      pendingClearRequest: null,
      serverTurnControls: {},
    };
    const recovered = sessionFromDurableTurns(summary(parked.id), [
      turn({ task_id: "task-parked", state: "TASK_STATE_INPUT_REQUIRED", status: { state: "TASK_STATE_INPUT_REQUIRED" }, text: "", artifacts: [] }),
    ]);
    expect(recovered).not.toBeNull();
    expect(mergeHydratedSessions(current as never, [recovered!]).sessions[0]).toBe(parked);
  });

  it("fetches stale non-empty sessions that need durable render repair (#3340)", async () => {
    const ordinary = {
      id: "chat-local",
      title: "Local",
      messages: [{ role: "user", content: "local" }],
      createdAt: 1,
      updatedAt: 1,
    } as ChatSession;
    const stale = {
      id: "chat-stale",
      title: "Release",
      messages: [
        { id: "u1", role: "user", content: "Ship it", status: "done" },
        {
          id: "a1",
          role: "assistant",
          content: "Done.",
          status: "done",
          taskId: "task-chat-stale",
          toolCalls: [{ id: "call-1", name: "run_command", status: "done" }],
          parts: [{ kind: "tools", ids: ["call-1"] }],
        },
      ],
      createdAt: 1,
      updatedAt: 1,
    } as ChatSession;
    const empty = { id: "chat-empty", title: "Empty", messages: [], createdAt: 1, updatedAt: 1 } as ChatSession;
    vi.spyOn(chatStore, "getSnapshot").mockReturnValue({ sessions: [ordinary, stale, empty] } as never);
    vi.spyOn(chatStore, "captureHydrationEligibility").mockImplementation((id) => {
      if (id === ordinary.id) return null;
      const localSession = id === stale.id ? stale : id === empty.id ? empty : null;
      return { sessionId: id, localSession };
    });
    const commit = vi.spyOn(chatStore, "hydrateSessions").mockImplementation(() => {});
    vi.spyOn(api, "chatSessions").mockResolvedValue({
      sessions: [summary(ordinary.id), summary(stale.id), summary(empty.id), summary("chat-new")],
    });
    const reads = vi.spyOn(api, "chatSessionTurns").mockImplementation(async (id) => ({
      turns: [turn({ task_id: id === stale.id ? "task-chat-stale" : `task-${id}` })],
    }));

    await hydrateDurableChatSessions();

    expect(reads.mock.calls.map(([id]) => id).sort()).toEqual(["chat-empty", "chat-new", "chat-stale"]);
    expect(commit).toHaveBeenCalledTimes(1);
  });

  it("fetches a session whose earlier turn needs repair even when its last reply is healthy (#3340)", async () => {
    // Regression for the last-assistant-only eligibility gate: the tail reply is
    // whole, an earlier tool turn is not. The session must still be fetched so the
    // earlier turn's answer can be reconciled; a tail-only check would skip it.
    const mixed = {
      id: "chat-mixed",
      title: "Releases",
      messages: [
        { id: "u1", role: "user", content: "Ship v1", status: "done" },
        {
          id: "a1",
          role: "assistant",
          content: "v1 is live.",
          status: "done",
          taskId: "task-mixed-a",
          toolCalls: [{ id: "call-1", name: "run_command", status: "done" }],
          parts: [{ kind: "tools", ids: ["call-1"] }],
        },
        { id: "u2", role: "user", content: "Ship v2", status: "done" },
        {
          id: "a2",
          role: "assistant",
          content: "v2 is live.",
          status: "done",
          taskId: "task-mixed-b",
          parts: [{ kind: "text", text: "v2 is live." }],
        },
      ],
      createdAt: 1,
      updatedAt: 1,
    } as ChatSession;
    vi.spyOn(chatStore, "getSnapshot").mockReturnValue({ sessions: [mixed] } as never);
    vi.spyOn(chatStore, "captureHydrationEligibility").mockImplementation((id) =>
      id === mixed.id ? { sessionId: id, localSession: mixed } : null,
    );
    const commit = vi.spyOn(chatStore, "hydrateSessions").mockImplementation(() => {});
    vi.spyOn(api, "chatSessions").mockResolvedValue({ sessions: [summary(mixed.id)] });
    const reads = vi.spyOn(api, "chatSessionTurns").mockResolvedValue({
      turns: [turn({ task_id: "task-mixed-a" })],
    });

    await hydrateDurableChatSessions();

    expect(reads.mock.calls.map(([id]) => id)).toEqual([mixed.id]);
    expect(commit).toHaveBeenCalledTimes(1);
  });

  it("never exceeds the bounded fetch fan-out", async () => {
    vi.spyOn(chatStore, "getSnapshot").mockReturnValue({ sessions: [] } as never);
    vi.spyOn(chatStore, "hydrateSessions").mockImplementation(() => {});
    vi.spyOn(api, "chatSessions").mockResolvedValue({
      sessions: Array.from({ length: 12 }, (_, i) => summary(`chat-${i}`)),
    });
    let active = 0;
    let peak = 0;
    vi.spyOn(api, "chatSessionTurns").mockImplementation(async (id) => {
      active += 1;
      peak = Math.max(peak, active);
      await new Promise((resolve) => setTimeout(resolve, 1));
      active -= 1;
      return { turns: [turn({ task_id: `task-${id}` })] };
    });

    await hydrateDurableChatSessions();
    expect(peak).toBe(HYDRATION_CONCURRENCY);
  });

  it("does not resurrect a session deleted while its durable turns are in flight", async () => {
    const session = chatStore.createSession();
    const pending = deferred<{ turns: DurableChatTurn[] }>();
    vi.spyOn(api, "chatSessions").mockResolvedValue({ sessions: [summary(session.id)] });
    vi.spyOn(api, "chatSessionTurns").mockReturnValue(pending.promise);

    const hydration = hydrateDurableChatSessions();
    await vi.waitFor(() => expect(api.chatSessionTurns).toHaveBeenCalled());
    chatStore.deleteSession(session.id);
    pending.resolve({ turns: [turn()] });
    await hydration;

    expect(chatStore.getSnapshot().sessions.some((candidate) => candidate.id === session.id)).toBe(false);
  });

  it("does not overwrite a clear performed while durable turns are in flight", async () => {
    const session = chatStore.createSession();
    const pending = deferred<{ turns: DurableChatTurn[] }>();
    vi.spyOn(api, "chatSessions").mockResolvedValue({ sessions: [summary(session.id)] });
    vi.spyOn(api, "chatSessionTurns").mockReturnValue(pending.promise);

    const hydration = hydrateDurableChatSessions();
    await vi.waitFor(() => expect(api.chatSessionTurns).toHaveBeenCalled());
    chatStore.updateMessages(session.id, []);
    pending.resolve({ turns: [turn()] });
    await hydration;

    expect(chatStore.getSnapshot().sessions.find((candidate) => candidate.id === session.id)?.messages).toEqual([]);
  });

  it("never re-lands an @-addressed turn's answer on the next boot (#3449 A)", () => {
    // The shape an addressed turn settles into is exactly what ADR 0104 hydration most
    // wants to repair: a settled, task-bearing bubble holding the address's work card and
    // NO text. The answer is there — in the PARTICIPANT's bubble — but participant bubbles
    // are excluded from turn grouping by design, so the repair's `shown` is empty,
    // `rendersText` is false, and it lands the whole durable answer on the card half.
    // That persists, so the next load doubles it again: the pre-fix workaround ("reload
    // and it's fine") would have become the way the duplicate BECAME permanent.
    const ANSWER = "The current bundled Artifact plugin version is 0.17.0.";
    const local: ChatSession = {
      id: "chat-addressed",
      title: "t",
      createdAt: 1,
      updatedAt: 3,
      messages: [
        { id: "msg-user", role: "user", content: "@protoEngineer v?", createdAt: 1, status: "done" },
        {
          id: "msg-frozen",
          role: "assistant",
          content: "",
          createdAt: 2,
          status: "done",
          taskId: "task-mention",
          answeredByParticipants: true,
          toolCalls: [{ id: "mention:protoEngineer", name: "@protoEngineer", output: "1 replied", status: "done" }],
          parts: [{ kind: "tools", ids: ["mention:protoEngineer"] }],
          splitOf: "msg-dropped", // the continuation was folded away at `done`
        },
        {
          id: "msg-authored",
          role: "assistant",
          content: ANSWER,
          createdAt: 3,
          status: "done",
          author: { name: "protoEngineer" },
          taskId: "task-mention",
          answeredByParticipants: true,
        },
      ] as ChatMessage[],
    } as ChatSession;

    // Nothing to fetch: the turn has no prose of its own that could be missing.
    expect(needsDurableHydration(local)).toBe(false);

    // And even when a boot fetches the session anyway (another turn in it needed
    // repair), the repair refuses this turn.
    const recovered = sessionFromDurableTurns(summary(local.id), [
      turn({
        task_id: "task-mention",
        text: ANSWER,
        artifacts: [{ parts: [{ text: ANSWER }] }],
        history: [
          { role: "ROLE_USER", parts: [{ text: "@protoEngineer v?" }] },
          { role: "ROLE_AGENT", parts: [], metadata: { [TOOL]: { toolCallId: "mention:protoEngineer", name: "@protoEngineer", phase: "started", args: "v?" } } },
          { role: "ROLE_AGENT", parts: [], metadata: { [TOOL]: { toolCallId: "mention:protoEngineer", name: "@protoEngineer", phase: "completed", result: "1 replied" } } },
        ],
      }),
    ]);
    if (!recovered) throw new Error("durable turn should produce a recovered session");

    const hydrated = mergeHydratedSessions(
      {
        version: 1,
        sessions: [local],
        currentSessionId: local.id,
        activeSessions: [local.id],
        sessionStatusMap: {},
        pendingDeleteRequest: null,
        pendingClearRequest: null,
        serverTurnControls: {},
      } as never,
      [recovered],
    );
    const messages = hydrated.sessions.find((candidate) => candidate.id === local.id)?.messages ?? [];
    expect(
      messages.filter((m) => m.role === "assistant" && m.content.includes(ANSWER)).map((m) => m.id),
    ).toEqual(["msg-authored"]);
  });
});

describe("a rejected durable turn (#3957)", () => {
  it("rebuilds as an error, like failed — not as a clean answer", () => {
    for (const state of ["TASK_STATE_REJECTED", "TASK_STATE_FAILED"]) {
      const assistant = messagesFromDurableTurn(turn({ state, status: { state } })).find((m) => m.role === "assistant");
      expect(assistant?.status, state).toBe("error");
    }
  });
});

describe("a stopped (canceled) durable turn (#4076)", () => {
  const stoppedTurn = (state: string) =>
    turn({
      state,
      status: { state },
      text: "",
      artifacts: [],
      history: [
        { role: "ROLE_USER", parts: [{ text: "Make me a mortgage table" }] },
        { role: "ROLE_AGENT", parts: [], metadata: { [TOOL]: { toolCallId: "c1", name: "load_skill", phase: "started", args: "{}" } } },
        { role: "ROLE_AGENT", parts: [], metadata: { [TOOL]: { toolCallId: "c1", name: "load_skill", phase: "completed", result: "ok" } } },
        // Cancelled mid-call: a start frame, never a completion.
        { role: "ROLE_AGENT", parts: [], metadata: { [TOOL]: { toolCallId: "c2", name: "show_artifact", phase: "started", args: "" } } },
      ],
    });

  it("rebuilds neutral and marked stopped; the unfinished call reads stopped, not ✓ done", () => {
    for (const state of ["TASK_STATE_CANCELED", "canceled", "TASK_STATE_CANCELLED"]) {
      const assistant = messagesFromDurableTurn(stoppedTurn(state)).find((m) => m.role === "assistant");
      expect(assistant, state).toMatchObject({ status: "done", stopped: true });
      expect(assistant?.toolCalls, state).toMatchObject([
        { id: "c1", name: "load_skill", status: "done" },
        { id: "c2", name: "show_artifact", status: "done", stopped: true },
      ]);
      // The call that DID return is not tarred as stopped.
      expect(assistant?.toolCalls?.[0].stopped, state).toBeUndefined();
    }
  });

  it("a completed turn never carries the stopped marker", () => {
    const assistant = messagesFromDurableTurn(turn()).find((m) => m.role === "assistant");
    expect(assistant?.stopped).toBeUndefined();
  });
});

describe("a durable turn a restart cut off (#5832)", () => {
  const NOTICE =
    "A restart cut this turn off. Its last tool calls may or may not have run, so check their results before repeating them.";
  const failedTurn = (statusText: string, artifacts: DurableChatTurn["artifacts"]) =>
    turn({
      state: "TASK_STATE_FAILED",
      status: { state: "TASK_STATE_FAILED", message: { role: "ROLE_AGENT", parts: [{ text: statusText }] } } as DurableChatTurn["status"],
      text: (artifacts ?? []).map((a) => (a.parts ?? []).map((p) => p.text ?? "").join("")).join("\n\n"),
      artifacts,
      history: [
        { role: "ROLE_USER", parts: [{ text: "Refactor the store" }] },
        { role: "ROLE_AGENT", parts: [], metadata: { [TOOL]: { toolCallId: "c1", name: "read_file", phase: "started", args: "{}" } } },
        { role: "ROLE_AGENT", parts: [], metadata: { [TOOL]: { toolCallId: "c1", name: "read_file", phase: "completed", result: "ok" } } },
        // The restart killed the runner mid-call: a start frame, never a completion.
        { role: "ROLE_AGENT", parts: [], metadata: { [TOOL]: { toolCallId: "c2", name: "write_file", phase: "started", args: "{}" } } },
      ],
    });

  it("shows the restart notice and reads the unfinished call as stopped, not ✓ done", () => {
    const assistant = messagesFromDurableTurn(
      failedTurn(RESTART_INTERRUPTED_TEXT, [{ parts: [{ text: NOTICE }] }]),
    ).find((m) => m.role === "assistant");
    expect(assistant?.status).toBe("error");
    expect(assistant?.content).toContain(NOTICE);
    expect(assistant?.toolCalls).toMatchObject([
      { id: "c1", name: "read_file", status: "done" },
      { id: "c2", name: "write_file", status: "done", stopped: true },
    ]);
    expect(assistant?.toolCalls?.[0].stopped).toBeUndefined();
  });

  it("keeps a partial answer ahead of the notice", () => {
    const assistant = messagesFromDurableTurn(
      failedTurn(RESTART_INTERRUPTED_TEXT, [
        { parts: [{ text: "Half an answer" }] },
        { parts: [{ text: NOTICE }] },
      ]),
    ).find((m) => m.role === "assistant");
    expect(assistant?.content).toContain("Half an answer");
    expect(assistant?.content).toContain(NOTICE);
    expect(assistant?.content.indexOf("Half an answer")).toBeLessThan(assistant?.content.indexOf(NOTICE) ?? -1);
  });

  it("any other failed turn still marks its running cards done, as before", () => {
    const assistant = messagesFromDurableTurn(
      failedTurn("Model gateway returned 500", [{ parts: [{ text: "partial" }] }]),
    ).find((m) => m.role === "assistant");
    expect(assistant?.status).toBe("error");
    expect(assistant?.toolCalls).toMatchObject([
      { id: "c1", status: "done" },
      { id: "c2", status: "done" },
    ]);
    expect(assistant?.toolCalls?.some((c) => c.stopped)).toBe(false);
  });
});

describe("parked sessions survive the hydration cap (#3957)", () => {
  const PARKED = "TASK_STATE_INPUT_REQUIRED";
  const at = (minute: number) => new Date(Date.UTC(2026, 8, 1, 12, minute)).toISOString();
  const newest = (count: number) =>
    Array.from({ length: count }, (_, i) => ({
      session_id: `chat-new-${i}`,
      last_updated: at(59 - (i % 59)),
      turn_count: 1,
    }));
  const parkedRow = (id: string, state = PARKED): DurableChatSession => ({
    session_id: id,
    last_updated: at(0),
    turn_count: 1,
    last_state: state,
  });
  const parkedTurn = (id: string) =>
    turn({
      task_id: `task-${id}`,
      state: PARKED,
      status: { state: PARKED },
      text: "",
      artifacts: [],
      history: [{ role: "ROLE_USER", parts: [{ text: `pick a fruit for ${id}` }] }],
    });

  it("pins every parked session into the index, ahead of the newest, within the cap", () => {
    const rows = pinParkedSessions(newest(SESSION_INDEX_LIMIT), [parkedRow("chat-parked")]);
    expect(rows).toHaveLength(SESSION_INDEX_LIMIT);
    expect(rows[0].session_id).toBe("chat-parked");
    // The oldest of the newest gave its place up.
    expect(rows.map((row) => row.session_id)).not.toContain(`chat-new-${SESSION_INDEX_LIMIT - 1}`);
  });

  it("bounds the parked set, so many parked sessions never crowd out the newest", () => {
    const many = Array.from({ length: 80 }, (_, i) => parkedRow(`chat-parked-${i}`));
    const rows = pinParkedSessions(newest(SESSION_INDEX_LIMIT), many);
    expect(rows).toHaveLength(SESSION_INDEX_LIMIT);
    expect(rows.filter((row) => row.session_id.startsWith("chat-parked-"))).toHaveLength(SESSION_PARKED_LIMIT);
    expect(rows.filter((row) => row.session_id.startsWith("chat-new-"))).toHaveLength(
      SESSION_INDEX_LIMIT - SESSION_PARKED_LIMIT,
    );
  });

  it("ignores rows that do not say they are parked (a server that predates the parked index)", () => {
    const base = newest(SESSION_INDEX_LIMIT);
    const legacy = [{ session_id: "chat-stale", last_updated: at(0), turn_count: 1 }];
    expect(pinParkedSessions(base, legacy)).toEqual(base);
    expect(pinParkedSessions(base, [parkedRow("chat-done", "TASK_STATE_COMPLETED")])).toEqual(base);
  });

  it("counts a parked session that is already among the newest once", () => {
    const base = newest(3);
    const rows = pinParkedSessions(base, [{ ...base[2], last_state: PARKED }]);
    expect(rows.map((row) => row.session_id)).toEqual(["chat-new-2", "chat-new-0", "chat-new-1"]);
  });

  it("a fresh profile hydrates the parked session the newest-50 index left out", async () => {
    vi.spyOn(chatStore, "getSnapshot").mockReturnValue({ sessions: [] } as never);
    const commit = vi.spyOn(chatStore, "hydrateSessions").mockImplementation(() => {});
    const index = vi.spyOn(api, "chatSessions").mockImplementation(async (limit, opts) =>
      opts?.parked ? { sessions: [parkedRow("chat-parked")] } : { sessions: newest(limit ?? 50) },
    );
    vi.spyOn(api, "chatSessionTurns").mockImplementation(async (id) =>
      id === "chat-parked"
        ? { turns: [parkedTurn(id)], live_task_id: `task-${id}` }
        : { turns: [turn({ task_id: `task-${id}` })], live_task_id: null },
    );

    await hydrateDurableChatSessions();

    expect(index).toHaveBeenCalledWith(SESSION_INDEX_LIMIT);
    expect(index).toHaveBeenCalledWith(SESSION_PARKED_LIMIT, { parked: true });
    const hydrated = commit.mock.calls[0][0];
    expect(hydrated).toHaveLength(SESSION_INDEX_LIMIT);
    const parked = hydrated.find((session) => session.id === "chat-parked");
    expect(parked?.messages[parked.messages.length - 1]).toMatchObject({ status: "streaming", paused: true, taskId: "task-chat-parked" });
  });

  it("still hydrates the newest when the parked index read fails", async () => {
    vi.spyOn(chatStore, "getSnapshot").mockReturnValue({ sessions: [] } as never);
    const commit = vi.spyOn(chatStore, "hydrateSessions").mockImplementation(() => {});
    vi.spyOn(api, "chatSessions").mockImplementation(async (limit, opts) => {
      if (opts?.parked) throw new Error("member cold");
      return { sessions: newest(Math.min(limit ?? 50, 3)) };
    });
    vi.spyOn(api, "chatSessionTurns").mockImplementation(async (id) => ({ turns: [turn({ task_id: `task-${id}` })] }));

    await hydrateDurableChatSessions();
    expect(commit.mock.calls[0][0]).toHaveLength(3);
  });

  it("the store keeps a parked session over newer ones when the free slots run out", () => {
    const local = Array.from({ length: MAX_SESSIONS - 2 }, (_, i) => ({
      id: `chat-local-${i}`,
      title: "Local",
      messages: [{ id: `u-${i}`, role: "user", content: "local", status: "done" }],
      createdAt: 1,
      updatedAt: 1,
    })) as ChatSession[];
    const parked = sessionFromDurableTurns(parkedRow("chat-parked"), [parkedTurn("chat-parked")], "task-chat-parked");
    const newer = [0, 1, 2].map((i) =>
      sessionFromDurableTurns(
        { session_id: `chat-newer-${i}`, last_updated: at(30 + i), turn_count: 1 },
        [turn({ task_id: `task-newer-${i}`, last_updated: at(30 + i) })],
      ),
    );
    const merged = mergeHydratedSessions(
      {
        version: 1,
        sessions: local,
        currentSessionId: local[0].id,
        activeSessions: [local[0].id],
        sessionStatusMap: {},
        pendingDeleteRequest: null,
        pendingClearRequest: null,
        serverTurnControls: {},
      } as never,
      [parked!, ...newer.map((session) => session!)],
    );
    const ids = merged.sessions.map((session) => session.id);
    expect(ids).toHaveLength(MAX_SESSIONS);
    expect(ids).toContain("chat-parked");
    expect(ids).toContain("chat-newer-2");
    expect(ids).not.toContain("chat-newer-0");
  });
});

// A re-hydrated turn renders the same as the live one (parts.ts foldPlan's lead): text that
// streamed before the first tool comes back ABOVE it. The durable artifact flattens the
// answer, so the work frames carry the offset they streamed at (a2a_impl TEXT_OFFSET_META)
// and the replay slices the text back into stream order.
describe("durable replay keeps stream order — the pre-tool sentence stays the lead", () => {
  const OFFSET = "protoagent/textOffset";
  const FINGERPRINT = "protoagent/textFingerprint";
  const SENTENCE = "I am protoAgent 👋, a desktop agent.";
  const ANSWER = `${SENTENCE}\n\nDone — noted.`;
  const at = SENTENCE.length; // JS string length — UTF-16 units, emoji counts twice
  // A finished turn's answer artifact proves what the offsets were measured against.
  const fp = (measured: string) => ({ [FINGERPRINT]: { length: measured.length, fnv1a: utf16Fnv1a(measured) } });
  const history = (withOffsets: boolean) => [
    { role: "ROLE_USER", parts: [{ text: "Say hi, then note it." }] },
    {
      role: "ROLE_AGENT",
      parts: [{ data: { text: "plan" }, metadata: { mimeType: REASONING } }],
      ...(withOffsets ? { metadata: { [OFFSET]: 0 } } : {}),
    },
    {
      role: "ROLE_AGENT",
      metadata: { [TOOL]: { toolCallId: "n1", name: "append_note", phase: "started", args: "{}" }, ...(withOffsets ? { [OFFSET]: at } : {}) },
    },
    {
      role: "ROLE_AGENT",
      metadata: { [TOOL]: { toolCallId: "n1", name: "append_note", phase: "completed", result: "ok" }, ...(withOffsets ? { [OFFSET]: at } : {}) },
    },
  ];

  it("a settled reload: [reasoning, sentence, tools, answer] — the sentence leads, nothing doubled", () => {
    const [, assistant] = messagesFromDurableTurn(
      turn({ text: ANSWER, artifacts: [{ parts: [{ text: ANSWER }], metadata: fp(ANSWER) }], history: history(true) }),
    );
    expect(assistant.parts).toEqual([
      { kind: "reasoning", text: "plan" },
      { kind: "text", text: SENTENCE },
      { kind: "tools", ids: ["n1"] },
      { kind: "text", text: "Done — noted." },
    ]);
    expect(foldPlan(assistant.parts!, false).leadParts).toEqual([
      { kind: "reasoning", text: "plan" },
      { kind: "text", text: SENTENCE },
    ]);
  });

  it("a turn still WORKING (mid-turn reload): the sentence leads while the tool runs", () => {
    const [, assistant] = messagesFromDurableTurn(
      turn({
        state: "TASK_STATE_WORKING",
        status: { state: "TASK_STATE_WORKING" },
        text: SENTENCE,
        artifacts: [{ parts: [{ text: SENTENCE }] }],
        history: history(true).slice(0, 3),
      }),
    );
    expect(assistant.status).toBe("streaming");
    expect(foldPlan(assistant.parts!, true)).toMatchObject({
      fold: true,
      leadParts: [{ kind: "reasoning", text: "plan" }, { kind: "text", text: SENTENCE }],
    });
  });

  it("a turn recorded before the offsets existed keeps the old order (frames, then text)", () => {
    const [, assistant] = messagesFromDurableTurn(
      turn({ text: ANSWER, artifacts: [{ parts: [{ text: ANSWER }] }], history: history(false) }),
    );
    expect(assistant.parts?.map((p) => p.kind)).toEqual(["reasoning", "tools", "text"]);
  });

  it("an offset past the artifact (a rewritten final text) is ignored — the answer lands once", () => {
    const h = history(true);
    (h[2].metadata as Record<string, unknown>)[OFFSET] = 9999;
    (h[3].metadata as Record<string, unknown>)[OFFSET] = 9999;
    const [, assistant] = messagesFromDurableTurn(
      turn({ text: ANSWER, artifacts: [{ parts: [{ text: ANSWER }], metadata: fp(ANSWER) }], history: h }),
    );
    expect(textRuns(assistant.parts).join("")).toBe(ANSWER);
  });

  it("a GOAL turn whose stored answer is not the streamed text never splits a word (falls back)", () => {
    // Pass 1 streamed "Let me check the config." and called t1 at offset 24; the stored answer
    // is only the last pass + the goal note. Offset 24 would cut it mid-word
    // ("The config is fine and v" | tools | "erified…") — the fingerprint of the MEASURED
    // text doesn't match the stored text's prefix, so the replay keeps the old order.
    const streamed = "Let me check the config.The config is fine and verified.";
    const stored = "The config is fine and verified.\n\n---\n🎯 Goal met";
    const [, assistant] = messagesFromDurableTurn(
      turn({
        text: stored,
        artifacts: [{ parts: [{ text: stored }], metadata: fp(streamed) }],
        history: [
          { role: "ROLE_USER", parts: [{ text: "/goal verify the config" }] },
          { role: "ROLE_AGENT", metadata: { [TOOL]: { toolCallId: "t1", name: "read_file", phase: "started", args: "{}" }, [OFFSET]: 24 } },
          { role: "ROLE_AGENT", metadata: { [TOOL]: { toolCallId: "t1", name: "read_file", phase: "completed", result: "ok" }, [OFFSET]: 24 } },
        ],
      }),
    );
    expect(assistant.parts).toEqual([
      { kind: "tools", ids: ["t1"] },
      { kind: "text", text: stored },
    ]);
  });

  it("hashes UTF-16 code units exactly like the executor (_utf16_fnv1a parity constants)", () => {
    expect(utf16Fnv1a("")).toBe(2166136261);
    expect(utf16Fnv1a("I am protoAgent 👋, a desktop agent.")).toBe(3055660355);
    expect(utf16Fnv1a("Let me check the config.")).toBe(2152712979);
  });

  it("a finished turn with offsets but NO fingerprint keeps the old order", () => {
    const [, assistant] = messagesFromDurableTurn(
      turn({ text: ANSWER, artifacts: [{ parts: [{ text: ANSWER }] }], history: history(true) }),
    );
    expect(assistant.parts?.map((p) => p.kind)).toEqual(["reasoning", "tools", "text"]);
  });
});

// The fingerprint is taken over a MEDIA-NORMALISED copy of the text (v:2), so a member turn
// whose final answer the hub rewrote with expiring absolute media links still matches on
// reload (#4274). SHARED_VECTORS is the parity list — the identical inputs/outputs are
// asserted against the Python `_normalise_media_text` in tests/test_text_fingerprint.py.
describe("media-URL normalisation keeps the fingerprint stable across link rewriting (#4274)", () => {
  const FINGERPRINT = "protoagent/textFingerprint";
  const OFFSET = "protoagent/textOffset";
  const TOOL = "https://proto-labs.ai/a2a/ext/tool-call-v1";

  // (input, expected) — kept IN SYNC with SHARED_VECTORS in tests/test_text_fingerprint.py.
  const SHARED_VECTORS: Array<[string, string]> = [
    ["/media/a.png?sig=x", "/media/a.png"],
    ["https://hub/agents/m/media/a.png?exp=1&sig=y", "/media/a.png"],
    ["https://hub/media/a.png", "/media/a.png"],
    ["/agents/m/media/a.png?x=1", "/media/a.png"],
    ["/media/a.png", "/media/a.png"],
    ["/media/sub/dir/file.png?sig=x", "/media/sub/dir/file.png"],
    [
      "See ![img](/media/a.png?sig=x) and ![b](https://hub/agents/z/media/b.jpg?exp=2&sig=w) here",
      "See ![img](/media/a.png) and ![b](/media/b.jpg) here",
    ],
    ['<img src="https://hub/agents/m/media/a.png?exp=1&sig=y">', '<img src="/media/a.png">'],
    ["https://example.com/foo/bar?x=1", "https://example.com/foo/bar?x=1"],
    ["/agents/m/profile?x=1", "/agents/m/profile?x=1"],
    ["no urls here, just text.", "no urls here, just text."],
    ["😀 https://hub/agents/m/media/a.png?sig=x done", "😀 /media/a.png done"],
  ];

  it("normaliseMediaText matches the Python normaliser on the shared vectors", () => {
    for (const [raw, expected] of SHARED_VECTORS) expect(normaliseMediaText(raw)).toBe(expected);
  });

  it("is idempotent", () => {
    for (const [raw] of SHARED_VECTORS) {
      const once = normaliseMediaText(raw);
      expect(normaliseMediaText(once)).toBe(once);
    }
  });

  // A v:2 fingerprint is taken over the NORMALISED text; the console normalises `accumulated`
  // before comparing, so a streamed relative link and the stored absolute rewritten link hash
  // to the same value.
  const fp2 = (streamed: string) => ({
    [FINGERPRINT]: { v: 2, length: normaliseMediaText(streamed).length, fnv1a: utf16Fnv1a(normaliseMediaText(streamed)) },
  });

  it("a member turn whose final text has absolute expiring links interleaves on reload", () => {
    const LEAD = "Here is the image:\n\n";
    const streamed = `${LEAD}![img](/media/a.png?sig=x)`;
    const storedTail = "![img](https://hub/agents/m/media/a.png?exp=1&sig=y)";
    const stored = `${LEAD}${storedTail}`;
    const [, assistant] = messagesFromDurableTurn(
      turn({
        text: stored,
        artifacts: [{ parts: [{ text: stored }], metadata: fp2(streamed) }],
        history: [
          { role: "ROLE_USER", parts: [{ text: "render the image" }] },
          { role: "ROLE_AGENT", metadata: { [TOOL]: { toolCallId: "r1", name: "render", phase: "started", args: "{}" }, [OFFSET]: LEAD.length } },
          { role: "ROLE_AGENT", metadata: { [TOOL]: { toolCallId: "r1", name: "render", phase: "completed", result: "ok" }, [OFFSET]: LEAD.length } },
        ],
      }),
    );
    // The lead sentence streamed BEFORE the tool, so it comes back above it; the final text run
    // keeps the hub's absolute rewritten link verbatim, and nothing is doubled.
    expect(assistant.parts).toEqual([
      { kind: "text", text: LEAD },
      { kind: "tools", ids: ["r1"] },
      { kind: "text", text: storedTail },
    ]);
    expect(textRuns(assistant.parts).join("")).toBe(stored);
  });

  it("keeps tools after rewritten media links at their canonical boundaries", () => {
    const streamedLead = "😀 ![img](/media/a.png?sig=x) ready ";
    const storedLead = "😀 ![img](https://hub/agents/m/media/a.png?exp=1&sig=y) ready ";
    const stored = storedLead + "Done.";
    const [, assistant] = messagesFromDurableTurn(turn({
      text: stored,
      artifacts: [{ parts: [{ text: stored }], metadata: fp2(streamedLead + "Done.") }],
      history: [
        { role: "ROLE_USER", parts: [{ text: "go" }] },
        { role: "ROLE_AGENT", metadata: {
          [TOOL]: { toolCallId: "r1", name: "render", phase: "started", args: "{}" },
          [OFFSET]: streamedLead.length,
          "protoagent/normalisedTextOffset": normaliseMediaText(streamedLead).length,
        } },
      ],
    }));
    expect(assistant.parts).toEqual([
      { kind: "text", text: storedLead },
      { kind: "tools", ids: ["r1"] },
      { kind: "text", text: "Done." },
    ]);
  });

  it("falls back when the stored text diverges on a NON-media URL (normalisation won't forgive it)", () => {
    const LEAD = "See the link:\n\n";
    const streamed = `${LEAD}https://example.com/a?x=1`;
    const stored = `${LEAD}https://example.com/a?x=2`; // a non-media edit the normaliser leaves alone
    const [, assistant] = messagesFromDurableTurn(
      turn({
        text: stored,
        artifacts: [{ parts: [{ text: stored }], metadata: fp2(streamed) }],
        history: [
          { role: "ROLE_USER", parts: [{ text: "link it" }] },
          { role: "ROLE_AGENT", metadata: { [TOOL]: { toolCallId: "l1", name: "link", phase: "started", args: "{}" }, [OFFSET]: LEAD.length } },
          { role: "ROLE_AGENT", metadata: { [TOOL]: { toolCallId: "l1", name: "link", phase: "completed", result: "ok" }, [OFFSET]: LEAD.length } },
        ],
      }),
    );
    // Fingerprint miss → old order (frames, then the whole answer).
    expect(assistant.parts?.map((p) => p.kind)).toEqual(["tools", "text"]);
    expect(textRuns(assistant.parts).join("")).toBe(stored);
  });
});

describe("hydrated tool durations (#4076)", () => {
  const withTools = (completedMeta: Record<string, unknown>) =>
    turn({
      history: [
        { role: "ROLE_USER", parts: [{ text: "go" }] },
        { role: "ROLE_AGENT", parts: [], metadata: { [TOOL]: { toolCallId: "c1", name: "load_skill", phase: "started", args: "{}" } } },
        { role: "ROLE_AGENT", parts: [], metadata: { [TOOL]: { toolCallId: "c1", name: "load_skill", phase: "completed", result: "ok", ...completedMeta } } },
      ],
    });

  it("restores the server-measured duration the end frame carries", () => {
    const assistant = messagesFromDurableTurn(withTools({ durationMs: 1234 })).find((m) => m.role === "assistant");
    expect(assistant?.toolCalls?.[0].durationMs).toBe(1234);
  });

  it("shows NO duration — never a fake 0ms — when the stored frame carries none", () => {
    const assistant = messagesFromDurableTurn(withTools({})).find((m) => m.role === "assistant");
    expect(assistant?.toolCalls?.[0].status).toBe("done");
    expect(assistant?.toolCalls?.[0].durationMs).toBeUndefined();
  });
});

describe("a cached chat behind the server reconciles on reload (another client's turns)", () => {
  // Browser B cached chat X (here: its first turn), then browser A ran more turns in X.
  // B's non-empty local copy used to win forever: every reload skipped the session, and
  // the later turns never showed, though the server had them.
  const first = turn({ task_id: "task-a", history: [{ role: "ROLE_USER", parts: [{ text: "first" }] }], text: "one", artifacts: [{ parts: [{ text: "one" }] }] });
  const second = turn({ task_id: "task-b", history: [{ role: "ROLE_USER", parts: [{ text: "second" }] }], text: "two", artifacts: [{ parts: [{ text: "two" }] }] });
  const stopped = turn({
    task_id: "task-c",
    state: "TASK_STATE_CANCELED",
    status: { state: "TASK_STATE_CANCELED" },
    history: [{ role: "ROLE_USER", parts: [{ text: "third" }] }],
    text: "",
    artifacts: [],
  });
  // The first turn as THIS browser rendered it live — local ids, richer than the server's.
  const liveFirst: ChatMessage[] = [
    { id: "u-local", role: "user", content: "first", status: "done" },
    { id: "a-local", role: "assistant", content: "one", status: "done", taskId: "task-a", parts: [{ kind: "text", text: "one" }] },
  ];
  const cached = (messages: ChatMessage[], extra: Partial<ChatSession> = {}): ChatSession =>
    ({ id: "chat-x", title: "first", messages, createdAt: 1, updatedAt: 1, ...extra }) as ChatSession;
  const indexed = (count: number): DurableChatSession => ({ ...summary("chat-x"), turn_count: count });

  it("is behind only when the server counts more turns than the copy holds or last reconciled", () => {
    expect(localTurnIds(liveFirst)).toEqual(new Set(["task-a"]));
    expect(isBehindServer(cached(liveFirst), indexed(1))).toBe(false);
    expect(isBehindServer(cached(liveFirst), indexed(3))).toBe(true);
    // Reconciled against 3 already (a count it can never match locally): not fetched again…
    expect(isBehindServer(cached(liveFirst, { serverTurnCount: 3 }), indexed(3))).toBe(false);
    // …until the server records yet another turn.
    expect(isBehindServer(cached(liveFirst, { serverTurnCount: 3 }), indexed(4))).toBe(true);
    // No durable turn of its own (a send that never got a task): nothing to anchor on.
    expect(isBehindServer(cached([{ id: "u", role: "user", content: "x", status: "done" }]), indexed(2))).toBe(false);
  });

  it("is behind when the server's newest turn is one the copy never held, whatever the count", () => {
    // The copy remembers turns the store has swept (24h retention): 3 local turns against
    // 2 durable ones reads "not behind" by count while the newest durable turn is missing.
    const three: ChatMessage[] = [
      ...liveFirst,
      { id: "a-old-1", role: "assistant", content: "x", status: "done", taskId: "task-swept-1" },
      { id: "a-old-2", role: "assistant", content: "y", status: "done", taskId: "task-swept-2" },
    ];
    const newest = (id: string): DurableChatSession => ({ ...indexed(2), last_task_id: id });
    expect(isBehindServer(cached(three), indexed(2))).toBe(false);
    expect(isBehindServer(cached(three), newest("task-b"))).toBe(true);
    // Holding the newest turn: in step.
    expect(isBehindServer(cached(three), newest("task-a"))).toBe(false);
    // Already reconciled against that newest turn (it drew nothing new): not re-read.
    expect(isBehindServer(cached(three, { serverLastTaskId: "task-b" }), newest("task-b"))).toBe(false);
    // Still nothing to anchor on without a durable turn of its own.
    expect(isBehindServer(cached([{ id: "u", role: "user", content: "x", status: "done" }]), newest("task-b"))).toBe(false);
  });

  it("a reconcile records the newest turn it was read against, even when it drew nothing", () => {
    const session = chatStore.createSession();
    chatStore.updateMessages(session.id, liveFirst);
    const read = chatStore.captureHydrationEligibility(session.id, { behind: true });
    chatStore.reconcileSessions([{ token: read!, messages: null, serverTurnCount: 1, serverLastTaskId: "task-b" }]);
    const after = chatStore.getSnapshot().sessions.find((s) => s.id === session.id);
    expect(after?.serverLastTaskId).toBe("task-b");
    expect(after?.messages).toHaveLength(2);
    chatStore.deleteSession(session.id);
  });

  it("adds the server turns after the newest local one, keeping the local render as it is", () => {
    const next = reconcileServerTurns(liveFirst, [first, second, stopped], null);
    if (!next || next === "retry") throw new Error("expected a reconciled transcript");
    expect(next.slice(0, 2)).toEqual(liveFirst);
    expect(next.slice(2).map((message) => [message.role, message.content, message.status, message.taskId])).toEqual([
      ["user", "second", "done", undefined],
      ["assistant", "two", "done", "task-b"],
      ["user", "third", "done", undefined],
      ["assistant", "", "done", "task-c"],
    ]);
    expect(next[5].stopped).toBe(true);
  });

  it("changes nothing when the server has no turn after the copy's newest", () => {
    // An OLDER server turn the copy lacks (regenerated away here) is local intent.
    const older = turn({ task_id: "task-old" });
    expect(reconcileServerTurns(liveFirst, [older, first], null)).toBeNull();
    // No local turn the server knows: nothing to anchor on.
    expect(reconcileServerTurns(liveFirst, [second], null)).toBeNull();
  });

  it("redraws a turn this copy only held as a running SNAPSHOT from the server's finished copy", () => {
    // B hydrated chat X while A's first turn was still running, then never mounted it.
    const running = turn({ ...first, state: "TASK_STATE_WORKING", status: { state: "TASK_STATE_WORKING" }, text: "on", artifacts: [{ parts: [{ text: "on" }] }] });
    const snapshot = messagesFromDurableTurn(running);
    expect(snapshot[1].durableSnapshotFallback).toBe(true);
    const next = reconcileServerTurns(snapshot, [first, second], null);
    if (!next || next === "retry") throw new Error("expected a reconciled transcript");
    expect(next.map((message) => [message.id, message.content, message.status])).toEqual([
      ["durable-task-a-user", "first", "done"],
      ["durable-task-a-assistant", "one", "done"],
      ["durable-task-b-user", "second", "done"],
      ["durable-task-b-assistant", "two", "done"],
    ]);
    expect(next.some((message) => message.durableSnapshotFallback)).toBe(false);
  });

  it("adds a turn still running elsewhere as the reattachable live bubble", () => {
    const running = turn({ ...second, state: "TASK_STATE_WORKING", status: { state: "TASK_STATE_WORKING" } });
    const next = reconcileServerTurns(liveFirst, [first, running], "task-b");
    if (!next || next === "retry") throw new Error("expected a reconciled transcript");
    expect(next[next.length - 1]).toMatchObject({ role: "assistant", status: "streaming", taskId: "task-b", durableSnapshotFallback: true });
  });

  it("leaves a copy whose own turn is still live to its reattach (retried next boot)", () => {
    const streaming: ChatMessage[] = [liveFirst[0], { ...liveFirst[1], status: "streaming" }];
    // The server reports task-a as its LIVE turn: the local stream / reattach owns the bubble.
    const running = turn({ ...first, state: "TASK_STATE_WORKING", status: { state: "TASK_STATE_WORKING" } });
    expect(reconcileServerTurns(streaming, [running, second], "task-a")).toBe("retry");
    // An older server that cannot say what is live gets the same caution, even when its
    // rows read terminal — only an explicit marking may settle a streaming bubble.
    expect(reconcileServerTurns(streaming, [first, second], undefined)).toBe("retry");
  });

  it("boot re-reads a behind session and commits the reconcile with the server's count", async () => {
    const local = cached(liveFirst);
    vi.spyOn(chatStore, "getSnapshot").mockReturnValue({ sessions: [local], sessionStatusMap: {} } as never);
    vi.spyOn(chatStore, "captureHydrationEligibility").mockImplementation((id, opts) =>
      ({ sessionId: id, localSession: local, behind: opts?.behind }),
    );
    const hydrate = vi.spyOn(chatStore, "hydrateSessions").mockImplementation(() => {});
    const reconcile = vi.spyOn(chatStore, "reconcileSessions").mockImplementation(() => {});
    vi.spyOn(api, "chatSessions").mockResolvedValue({ sessions: [indexed(2)] });
    const reads = vi.spyOn(api, "chatSessionTurns").mockResolvedValue({ turns: [first, second], live_task_id: null });

    await hydrateDurableChatSessions();

    expect(reads).toHaveBeenCalledWith("chat-x", SESSION_TURN_LIMIT);
    expect(hydrate).not.toHaveBeenCalled();
    expect(reconcile).toHaveBeenCalledTimes(1);
    const [update] = reconcile.mock.calls[0][0];
    expect(update.serverTurnCount).toBe(2);
    expect(update.serverLastTaskId).toBeUndefined();
    expect(update.messages?.map((message) => message.content)).toEqual(["first", "one", "second", "two"]);
  });

  it("repairs text flushed during Stop without advancing sync past a live turn", async () => {
    const session = chatStore.createSession();
    chatStore.updateMessages(session.id, [
      liveFirst[0],
      { ...liveFirst[1], stopped: true, content: "", parts: [{ kind: "tools", ids: ["call"] }],
        toolCalls: [{ id: "call", name: "tool", input: "", status: "done" }] },
      { id: "live", taskId: second.task_id, role: "assistant", content: "", paused: true, status: "streaming" },
    ]);
    const paused = turn({ ...second, state: "TASK_STATE_INPUT_REQUIRED" });
    vi.spyOn(api, "chatSessions").mockResolvedValue({ sessions: [{ ...indexed(3), session_id: session.id }] });
    vi.spyOn(api, "chatSessionTurns").mockResolvedValue({ turns: [first, paused, stopped], live_task_id: second.task_id });
    try {
      await hydrateDurableChatSessions();
      const current = chatStore.getSnapshot().sessions.find(s => s.id === session.id)!;
      expect(current.messages[1].content).toBe("one");
      expect(current.messages[2].paused).toBe(true);
      expect(current.serverTurnCount).toBeUndefined();
    } finally {
      chatStore.deleteSession(session.id);
    }
  });

  it("places missed replies before the next prompt and its early steer, unless rewound locally", () => {
    const local: ChatMessage[] = [
      ...liveFirst,
      { id: "u3", role: "user", status: "done", content: "third" },
      { id: "steer", role: "user", status: "done", content: "also" },
      { id: "a3", role: "assistant", status: "done", taskId: "task-c", content: "three" },
    ];
    const server = [first, { ...second, rewound: false }, stopped];
    const restored = reconcileServerTurns(local, server, null);
    expect(Array.isArray(restored) && restored.map(m => m.content)).toEqual([
      "first", "one", "second", "two", "third", "also", "three",
    ]);
    expect(reconcileServerTurns(local, server, null, [second.task_id])).toBeNull();
  });

  it("keeps rewound turns out after a new visible send and a phone reply", () => {
    const local: ChatMessage[] = [
      ...liveFirst,
      { id: "u3", role: "user", status: "done", content: "third" },
      { id: "a3", role: "assistant", status: "done", taskId: "task-c", content: "three" },
    ];
    for (const rewound of [true, undefined]) {
      const reconciled = reconcileServerTurns(local, [
        first, { ...second, rewound }, stopped, turn({ task_id: "task-d" }),
      ], null);
      expect(Array.isArray(reconciled) && reconciled.map(m => m.content)).toEqual([
        "first", "one", "third", "three", "How do I ship this?", "answer",
      ]);
    }
  });

  it("syncs missed turns before and after a stopped tool call in an open chat", async () => {
    const session = chatStore.createSession();
    const call = { id: "lookup", name: "lookup", input: "", status: "done" as const, stopped: true };
    const local: ChatMessage[] = [
      ...liveFirst,
      { id: "local-question", role: "user", status: "done", content: "third" },
      { id: "local-stop", role: "assistant", status: "done", taskId: "task-c", stopped: true, content: "",
        parts: [{ kind: "tools", ids: [call.id] }], toolCalls: [call] },
    ];
    chatStore.updateMessages(session.id, local);
    const phone = turn({ task_id: "task-d", history: [{ role: "ROLE_USER", parts: [{ text: "phone" }] }] });
    vi.spyOn(api, "chatSessions").mockResolvedValue({ sessions: [{ ...indexed(4), session_id: session.id, last_task_id: phone.task_id }] });
    vi.spyOn(api, "chatSessionTurns").mockResolvedValue({ turns: [first, { ...second, rewound: false }, stopped, phone], live_task_id: null });
    try {
      await hydrateDurableChatSessions();
      await hydrateDurableChatSessions();
      const current = chatStore.getSnapshot().sessions.find((s) => s.id === session.id)!;
      expect(current.messages.map((m) => m.content)).toEqual(["first", "one", "second", "two", "third", "", "phone", "answer"]);
      expect(current.messages[5]).toEqual({ ...local[3], confirmedEmptyStop: true });
      expect(needsDurableHydration(current)).toBe(false);
    } finally {
      chatStore.deleteSession(session.id);
    }
  });

  it("the store adopts the reconcile only while the session is the copy that was read", () => {
    const session = chatStore.createSession();
    chatStore.updateMessages(session.id, liveFirst);
    const read = chatStore.captureHydrationEligibility(session.id, { behind: true });
    if (!read) throw new Error("a non-empty session is eligible for a behind reconcile");
    const messages = reconcileServerTurns(liveFirst, [first, second], null);
    if (!messages || messages === "retry") throw new Error("expected a reconciled transcript");

    // A local edit after the read (a send, a reattach settling a turn) vetoes it.
    chatStore.updateMessages(session.id, [...liveFirst]);
    chatStore.reconcileSessions([{ token: read, messages, serverTurnCount: 2 }]);
    expect(chatStore.getSnapshot().sessions.find((s) => s.id === session.id)?.messages).toHaveLength(2);

    const fresh = chatStore.captureHydrationEligibility(session.id, { behind: true });
    chatStore.reconcileSessions([{ token: fresh!, messages, serverTurnCount: 2 }]);
    const after = chatStore.getSnapshot().sessions.find((s) => s.id === session.id);
    expect(after?.messages.map((message) => message.content)).toEqual(["first", "one", "second", "two"]);
    expect(after?.serverTurnCount).toBe(2);
    chatStore.deleteSession(session.id);
  });
});

describe("a server turn that finished while the console was away (bd-wk4ti)", () => {
  // The first turn as this browser rendered it, and the live preview ServerTurnWatch folded
  // for a server-started second turn: streaming, with the turn's task id and the
  // deterministic `server-turn-<task>` id. The bus events that settle the preview were
  // missed, so it would spin forever while the turn's durable copy landed BESIDE it.
  const liveFirst: ChatMessage[] = [
    { id: "u-local", role: "user", content: "first", status: "done" },
    { id: "a-local", role: "assistant", content: "one", status: "done", taskId: "task-a", parts: [{ kind: "text", text: "one" }] },
  ];
  const first = turn({ task_id: "task-a", history: [{ role: "ROLE_USER", parts: [{ text: "first" }] }], text: "one", artifacts: [{ parts: [{ text: "one" }] }] });
  // A server-fired turn: its opening user frame carries the origin, so no prompt bubble.
  const second = turn({
    task_id: "task-b",
    history: [{ role: "ROLE_USER", parts: [{ text: "[background report]" }], metadata: { origin: "background-resume" } }],
    text: "two",
    artifacts: [{ parts: [{ text: "two" }] }],
  });
  const preview = (over: Partial<ChatMessage> = {}): ChatMessage => ({
    id: "server-turn-task-b",
    role: "assistant",
    content: "",
    parts: [],
    toolCalls: [],
    status: "streaming",
    taskId: "task-b",
    ...over,
  });
  const cached = (messages: ChatMessage[]): ChatSession =>
    ({ id: "chat-x", title: "first", messages, createdAt: 1, updatedAt: 1 }) as ChatSession;

  it("reconciles a streaming placeholder plus its terminal server turn to ONE finalized bubble", () => {
    const next = reconcileServerTurns([...liveFirst, preview()], [first, second], null);
    if (!next || next === "retry") throw new Error("expected a reconciled transcript");
    const bubbles = next.filter((message) => message.role === "assistant" && message.taskId === "task-b");
    expect(bubbles).toHaveLength(1);
    expect(bubbles[0]).toMatchObject({ status: "done", content: "two" });
    expect(next.some((message) => message.status === "streaming")).toBe(false);
    expect(next.slice(0, 2)).toEqual(liveFirst); // the first turn keeps its local render
  });

  it("finalizes only the stranded live half when the turn also has locally rendered bubbles", () => {
    const frozen: ChatMessage = { id: "server-turn-task-b:before:s1", role: "assistant", content: "so far", status: "done", taskId: "task-b", splitOf: "server-turn-task-b" };
    const next = reconcileServerTurns([...liveFirst, frozen, preview({ content: "and then" })], [first, second], null);
    if (!next || next === "retry") throw new Error("expected a reconciled transcript");
    expect(next.filter((message) => message.taskId === "task-b").map((message) => [message.id, message.content, message.status])).toEqual([
      ["server-turn-task-b:before:s1", "so far", "done"],
      ["server-turn-task-b", "and then", "done"],
    ]);
  });

  it("drops an empty preview that never learned its task id once the server reports nothing live", () => {
    const orphan: ChatMessage = { id: "server-turn-chat-x", role: "assistant", content: "", parts: [], toolCalls: [], status: "streaming" };
    const next = reconcileServerTurns([...liveFirst, orphan], [first, second], null);
    if (!next || next === "retry") throw new Error("expected a reconciled transcript");
    expect(next.some((message) => message.id === "server-turn-chat-x")).toBe(false);
    expect(next.some((message) => message.status === "streaming")).toBe(false);
    expect(next.filter((message) => message.role === "assistant").map((message) => message.content)).toEqual(["one", "two"]);
    // …but not while the server still runs a turn here: the preview may be its live view.
    expect(reconcileServerTurns([...liveFirst, orphan], [first], "task-b")).toBeNull();
  });

  it("flags the index's newest turn still shown streaming, and nothing else", () => {
    const newest = (id?: string): DurableChatSession => ({ ...summary("chat-x"), turn_count: 2, ...(id ? { last_task_id: id } : {}) });
    expect(hasStaleStreamingTurn(cached([...liveFirst, preview()]), newest("task-b"))).toBe(true);
    expect(hasStaleStreamingTurn(cached([...liveFirst, preview({ status: "done" })]), newest("task-b"))).toBe(false);
    // Parked on the operator is not stranded; an index without a newest id cannot vouch.
    expect(hasStaleStreamingTurn(cached([...liveFirst, preview({ paused: true })]), newest("task-b"))).toBe(false);
    expect(hasStaleStreamingTurn(cached([...liveFirst, preview()]), newest())).toBe(false);
  });

  it("boot re-reads the session (isBehindServer says in step) and finalizes the placeholder", async () => {
    const local = cached([...liveFirst, preview()]);
    expect(isBehindServer(local, { ...summary("chat-x"), turn_count: 2, last_task_id: "task-b" })).toBe(false);
    vi.spyOn(chatStore, "getSnapshot").mockReturnValue({ sessions: [local], sessionStatusMap: {} } as never);
    vi.spyOn(chatStore, "captureHydrationEligibility").mockImplementation((id, opts) =>
      ({ sessionId: id, localSession: local, behind: opts?.behind }),
    );
    const reconcile = vi.spyOn(chatStore, "reconcileSessions").mockImplementation(() => {});
    vi.spyOn(api, "chatSessions").mockResolvedValue({ sessions: [{ ...summary("chat-x"), turn_count: 2, last_task_id: "task-b" }] });
    vi.spyOn(api, "chatSessionTurns").mockResolvedValue({ turns: [first, second], live_task_id: null });

    await hydrateDurableChatSessions();

    expect(reconcile).toHaveBeenCalledTimes(1);
    const [update] = reconcile.mock.calls[0][0];
    const bubbles = (update.messages ?? []).filter((message: ChatMessage) => message.taskId === "task-b");
    expect(bubbles).toHaveLength(1);
    expect(bubbles[0]).toMatchObject({ status: "done", content: "two" });
  });
});

describe("the server-authoritative idle render does not clobber a turn that armed mid-hydration (review rounds 1–2)", () => {
  // hydrateDurableChatSessions captures the started-epoch baseline BEFORE issuing the index
  // request, but applies its idle snapshot only at the END — after the request resolves AND the
  // per-session turn fetches await. A `turn.started` arming a session during EITHER window is
  // newer than the baseline and must survive the stale idle render (bd-0ad5v): the index request
  // in flight (round 2 — a baseline read after the request would fold the start in and wipe a
  // live turn), or the per-session turn fetches (round 1). One behaviour, two windows.
  afterEach(() => resetServerTurns());

  const arm = (sessionId: string) => {
    noteTurnStarted(sessionId, labelForOrigin("scheduler"));
    chatStore.setServerTurnControl({
      sessionId,
      taskId: "task-live",
      origin: "scheduler",
      trigger: "scheduler",
      controllable: true,
      operatorControllable: true,
    });
  };

  it.each([
    { window: "the index request is in flight (round 2)", armIn: "index" as const },
    { window: "the per-session turn fetches run (round 1)", armIn: "turns" as const },
  ])("keeps the indicator and composer lock when a turn.started arrives while $window", async ({ armIn }) => {
    resetServerTurns();
    // Distinct per case: deleteSession tombstones the id, which would skip hydration of a reused id.
    const sessionId = `chat-race-${armIn}`;
    const idle: DurableChatSession = {
      session_id: sessionId,
      last_updated: "2026-08-20T12:00:00Z",
      turn_count: 1,
      status: "idle",
      live_task_id: null,
    };
    vi.spyOn(api, "chatSessions").mockImplementation(async (_limit, opts = {}) => {
      if (opts.parked) return { sessions: [] };
      if (armIn === "index") arm(sessionId); // the start reaches the browser before this response is processed
      return { sessions: [idle] };
    });
    vi.spyOn(api, "chatSessionTurns").mockImplementation(async () => {
      if (armIn === "turns") arm(sessionId); // ServerTurnWatch arms it while we fetch its turns
      return {
        turns: [turn({ task_id: "task-live", state: "TASK_STATE_WORKING", status: { state: "TASK_STATE_WORKING" } })],
        live_task_id: "task-live",
      };
    });

    try {
      await hydrateDurableChatSessions();
      // The idle snapshot predates the live turn, so the render leaves both producers in place —
      // no spinner is lost, and the next send still routes to the live turn as a steer.
      expect(serverTurnLabel(sessionId)).not.toBeNull();
      expect(chatStore.getSnapshot().serverTurnControls[sessionId]).toBeDefined();
    } finally {
      chatStore.deleteSession(sessionId);
    }
  });
});

describe("room replies survive a rebuild from durable turns", () => {
  const ROOM = "application/vnd.protolabs.room-v1+json";
  const REPLY = "Reading first.\n\nDone. All pass.";
  const timeline = [
    { type: "text", text: "Reading first." },
    { type: "tool", id: "t1", name: "Read calc.py", kind: "read", status: "completed" },
    { type: "text", text: "Done. All pass." },
  ];
  const room = (data: Record<string, unknown>) => ({ role: "ROLE_AGENT", parts: [{ data, metadata: { mimeType: ROOM } }] });

  it("an `@` address rebuilds as the participant's bubble — byline, tool timeline, no restated answer", () => {
    const messages = messagesFromDurableTurn(
      turn({
        text: REPLY,
        artifacts: [{ parts: [{ text: REPLY }] }],
        history: [
          { role: "ROLE_USER", parts: [{ text: "@claude-code add clamp" }] },
          room({ author: "claude-code", from: "operator", text: REPLY, ok: true, in_answer: true, timeline }),
        ],
      }),
    );
    const replies = messages.filter((m) => m.author?.name === "claude-code");
    expect(replies).toHaveLength(1);
    expect(replies[0].parts?.map((p) => p.kind)).toEqual(["text", "tools", "text"]);
    expect(replies[0].toolCalls?.[0]).toMatchObject({ name: "Read calc.py", status: "done", delegated: { kind: "read" } });
    // The stored answer only restates the bubble: it lands nowhere else.
    const restated = messages.filter((m) => !m.author && m.role === "assistant" && m.content.includes("All pass"));
    expect(restated).toEqual([]);
  });

  it("a lead's delegation rebuilds as ask → reply → the lead's own answer", () => {
    const messages = messagesFromDurableTurn(
      turn({
        text: "The lead's summary.",
        artifacts: [{ parts: [{ text: "The lead's summary." }] }],
        history: [
          { role: "ROLE_USER", parts: [{ text: "get clamp added" }] },
          room({ id: "run-1", addressed_to: "claude-code", text: "add clamp", summary: "Add clamp", ok: true }),
          room({ author: "claude-code", from: "assistant", text: REPLY, ok: true, timeline }),
        ],
      }),
    );
    expect(messages.map((m) => m.addressedTo ?? m.author?.name ?? m.role)).toEqual([
      "user",
      "claude-code",
      "claude-code",
      "assistant",
    ]);
    expect(messages[2].parts?.some((p) => p.kind === "tools")).toBe(true);
    expect(messages[3].content).toBe("The lead's summary.");
  });

  it("a drained background turn read after its live bubbles landed shows each room frame once", () => {
    // The live bus showed projectManager's reply and the lead's next ask under their wire ids;
    // a later read draws the same frames from the durable turn. One bubble per frame, not two.
    const local: ChatMessage[] = [
      { id: "u1", role: "user", content: "go ahead", status: "done" },
      { id: "a1", role: "assistant", content: "Told it to go ahead.", status: "done", taskId: "task-a" },
      { id: "background-room-bg-1", role: "assistant", content: "Both cards are ready.", author: { name: "projectManager" }, status: "done" },
      { id: "background-ask-run-1", role: "assistant", content: "Dec 13 result.", addressedTo: "projectManager", status: "done" },
    ];
    const drained = turn({
      task_id: "task-bg",
      text: "Both cards are ready, and building.",
      artifacts: [{ parts: [{ text: "Both cards are ready, and building." }] }],
      history: [
        room({ id: "bg-1", author: "projectManager", from: "assistant", text: "Both cards are ready.", ok: true }),
        room({ id: "run-1", addressed_to: "projectManager", text: "Dec 13 result.", summary: "Dec 13", background: true, job_id: "bg-2", ok: true }),
      ],
    });
    const next = reconcileServerTurns(local, [turn({ task_id: "task-a" }), drained], null);
    if (!next || next === "retry") throw new Error("expected a reconciled transcript");
    const count = (text: string) => next.filter((m) => m.content === text).length;
    expect(count("Both cards are ready.")).toBe(1);
    expect(count("Dec 13 result.")).toBe(1);
    expect(next[next.length - 1]).toMatchObject({ content: "Both cards are ready, and building.", taskId: "task-bg" });
  });

  it("a turn redrawn over an older rebuild drops the room bubbles that rebuild drew", () => {
    const running = turn({
      task_id: "task-bg",
      state: "TASK_STATE_WORKING",
      status: { state: "TASK_STATE_WORKING" },
      history: [room({ id: "bg-1", author: "projectManager", from: "assistant", text: "Both cards are ready.", ok: true })],
    });
    // A copy written before rebuilt room bubbles took their wire id.
    const old = messagesFromDurableTurn(running).map((m) =>
      m.id === "background-room-bg-1" ? { ...m, id: "durable-task-bg-assistant-room-0" } : m,
    );
    const done = turn({ ...running, state: "TASK_STATE_COMPLETED", status: { state: "TASK_STATE_COMPLETED" }, text: "ok", artifacts: [{ parts: [{ text: "ok" }] }] });
    const next = reconcileServerTurns(old, [done], null);
    if (!next || next === "retry") throw new Error("expected a reconciled transcript");
    expect(next.filter((m) => m.content === "Both cards are ready.")).toHaveLength(1);
  });

  it("a failed participant reply rebuilds as failed, as it read live", () => {
    const messages = messagesFromDurableTurn(
      turn({ history: [room({ id: "bg-9", author: "projectManager", from: "assistant", text: "(failed: timeout)", ok: false })] }),
    );
    expect(messages.find((m) => m.id === "background-room-bg-9")?.status).toBe("error");
  });
});


describe("decision identity in durable history", () => {
  const decision = (id?: string) => ({
    role: "ROLE_AGENT",
    parts: [{ data: { kind: "decision", question: "Ship?", options: ["Ship", "Wait"], ...(id ? { decision_id: id } : {}) }, metadata: { mimeType: "application/vnd.protolabs.hitl-v1+json" } }],
  });

  it.each([false, true])("keeps the historical decision on its assistant across continuation (hidden=%s)", (hidden) => {
    const messages = messagesFromDurableTurn(turn({ history: [
      { role: "ROLE_USER", parts: [{ text: "Release" }] },
      { role: "ROLE_AGENT", parts: [], metadata: { [TOOL]: { toolCallId: "decision-tool", name: "request_decision", phase: "started", args: "{}" } } },
      decision("ledger-original"),
      decision("ledger-original"),
      { role: "ROLE_USER", parts: [{ text: "Ship" }], metadata: { hitl_resume: true, hidden } },
    ] }));
    const identified = messages.filter((m) => m.decisionId);
    expect(identified).toHaveLength(1);
    expect(identified[0]).toMatchObject({ role: "assistant", decisionId: "ledger-original", status: "done" });
    expect(identified[0].toolCalls?.[0]).toMatchObject({ id: "decision-tool", status: "done" });
    expect(messages.filter((m) => m.role === "user").map((m) => m.content)).toEqual(hidden ? ["Release"] : ["Release", "Ship"]);
    expect(messages[messages.length - 1]?.content).toBe("answer");
  });

  it("retains a decision-only pause before a visible continuation", () => {
    const messages = messagesFromDurableTurn(turn({ history: [
      { role: "ROLE_USER", parts: [{ text: "Release" }] },
      decision("ledger-no-tool"),
      { role: "ROLE_USER", parts: [{ text: "Ship" }], metadata: { hitl_resume: true } },
    ] }));
    expect(messages.map((m) => [m.role, m.decisionId, m.content])).toEqual([
      ["user", undefined, "Release"],
      ["assistant", "ledger-no-tool", ""],
      ["user", undefined, "Ship"],
      ["assistant", undefined, "answer"],
    ]);
  });

  it("restores a parked decision in a fresh session and leaves legacy ids absent", async () => {
    vi.spyOn(chatStore, "getSnapshot").mockReturnValue({ sessions: [] } as never);
    const commit = vi.spyOn(chatStore, "hydrateSessions").mockImplementation(() => {});
    vi.spyOn(api, "chatSessions").mockResolvedValue({ sessions: [summary()] });
    vi.spyOn(api, "chatSessionTurns").mockResolvedValue({ turns: [turn({
      state: "TASK_STATE_INPUT_REQUIRED",
      status: { state: "TASK_STATE_INPUT_REQUIRED", message: decision("ledger-cold") },
      history: [decision("ledger-cold")],
    })] });
    await hydrateDurableChatSessions();
    expect(commit).toHaveBeenCalledTimes(1);
    const restored = commit.mock.calls[0][0][0].messages;
    expect(restored[restored.length - 1]).toMatchObject({
      decisionId: "ledger-cold", role: "assistant", status: "streaming", paused: true,
    });
    const legacy = messagesFromDurableTurn(turn({ history: [decision()] }));
    expect(legacy[legacy.length - 1]?.decisionId).toBeUndefined();
    expect(legacy[legacy.length - 1]?.content).toBe("answer");
  });

  it.each(["completed", "input-required"])("keeps a recorded identity when later %s wire omits it", (state) => {
    const messages = messagesFromDurableTurn(turn({
      state,
      status: { state, message: decision() },
      history: [decision("ledger-recorded"), decision()],
    }));
    const assistant = messages[messages.length - 1];
    expect(assistant).toMatchObject({
      role: "assistant", decisionId: "ledger-recorded", content: "answer",
      status: state === "completed" ? "done" : "streaming",
    });
    expect(assistant.paused).toBe(state === "input-required" ? true : undefined);
    expect(messages.filter((message) => message.decisionId)).toHaveLength(1);
  });
});


it("hydrates checkpoint-only Home notices and preserves them across refresh failures", async () => {
  const id = "chat-home-checkpoint";
  const entry = {
    id: "home-entry-notice-1", content: "[Home entry: notify]\nFleet member sol stopped",
    additional_kwargs: {
      protoagent_home_entry: { kind: "notify", importance: "high", source: "fleet-health", notice_id: "notice-1" },
      protoagent_sent_at: "2026-11-19T12:00:00Z",
    },
  };
  vi.mocked(api.homeEntries).mockResolvedValue({ session_id: id, entries: [entry] });
  vi.spyOn(api, "chatSessions").mockResolvedValue({ sessions: [{ ...summary(id), title: "Home", turn_count: 0 }] });
  vi.spyOn(api, "chatSessionTurns").mockResolvedValue({ turns: [] });
  await hydrateDurableChatSessions();
  const messages = () => chatStore.getSnapshot().sessions.find((s) => s.id === id)!.messages;
  // The Home read is merged when it lands; hydration itself never waits for it.
  await vi.waitFor(() => expect(messages()).toEqual([expect.objectContaining({
    id: entry.id, content: entry.content, home: entry.additional_kwargs.protoagent_home_entry,
    createdAt: Date.parse(entry.additional_kwargs.protoagent_sent_at),
  })]));
  await hydrateDurableChatSessions();
  await Promise.resolve();
  expect(messages()).toHaveLength(1);
  vi.mocked(api.homeEntries).mockRejectedValue(new Error("offline"));
  await hydrateDurableChatSessions({ full: true });
  await Promise.resolve();
  expect(messages()).toHaveLength(1);
});

it("hydrates the session list and transcripts while the Home entries read hangs", async () => {
  const id = "chat-home-hung";
  let release!: (value: Awaited<ReturnType<typeof api.homeEntries>>) => void;
  vi.mocked(api.homeEntries).mockReturnValue(new Promise((resolve) => { release = resolve; }));
  const index = vi.spyOn(api, "chatSessions").mockResolvedValue({ sessions: [{ ...summary(id), title: "Home", turn_count: 0 }] });
  vi.spyOn(api, "chatSessionTurns").mockResolvedValue({ turns: [] });
  // Resolves with the Home read still out: the index request was issued and the tab added.
  await hydrateDurableChatSessions();
  expect(index).toHaveBeenCalled();
  const session = () => chatStore.getSnapshot().sessions.find((s) => s.id === id);
  expect(session()).toBeDefined();
  expect(session()!.messages.some((message) => message.home)).toBe(false);
  // The late answer still merges into the session that hydration added.
  release({
    session_id: id,
    entries: [{
      id: "home-entry-late", content: "Fleet member sol stopped",
      additional_kwargs: { protoagent_home_entry: { kind: "notify", importance: "high", source: "fleet-health", notice_id: "late" } },
    }],
  });
  await vi.waitFor(() => expect(session()!.messages.map((m) => m.id)).toContain("home-entry-late"));
});

it("merges a new Home entry at its own time, above a later message the console already holds", async () => {
  const id = "chat-home-order";
  const at = (clock: string) => Date.parse(`2026-11-19T${clock}Z`);
  vi.spyOn(api, "chatSessions").mockResolvedValue({ sessions: [{ ...summary(id), title: "Home", turn_count: 0 }] });
  vi.spyOn(api, "chatSessionTurns").mockResolvedValue({ turns: [] });
  await hydrateDurableChatSessions();
  chatStore.updateMessages(id, [
    { id: "u-early", role: "user", content: "morning", status: "done", createdAt: at("09:00:00") },
    { id: "u-late", role: "user", content: "what stopped?", status: "done", createdAt: at("10:10:00") },
  ]);
  vi.mocked(api.homeEntries).mockResolvedValue({
    session_id: id,
    entries: [{
      id: "home-entry-1005", content: "Fleet member sol stopped",
      additional_kwargs: {
        protoagent_home_entry: { kind: "notify", importance: "high", source: "fleet-health", notice_id: "n-1005" },
        protoagent_sent_at: "2026-11-19T10:05:00Z",
      },
    }],
  });
  await hydrateDurableChatSessions();
  const ids = () => chatStore.getSnapshot().sessions.find((s) => s.id === id)!.messages.map((m) => m.id);
  await vi.waitFor(() => expect(ids()).toEqual(["u-early", "home-entry-1005", "u-late"]));
  // A re-read refreshes the held entry in place: no duplicate and no move.
  await hydrateDurableChatSessions();
  await Promise.resolve();
  expect(ids()).toEqual(["u-early", "home-entry-1005", "u-late"]);
});

describe("placeHomeEntries", () => {
  const msg = (id: string, createdAt?: number): ChatMessage => ({ id, role: "user", content: id, status: "done", createdAt });
  const ids = (list: ChatMessage[]) => list.map((message) => message.id);

  it("orders several new entries by time among the held messages", () => {
    const held = [msg("a", 10), msg("b", 30), msg("c", 50)];
    expect(ids(placeHomeEntries(held, [msg("h40", 40), msg("h20", 20), msg("h60", 60)])))
      .toEqual(["a", "h20", "b", "h40", "c", "h60"]);
    expect(ids(held)).toEqual(["a", "b", "c"]);
  });

  it("keeps an untimed send with the timed reply below it", () => {
    // A hydrated operator send carries no time; its reply does. The entry goes above the pair.
    expect(ids(placeHomeEntries([msg("a", 10), msg("send"), msg("reply", 30)], [msg("h20", 20)])))
      .toEqual(["a", "h20", "send", "reply"]);
  });

  it("appends an entry with no recorded time, and one newer than every held message", () => {
    expect(ids(placeHomeEntries([msg("a", 10), msg("tail")], [msg("untimed"), msg("h20", 20)])))
      .toEqual(["a", "tail", "h20", "untimed"]);
  });
});
