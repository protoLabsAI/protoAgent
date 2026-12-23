import type { Box, DraftPick, PickCursor } from "./pickAttachments";

// Which element was this turn about? The Preview picks a message was sent with, kept per turn.
//
// A send empties the draft, so the draft never says what an earlier turn was about. When a
// turn's A2A task id arrives, the slot records where each of its picks sits on the page (the
// locator: handle, DOM path, tag, the page it was picked on, the Preview project), keyed by
// session and that task id. Readers pair a journal turn (`UndoTurn.task`) with it by that id
// only, as turnUndo.ts does, never by position. Nothing here reaches the chat or the agent.
//
// In memory, for this tab: after a reload or on another device a turn has no locator, and
// callers then do nothing (a variation flip doesn't scroll). Reused by the before/after crop.

export type PickLocator = {
  /** The pick's chip id: the page keeps its element under this key between measurements. */
  key: string;
  project?: string;
  handle?: string;
  path: PickCursor["path"];
  tag: string;
  /** Path and query of the Preview page it was picked on; absent from an older server. */
  page?: string;
  /** An area pick (§4.10): the rectangle relative to the element above, so a reveal brings
   *  the rectangle into view rather than only its containing element. */
  area?: Box;
};

/** Enough for a long session; the oldest turns drop first. */
const MAX_TURNS = 200;
const sent = new Map<string, PickLocator[]>();
const turnKey = (session: string, task: string) => `${session}\n${task}`;

export function pickLocator(pick: DraftPick): PickLocator {
  const { handle, path, tag, page } = pick.cursor;
  return {
    key: pick.chip.id, path, tag,
    ...(pick.project ? { project: pick.project } : {}),
    ...(handle ? { handle } : {}),
    ...(page ? { page } : {}),
    ...(pick.area ? { area: pick.area } : {}),
  };
}

/** Record the picks a message was sent with, under the turn's task id (first one first). */
export function recordTurnPicks(session: string, task: string, picks: readonly DraftPick[]): void {
  if (!session || !task || !picks.length) return;
  const key = turnKey(session, task);
  sent.delete(key);
  sent.set(key, picks.map(pickLocator));
  while (sent.size > MAX_TURNS) sent.delete(sent.keys().next().value!);
}

/** Every pick the turn was sent with, in order; empty when it had none or isn't known here. */
export function turnPicks(session: string | null | undefined, task: string | null | undefined): PickLocator[] {
  if (!session || !task) return [];
  return sent.get(turnKey(session, task)) ?? [];
}

/** The element the turn was about: its first pick, or null. */
export function turnPick(session: string | null | undefined, task: string | null | undefined): PickLocator | null {
  return turnPicks(session, task)[0] ?? null;
}

/** Test-only. */
export function resetTurnPicks(): void {
  sent.clear();
}
