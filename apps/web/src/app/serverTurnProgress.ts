// Live view of a SERVER-FIRED turn (#2361) — extracted from the watcher so the reducer is
// unit-testable without mounting anything (the resumedTurn / streamWatchdog precedent).
//
// Scheduled fires, watch reactions and background push-resumes run by self-POSTing into a
// chat session. The server holds that A2A stream, so the browser — which only renders turns
// IT streamed — showed a typing indicator and nothing else for the whole turn. #1767 gave
// them the indicator; the backend now republishes their frames as `chat.progress`, and this
// folds those frames into a growing assistant message so the operator can watch the work.
//
// The message is DISPLAY-ONLY, exactly like the one ChatResumeWatch appends: the backend
// owns conversation history, so nothing here is ever fed back to the model. It is a live
// preview that `chat.resumed` then replaces with the authoritative final answer.
//
// It carries `taskId` and a stable `id` deliberately, not just for the replace: those are
// what ChatSessionSlot's self-heal keys on. If the turn dies without a terminal event, the
// preview would otherwise sit at `streaming` forever — instead the next mount reconciles it
// against the durable task via `tasks/get` and settles it. A live view that can strand a
// bubble is worse than no live view, so this failure mode is covered by construction.

import { markForReveal } from "../chat/revealText";
import { drawnTurnIndex, liveMessageId } from "../chat/server-turn-store";
import { placeServerTurnSteers } from "../chat/steerPlacement";
import { delegationFromFrame } from "../lib/delegation";
import type { ChatMessage, ChatPart, ConsumedSteer, Delegation, ToolCall } from "../lib/types";

export type ChatProgressEvent = {
  session_id?: unknown;
  task_id?: unknown;
  phase?: unknown;
  text?: unknown;
  tool?: unknown;
  tool_call_id?: unknown;
  output?: unknown;
  error?: unknown;
  message_id?: unknown;
  author?: unknown;
  from?: unknown;
  ok?: unknown;
  items?: unknown;
  // An outgoing delegation ask (#3042 → the delegation row): whom, the one-line summary,
  // and for a background delegation its job id.
  addressed_to?: unknown;
  summary?: unknown;
  background?: unknown;
  job_id?: unknown;
};

/** A parsed frame, or null when the event is malformed / not for a session we track. */
export type ProgressFrame =
  | { session: string; taskId: string; kind: "text"; text: string }
  | {
      session: string;
      taskId: string;
      kind: "tool";
      done: boolean;
      id: string;
      name: string;
      output: string;
      error: boolean;
    }
  | {
      session: string;
      taskId: string;
      kind: "room";
      id: string;
      author: string;
      text: string;
      ok: boolean;
    }
  /** The server folded queued operator interjections into this turn at a model-call
   *  boundary — the acknowledgement that settles their queued bubbles. */
  | { session: string; taskId: string; kind: "steer"; items: ConsumedSteer[] }
  | {
      // The lead's outgoing delegation ask, made during the server-fired turn.
      session: string;
      taskId: string;
      kind: "ask";
      id: string;
      addressedTo: string;
      text: string;
      delegation?: Delegation;
    };

export function parseProgress(data: ChatProgressEvent): ProgressFrame | null {
  const session = String(data.session_id ?? "");
  const taskId = String(data.task_id ?? "");
  if (!session) return null;
  const phase = String(data.phase ?? "");
  if (phase === "text") {
    const text = String(data.text ?? "");
    return text ? { session, taskId, kind: "text", text } : null;
  }
  if (phase === "tool_start" || phase === "tool_end") {
    // A tool frame without an id can't be correlated start→end, so it would render as a
    // duplicate card on completion. Drop it rather than show the work twice.
    const id = String(data.tool_call_id ?? "");
    if (!id) return null;
    return {
      session,
      taskId,
      kind: "tool",
      done: phase === "tool_end",
      id,
      name: String(data.tool ?? ""),
      output: String(data.output ?? ""),
      error: Boolean(data.error),
    };
  }
  if (phase === "room_reply") {
    const id = String(data.message_id ?? "");
    const author = String(data.author ?? "");
    const addressedTo = String(data.addressed_to ?? "");
    if (id && !author && addressedTo) {
      return {
        session,
        taskId,
        kind: "ask",
        id,
        addressedTo,
        text: String(data.text ?? ""),
        delegation: delegationFromFrame(data),
      };
    }
    if (!id || !author) return null;
    return {
      session,
      taskId,
      kind: "room",
      id,
      author,
      text: String(data.text ?? ""),
      ok: data.ok !== false,
    };
  }
  if (phase === "steer_consumed") {
    // Same validation as the inline stream marker (api.ts consumedSteersFromParts): an
    // item without an id can't be matched to its queued bubble, one without text has
    // nothing to show.
    const items = (Array.isArray(data.items) ? data.items : []).flatMap((item) => {
      if (!item || typeof item !== "object") return [];
      const row = item as { id?: unknown; text?: unknown };
      return typeof row.id === "string" && row.id && typeof row.text === "string" && row.text
        ? [{ id: row.id, text: row.text }]
        : [];
    });
    return items.length ? { session, taskId, kind: "steer", items } : null;
  }
  return null;
}

// The preview's id convention lives with the server-turn store (the chat surface needs it
// too); re-exported here so existing importers keep working.
export { isLiveServerTurn, liveMessageId } from "../chat/server-turn-store";

/**
 * Fold one frame into a session's message list, returning the new list.
 *
 * Appends a fresh live message the first time, then mutates it in place on later frames.
 * Text accumulates into a trailing text part; a tool start opens a card and its matching
 * end completes the SAME card (correlated by tool_call_id), so a finished tool doesn't
 * render twice. Parts stay in frame-arrival order, which is what makes narration read
 * above the tool it preceded — the same ordering contract the live stream path keeps.
 */
export function applyProgressFrame(messages: ChatMessage[], frame: ProgressFrame): ChatMessage[] {
  if (frame.kind === "steer") {
    // The operator's interjection, settled at the boundary the agent read it: the preview
    // is cut there exactly like a browser-owned stream cuts its own bubble, so what the
    // agent said before stays above the message and what it says next streams below.
    // The transcript is the one record of "settled" — ChatSessionSlot drops a queued bubble
    // the moment its id appears here. The frozen half's id is derived, not minted, so the
    // reducer stays pure (one split per steer id; a repeat is a no-op by id).
    const liveId = liveMessageId(frame.taskId, frame.session);
    return placeServerTurnSteers(messages, frame.items, {
      liveId,
      exact: true,
      frozenId: `${liveId}:before:${frame.items[0].id}`,
      createdAt: Date.now(),
    });
  }
  if (frame.kind === "ask") {
    const id = `background-${frame.id}`;
    if (messages.some((message) => message.id === id)) return messages;
    return [
      ...messages,
      {
        id,
        role: "assistant",
        content: frame.text,
        addressedTo: frame.addressedTo,
        ...(frame.delegation ? { delegation: frame.delegation } : {}),
        createdAt: Date.now(),
        status: "done",
      },
    ];
  }
  if (frame.kind === "room") {
    const id = `background-room-${frame.id}`;
    if (messages.some((message) => message.id === id)) return messages;
    // A complete reply landed on the live bus: let its bubble reveal progressively on mount
    // (#4247). Only on the fresh append — a duplicate frame hit the dedupe return above, so
    // it never re-marks. The mark lives in a module registry, not on the message, so it is
    // consumed once and never persisted (a reload renders the full text at once).
    markForReveal(id);
    return [
      ...messages,
      {
        id,
        role: "assistant",
        content: frame.text,
        author: { name: frame.author },
        createdAt: Date.now(),
        status: frame.ok ? "done" : "error",
      },
    ];
  }
  const id = liveMessageId(frame.taskId, frame.session);
  const idx = messages.findIndex((m) => m.id === id);
  // No preview, but the transcript already shows this turn (a durable read drew it while it
  // was running): that row has a producer of its own — the slot's reattach, then the turn's
  // `chat.resumed` — so a bus frame must not start a second copy of the turn beside it.
  if (idx < 0 && drawnTurnIndex(messages, frame.taskId, id) >= 0) return messages;
  const base: ChatMessage =
    idx >= 0
      ? messages[idx]
      : {
          id,
          role: "assistant",
          content: "",
          parts: [],
          toolCalls: [],
          createdAt: Date.now(),
          status: "streaming",
          taskId: frame.taskId || undefined,
        };

  const parts: ChatPart[] = [...(base.parts ?? [])];
  const toolCalls: ToolCall[] = [...(base.toolCalls ?? [])];
  let content = base.content;

  if (frame.kind === "text") {
    content += frame.text;
    const last = parts[parts.length - 1];
    if (last && last.kind === "text") parts[parts.length - 1] = { kind: "text", text: last.text + frame.text };
    else parts.push({ kind: "text", text: frame.text });
  } else {
    const existing = toolCalls.findIndex((t) => t.id === frame.id);
    const call: ToolCall = {
      id: frame.id,
      name: frame.name || (existing >= 0 ? toolCalls[existing].name : ""),
      input: existing >= 0 ? toolCalls[existing].input : "",
      output: frame.output || (existing >= 0 ? toolCalls[existing].output : ""),
      status: frame.error ? "error" : frame.done ? "done" : "running",
    };
    if (existing >= 0) {
      toolCalls[existing] = call;
    } else {
      toolCalls.push(call);
      const last = parts[parts.length - 1];
      // Extend the trailing tool group rather than opening a new one per call, so a run
      // of back-to-back tools renders as one block like a normal streamed turn.
      if (last && last.kind === "tools") parts[parts.length - 1] = { kind: "tools", ids: [...last.ids, frame.id] };
      else parts.push({ kind: "tools", ids: [frame.id] });
    }
  }

  const next: ChatMessage = { ...base, content, parts, toolCalls, status: "streaming" };
  if (idx >= 0) {
    const out = [...messages];
    out[idx] = next;
    return out;
  }
  return [...messages, next];
}
