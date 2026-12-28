import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { create } from "zustand";

import { api } from "../lib/api";
import type { UndoConflict, UndoTurn } from "../lib/api";
import type { ChatMessage } from "../lib/types";
import { showsServerResultCard } from "./server-turn-store";

// Per-turn Undo in the chat (docs/design/engineer-workspace.md §4.6–§4.7, ADR 0112 turn-undo).
//
// Pairing is by identity only: each journal turn (GET /api/fs/undo) names the A2A task that
// journaled it (`task`), and the console keeps that same id on the turn's persisted messages
// (`ChatMessage.taskId`, from the live stream and from GET …/turns after a reload or on another
// device). A journal turn lands on the last message of its task that can host the block. No
// task, or no message with it, means no block: never guess from file names or tool names. An
// unpaired journal turn still counts for the "undo to here" chain (the server's rule).
//
// No message store: the journal rows sit in a small zustand map per session (filled by
// `TurnUndoFeed`, which owns the query) so the transcript can read them without needing a
// QueryClient, plus the per-turn outcomes (blocked / partly undone) and the one pending
// focus move (§6) that must survive a row re-rendering after the list refetches.

export const turnUndoQueryKey = (session: string) => ["fs-undo", session] as const;
/** Every variation set of a session (variations.ts keys each set under it). */
export const sessionVariationsKey = (session: string) => ["fs-undo-variants", session] as const;

/** "a", "a and b", "a, b and c", "a, b, c and 2 more": file lists in titles and copy. */
export const pathList = (paths: string[], limit = 3) => {
  const shown = paths.slice(0, limit);
  const rest = paths.length - shown.length;
  if (rest > 0) return `${shown.join(", ")} and ${rest} more`;
  return shown.length > 1 ? `${shown.slice(0, -1).join(", ")} and ${shown[shown.length - 1]}` : (shown[0] ?? "");
};

export type TurnOutcome =
  | { kind: "blocked"; conflicts: UndoConflict[]; others: string[]; at: number }
  | { kind: "partly"; restored: number; commands: string[]; left: string[]; at: number }
  | { kind: "error"; op: "undo" | "redo"; message: string; at: number };

export type FocusTarget = "undo" | "redo" | "openDiff" | "alert";

type TurnUndoState = {
  rows: Record<string, UndoTurn[] | undefined>;
  /** `key(session, newest turn)` → the turns one undo restored together (newest first):
   *  their Redo is ONE request, offered on the newest turn only. */
  groups: Record<string, string[]>;
  outcomes: Record<string, TurnOutcome>;
  /** One pending focus move: the first of `turns` (in this session) that renders `target`
   *  takes it — Redo of turns undone together lives on one of them (§6). */
  focus: { session: string; turns: string[]; target: FocusTarget } | null;
};

export const useTurnUndoStore = create<TurnUndoState>(() => ({ rows: {}, groups: {}, outcomes: {}, focus: null }));

export const turnKey = (session: string, turn: string) => `${session}\n${turn}`;

export function setTurnOutcome(session: string, turn: string, outcome: TurnOutcome | null): void {
  useTurnUndoStore.setState((s) => {
    const outcomes = { ...s.outcomes };
    if (outcome) outcomes[turnKey(session, turn)] = outcome;
    else delete outcomes[turnKey(session, turn)];
    return { outcomes };
  });
}

export function requestTurnFocus(session: string, turns: string | string[], target: FocusTarget): void {
  useTurnUndoStore.setState({ focus: { session, turns: typeof turns === "string" ? [turns] : turns, target } });
}

export function recordUndoGroup(session: string, turns: string[] | null): void {
  if (!turns?.length) return;
  useTurnUndoStore.setState((s) => {
    const groups = { ...s.groups };
    if (turns.length > 1) groups[turnKey(session, turns[0])] = turns;
    else delete groups[turnKey(session, turns[0])];
    return { groups };
  });
}

export function forgetUndoGroup(session: string, turn: string): void {
  useTurnUndoStore.setState((s) => {
    const groups = { ...s.groups };
    delete groups[turnKey(session, turn)];
    return { groups };
  });
}

/** Test-only. */
export function resetTurnUndoStore(): void {
  useTurnUndoStore.setState({ rows: {}, groups: {}, outcomes: {}, focus: null }, true);
}

/** Every path of the turn is undone (a turn with no undoable path counts as undone too:
 *  that is the server's "newer turn first" rule, `turn_restore._range`). */
export function fullyUndone(row: UndoTurn): boolean {
  const undone = new Set(row.undone_paths);
  return row.paths.every((p) => undone.has(p));
}

/** A journal display path → its project and project-relative path. */
export function splitTurnPath(row: UndoTurn, display: string): { project: string; path: string } {
  if (row.project) return { project: row.project, path: display };
  const slash = display.indexOf("/");
  if (slash < 0) return { project: "", path: display };
  let project = display.slice(0, slash);
  try {
    project = decodeURIComponent(project);
  } catch {
    /* keep the raw segment */
  }
  return { project, path: display.slice(slash + 1) };
}

/** The projects a turn touched (for the Diff refresh after an undo). */
export function turnProjects(row: UndoTurn): string[] {
  if (row.project) return [row.project];
  return [...new Set(row.paths.map((p) => splitTurnPath(row, p).project).filter(Boolean))];
}

/** `run_command`'s `command` out of a call's args preview (JSON, or a cut preview). */
export function commandOf(input: string | undefined): string | null {
  if (!input) return null;
  try {
    const v = JSON.parse(input) as { command?: unknown };
    if (v && typeof v.command === "string") return v.command.trim() || null;
  } catch {
    const m = input.match(/"command"\s*:\s*("(?:[^"\\]|\\.)*")/);
    if (m) {
      try {
        return (JSON.parse(m[1]) as string).trim() || null;
      } catch {
        return null;
      }
    }
  }
  return null;
}

type TaskTurn = {
  /** The transcript turn number (1-based) the task started in. */
  number: number;
  /** The last message of the task that can host the block. */
  anchorId: string | null;
  /** The run_command commands the task called, in order. */
  commands: string[];
};

/** Only messages that reach the plain assistant body in ChatMessageView can host a result. */
function hostsTurnResult(m: ChatMessage): boolean {
  return (
    m.role === "assistant" &&
    Boolean(m.id) &&
    !m.author &&
    !m.scheduled &&
    !m.home?.kind &&
    !showsServerResultCard(m) &&
    !(m.addressedTo && !m.author)
  );
}

/** Whether user message `i` is a steer consumed INTO a running turn: the assistant messages
 *  either side of it belong to one task (the bubble was split to place it). */
function isSteer(messages: ChatMessage[], i: number): boolean {
  const near = (step: 1 | -1) => {
    for (let j = i + step; j >= 0 && j < messages.length; j += step) {
      const m = messages[j];
      if (m.role === "assistant" && !m.author) return m.taskId;
      if (m.role === "user") return undefined;
    }
    return undefined;
  };
  const before = near(-1);
  return Boolean(before) && before === near(1);
}

/** The transcript's turns by A2A task id. A steered or split turn keeps one task id, and its
 *  number (operator messages counted, steers into a running turn not) is the turn's start. */
function taskTurns(messages: ChatMessage[]): Map<string, TaskTurn> {
  const tasks = new Map<string, TaskTurn>();
  let number = 0;
  messages.forEach((m, i) => {
    if (m.role === "user") {
      if (!m.protoagent_directive_withdrawn && !isSteer(messages, i)) number += 1;
      return;
    }
    if (m.role !== "assistant" || !m.taskId) return;
    let task = tasks.get(m.taskId);
    if (!task) {
      task = { number, anchorId: null, commands: [] };
      tasks.set(m.taskId, task);
    }
    if (hostsTurnResult(m)) task.anchorId = m.id!;
    for (const call of m.toolCalls ?? []) {
      if (call.name !== "run_command" || call.status === "error") continue;
      const cmd = commandOf(call.input);
      if (cmd && !task.commands.includes(cmd)) task.commands.push(cmd);
    }
  });
  return tasks;
}

/** What one assistant message's turn-result block shows (TurnResult.tsx). */
export type TurnUndoModel = {
  sessionId: string;
  row: UndoTurn;
  /** The turn's number in this transcript (1-based, operator messages counted). */
  number: number;
  /** The run_command commands the turn called (named in §4.6a's copy). */
  commands: string[];
  /** What Undo / Undo to here posts: newest first, ending at this turn. Null = nothing to undo. */
  undoTurns: string[] | null;
  /** Transcript numbers of `undoTurns`, oldest first (the confirm dialog names them). */
  undoNumbers: number[];
  /** What Redo posts, or null when Redo isn't offered on this turn. */
  redoTurns: string[] | null;
};

/** Pair the journal with the transcript: assistant message id → its turn result. Pure. */
export function mapUndoTurns(
  sessionId: string,
  messages: ChatMessage[],
  rows: UndoTurn[] | undefined,
  groupsByKey: Record<string, string[]> = {},
): Map<string, TurnUndoModel> {
  const out = new Map<string, TurnUndoModel>();
  if (!rows?.length) return out;
  const ordered = [...rows].sort((a, b) => b.at - a.at);
  const tasks = taskTurns(messages);
  // Journal turn → its transcript turn, by task id only. Several journal turns of one task
  // (rare: a goal-mode continuation) show the newest; the rest count only for the chain.
  const paired = new Map<string, TaskTurn>();
  const claimed = new Set<string>();
  for (const row of ordered) {
    const task = row.task ? tasks.get(row.task) : undefined;
    if (!task || claimed.has(row.task!)) continue;
    claimed.add(row.task!);
    paired.set(row.turn, task);
  }
  // The newest turn not fully undone: every "undo to here" range starts there.
  const head = ordered.findIndex((r) => !fullyUndone(r));
  // A turn undone together with newer ones: its Redo lives on the newest of them.
  const memberOf = new Map<string, string[]>();
  for (const [key, turns] of Object.entries(groupsByKey)) {
    if (!key.startsWith(`${sessionId}\n`)) continue;
    for (const t of turns) memberOf.set(t, turns);
  }
  ordered.forEach((row, index) => {
    const group = paired.get(row.turn);
    if (!group?.anchorId || !row.paths.length) return;
    const undoTurns = head >= 0 && head <= index && !fullyUndone(row) ? ordered.slice(head, index + 1).map((r) => r.turn) : null;
    const undoNumbers = (undoTurns ?? [])
      .map((t) => paired.get(t)?.number)
      .filter((n): n is number => typeof n === "number")
      .sort((a, b) => a - b);
    const together = memberOf.get(row.turn);
    const hasUndone = row.undone_paths.length > 0;
    // Turns undone together redo together, from the newest of them that has a block here.
    const host = together?.find((t) => paired.get(t)?.anchorId && rows.some((r) => r.turn === t && r.paths.length));
    const redoTurns = row.redoable && hasUndone ? (together ? (host === row.turn ? together : null) : [row.turn]) : null;
    out.set(group.anchorId, {
      sessionId,
      row,
      number: group.number,
      commands: group.commands,
      undoTurns,
      undoNumbers,
      redoTurns,
    });
  });
  return out;
}

/** Owns the journal query for one session and mirrors it into the store. Renders nothing.
 *  Mounted by every non-Home transcript; the routes need only the filesystem tools (a 404
 *  "disabled" when those are off leaves the rows empty, so no block renders).
 *  `settleKey` changes when a turn starts or settles, which refetches the journal (a new
 *  turn's files, and a new message expiring Redo). */
export function TurnUndoFeed({ sessionId, settleKey }: { sessionId: string; settleKey: string }) {
  const qc = useQueryClient();
  const query = useQuery({
    queryKey: turnUndoQueryKey(sessionId),
    queryFn: () => api.fsUndoList(sessionId),
    retry: false,
    staleTime: 15_000,
  });
  const turns = query.data?.turns;
  useEffect(() => {
    useTurnUndoStore.setState((s) => ({ rows: { ...s.rows, [sessionId]: turns } }));
  }, [sessionId, turns]);
  const first = useRef(true);
  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    void qc.invalidateQueries({ queryKey: turnUndoQueryKey(sessionId) });
    // The session's variation sets: a turn that saved or kept variations changes the set
    // without changing the journal row.
    void qc.invalidateQueries({ queryKey: sessionVariationsKey(sessionId) });
  }, [qc, sessionId, settleKey]);
  return null;
}

/** The contiguous run of redoable turns around `turn`, newest first — Redo's retry when the
 *  server says the turns were undone together and this tab has no record of it (a reload). */
export function redoRun(rows: UndoTurn[] | undefined, turn: string): string[] {
  const ordered = [...(rows ?? [])].sort((a, b) => b.at - a.at);
  const at = ordered.findIndex((r) => r.turn === turn);
  if (at < 0) return [turn];
  let start = at;
  while (start > 0 && ordered[start - 1].redoable) start--;
  let end = at;
  while (end < ordered.length - 1 && ordered[end + 1].redoable) end++;
  return ordered.slice(start, end + 1).map((r) => r.turn);
}

/** Keep each unchanged model's previous object, so a memoized transcript row is not
 *  re-rendered by an unrelated message streaming (the pairing reruns on every token). */
export function keepStableModels(
  prev: Map<string, TurnUndoModel> | null,
  next: Map<string, TurnUndoModel> | null,
): Map<string, TurnUndoModel> | null {
  if (!prev || !next) return next;
  const out = new Map<string, TurnUndoModel>();
  for (const [id, model] of next) {
    const old = prev.get(id);
    out.set(id, old && JSON.stringify(old) === JSON.stringify(model) ? old : model);
  }
  return out;
}
