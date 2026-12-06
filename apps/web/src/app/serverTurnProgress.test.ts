// @vitest-environment node
import { describe, expect, it } from "vitest";

import type { ChatMessage } from "../lib/types";
import {
  applyProgressFrame,
  isLiveServerTurn,
  liveMessageId,
  parseProgress,
  type ProgressFrame,
} from "./serverTurnProgress";

const text = (t: string, taskId = "task-1"): ProgressFrame => ({
  session: "s1",
  taskId,
  kind: "text",
  text: t,
});
const tool = (
  id: string,
  name: string,
  done = false,
  output = "",
  error = false,
  taskId = "task-1",
): ProgressFrame => ({ session: "s1", taskId, kind: "tool", done, id, name, output, error });
const room = (id: string, author: string, text: string): ProgressFrame => ({
  session: "s1",
  taskId: "task-1",
  kind: "room",
  id,
  author,
  text,
  ok: true,
});

describe("parseProgress", () => {
  it("reads a text frame", () => {
    expect(parseProgress({ session_id: "s1", task_id: "t", phase: "text", text: "hi" })).toEqual({
      session: "s1",
      taskId: "t",
      kind: "text",
      text: "hi",
    });
  });

  it("reads a tool frame and marks tool_end done", () => {
    const f = parseProgress({
      session_id: "s1",
      task_id: "t",
      phase: "tool_end",
      tool: "roll_block",
      tool_call_id: "tc1",
      output: "3 dice",
    });
    expect(f).toMatchObject({ kind: "tool", done: true, id: "tc1", name: "roll_block", output: "3 dice" });
  });

  it("drops a frame with no session — there is no bubble to grow", () => {
    expect(parseProgress({ task_id: "t", phase: "text", text: "hi" })).toBeNull();
  });

  it("drops empty text rather than appending nothing", () => {
    expect(parseProgress({ session_id: "s1", phase: "text", text: "" })).toBeNull();
  });

  it("drops a tool frame with no id — it could not be correlated start→end", () => {
    // Without an id the end frame can't find its start, so the card would render twice.
    expect(parseProgress({ session_id: "s1", phase: "tool_start", tool: "x" })).toBeNull();
  });

  it("ignores phases it doesn't render", () => {
    expect(parseProgress({ session_id: "s1", phase: "turn_started" })).toBeNull();
    expect(parseProgress({ session_id: "s1", phase: "reasoning", text: "hmm" })).toBeNull();
  });

  it("reads an authored background reply", () => {
    expect(
      parseProgress({
        session_id: "s1",
        task_id: "t",
        phase: "room_reply",
        message_id: "bg-1",
        author: "proto",
        text: "found it",
        ok: true,
      }),
    ).toEqual({
      session: "s1",
      taskId: "t",
      kind: "room",
      id: "bg-1",
      author: "proto",
      text: "found it",
      ok: true,
    });
  });

  it("drops an authored reply without durable identity", () => {
    expect(parseProgress({ session_id: "s1", phase: "room_reply", author: "proto" })).toBeNull();
  });
});

describe("applyProgressFrame", () => {
  it("appends one live message on the first frame", () => {
    const out = applyProgressFrame([], text("Rolling…"));
    expect(out).toHaveLength(1);
    expect(out[0]).toMatchObject({
      id: liveMessageId("task-1", "s1"),
      role: "assistant",
      content: "Rolling…",
      status: "streaming",
      taskId: "task-1",
    });
  });

  it("starts no second copy of a turn a durable read already drew", () => {
    // The chat was opened while this server-fired turn ran: hydration drew it from the
    // server's record. A bus frame for the same task must not open a preview beside it.
    const drawn: ChatMessage = {
      id: "durable-task-1-assistant",
      role: "assistant",
      content: "partial",
      status: "streaming",
      taskId: "task-1",
      durableSnapshotFallback: true,
    };
    expect(applyProgressFrame([drawn], text("more"))).toEqual([drawn]);
    expect(applyProgressFrame([drawn], tool("t1", "fetch_url"))).toEqual([drawn]);
    // Another task's frame still previews as before.
    expect(applyProgressFrame([drawn], text("other", "task-2"))).toHaveLength(2);
  });

  it("grows the SAME message across frames — never a bubble per chunk", () => {
    let msgs: ChatMessage[] = [];
    msgs = applyProgressFrame(msgs, text("Three dice "));
    msgs = applyProgressFrame(msgs, text("and all Push Back."));
    expect(msgs).toHaveLength(1);
    expect(msgs[0].content).toBe("Three dice and all Push Back.");
    expect(msgs[0].parts).toEqual([{ kind: "text", text: "Three dice and all Push Back." }]);
  });

  it("completes the SAME tool card on tool_end instead of adding a second", () => {
    let msgs: ChatMessage[] = [];
    msgs = applyProgressFrame(msgs, tool("tc1", "roll_block"));
    expect(msgs[0].toolCalls?.[0].status).toBe("running");
    msgs = applyProgressFrame(msgs, tool("tc1", "roll_block", true, "Push Back ×3"));
    expect(msgs[0].toolCalls).toHaveLength(1);
    expect(msgs[0].toolCalls?.[0]).toMatchObject({ status: "done", output: "Push Back ×3" });
    expect(msgs[0].parts).toEqual([{ kind: "tools", ids: ["tc1"] }]);
  });

  it("preserves frame-arrival order — narration reads above the tool it preceded", () => {
    let msgs: ChatMessage[] = [];
    msgs = applyProgressFrame(msgs, text("Blitzing the Gnoblar. "));
    msgs = applyProgressFrame(msgs, tool("tc1", "roll_block", true, "Push Back"));
    msgs = applyProgressFrame(msgs, text("Ball secured."));
    expect(msgs[0].parts).toEqual([
      { kind: "text", text: "Blitzing the Gnoblar. " },
      { kind: "tools", ids: ["tc1"] },
      { kind: "text", text: "Ball secured." },
    ]);
  });

  it("groups back-to-back tools into one block", () => {
    let msgs: ChatMessage[] = [];
    msgs = applyProgressFrame(msgs, tool("tc1", "a"));
    msgs = applyProgressFrame(msgs, tool("tc2", "b"));
    expect(msgs[0].parts).toEqual([{ kind: "tools", ids: ["tc1", "tc2"] }]);
  });

  it("marks a failed tool as error", () => {
    const msgs = applyProgressFrame([], tool("tc1", "boom", true, "nope", true));
    expect(msgs[0].toolCalls?.[0].status).toBe("error");
  });

  it("keeps existing messages ahead of the live one", () => {
    const prior: ChatMessage[] = [{ id: "u1", role: "user", content: "go" }];
    const msgs = applyProgressFrame(prior, text("working"));
    expect(msgs.map((m) => m.id)).toEqual(["u1", liveMessageId("task-1", "s1")]);
    expect(prior).toHaveLength(1); // input not mutated
  });

  it("keeps two concurrent server turns in separate bubbles", () => {
    // Two nudges can target one session (server-turn-store ref-counts for exactly this).
    let msgs: ChatMessage[] = [];
    msgs = applyProgressFrame(msgs, text("from A", "task-A"));
    msgs = applyProgressFrame(msgs, text("from B", "task-B"));
    expect(msgs).toHaveLength(2);
    expect(msgs.map((m) => m.content)).toEqual(["from A", "from B"]);
  });

  it("appends background replies as distinct authored messages before synthesis", () => {
    let msgs: ChatMessage[] = [];
    msgs = applyProgressFrame(msgs, room("bg-1", "proto", "first result"));
    msgs = applyProgressFrame(msgs, room("bg-2", "reviewer", "second result"));
    msgs = applyProgressFrame(msgs, text("Lead synthesis"));

    expect(msgs.map((message) => [message.author?.name, message.content])).toEqual([
      ["proto", "first result"],
      ["reviewer", "second result"],
      [undefined, "Lead synthesis"],
    ]);
  });

  it("deduplicates a repeated background room frame by job id", () => {
    const once = applyProgressFrame([], room("bg-1", "proto", "result"));
    expect(applyProgressFrame(once, room("bg-1", "proto", "result"))).toBe(once);
  });
});

describe("isLiveServerTurn", () => {
  it("identifies the bubble chat.resumed should replace", () => {
    const msgs = applyProgressFrame([], text("partial"));
    expect(isLiveServerTurn(msgs[0], "task-1", "s1")).toBe(true);
  });

  it("does not match an ordinary message", () => {
    expect(isLiveServerTurn({ id: "m1", role: "assistant", content: "x" }, "task-1", "s1")).toBe(false);
    expect(isLiveServerTurn({ role: "assistant", content: "x" }, "task-1", "s1")).toBe(false);
  });

  it("falls back to the session when the turn had no task id", () => {
    const msgs = applyProgressFrame([], { session: "s1", taskId: "", kind: "text", text: "x" });
    expect(isLiveServerTurn(msgs[0], "", "s1")).toBe(true);
  });
});

describe("consumed interjection frames (steer_consumed)", () => {
  const steer = (items: { id: string; text: string }[]): ProgressFrame => ({
    session: "s1",
    taskId: "task-1",
    kind: "steer",
    items,
  });

  it("parses the server's boundary frame, keeping only items it can match and show", () => {
    expect(
      parseProgress({
        session_id: "s1",
        task_id: "task-1",
        phase: "steer_consumed",
        items: [{ id: "i1", text: "yes 2024 as proposed" }, { id: "", text: "no id" }, { id: "i2" }, "junk"],
      }),
    ).toEqual({ session: "s1", taskId: "task-1", kind: "steer", items: [{ id: "i1", text: "yes 2024 as proposed" }] });
    expect(parseProgress({ session_id: "s1", task_id: "task-1", phase: "steer_consumed", items: [] })).toBeNull();
    expect(parseProgress({ session_id: "s1", task_id: "task-1", phase: "steer_consumed" })).toBeNull();
  });

  it("settles the interjection as a user message at the boundary, with the turn streaming on below it", () => {
    let msgs = applyProgressFrame([], text("Checked the PR."));
    msgs = applyProgressFrame(msgs, steer([{ id: "i1", text: "yes 2024 as proposed" }]));
    msgs = applyProgressFrame(msgs, text("Locked it in."));
    expect(msgs.map((m) => [m.role, m.content, m.status])).toEqual([
      ["assistant", "Checked the PR.", "done"],
      ["user", "yes 2024 as proposed", "done"],
      ["assistant", "Locked it in.", "streaming"],
    ]);
    // The continuation is still THE preview, so chat.resumed finds and settles it; the frozen
    // half links back to it, so the terminal text is distributed rather than landed twice.
    expect(isLiveServerTurn(msgs[2], "task-1", "s1")).toBe(true);
    expect(msgs[0].splitOf).toBe(liveMessageId("task-1", "s1"));
    expect(msgs[1].id).toBe("i1");
  });

  it("a marker before the turn has said anything lands as the newest row", () => {
    const prior: ChatMessage[] = [{ id: "a0", role: "assistant", content: "Earlier answer.", status: "done" }];
    let msgs = applyProgressFrame(prior, steer([{ id: "i1", text: "go" }]));
    msgs = applyProgressFrame(msgs, text("On it."));
    expect(msgs.map((m) => [m.id, m.content])).toEqual([
      ["a0", "Earlier answer."],
      ["i1", "go"],
      [liveMessageId("task-1", "s1"), "On it."],
    ]);
  });

  it("a repeated marker is a no-op", () => {
    const once = applyProgressFrame(applyProgressFrame([], text("x")), steer([{ id: "i1", text: "go" }]));
    expect(applyProgressFrame(once, steer([{ id: "i1", text: "go" }]))).toBe(once);
  });
});

describe("a delegation made during a server-fired turn", () => {
  it("parses the ask and appends ONE delegation row per ask", () => {
    const frame = parseProgress({
      session_id: "s1",
      task_id: "task-1",
      phase: "room_reply",
      message_id: "ask-bg-4109c71161eb",
      addressed_to: "sonnet",
      text: "the whole brief",
      summary: "Land PR #13",
      background: true,
      job_id: "bg-4109c71161eb",
    });
    expect(frame).toEqual({
      session: "s1",
      taskId: "task-1",
      kind: "ask",
      id: "ask-bg-4109c71161eb",
      addressedTo: "sonnet",
      text: "the whole brief",
      delegation: { summary: "Land PR #13", background: true, jobId: "bg-4109c71161eb" },
    });
    const once = applyProgressFrame([], frame!);
    expect(once).toHaveLength(1);
    expect(once[0]).toMatchObject({
      role: "assistant",
      addressedTo: "sonnet",
      content: "the whole brief",
      delegation: { summary: "Land PR #13", background: true, jobId: "bg-4109c71161eb" },
    });
    expect(once[0].author).toBeUndefined();
    // The same ask delivered twice (a bus replay) is still one row.
    expect(applyProgressFrame(once, frame!)).toBe(once);
  });
});
