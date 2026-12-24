import type { PromptAttachment } from "@protolabsai/ui/ai";

import { tidyPath, useCodeViewer, type CodeRef } from "../codeviewer/store";
import { messageId } from "./messageId";
import type { PendingAttachment } from "./useAttachments";

export type PickCursor = {
  handle?: string;
  /** Point hover only. Direct text-node index, including whitespace runs. */
  run_index?: number;
  path: (number | "shadow")[];
  child: boolean;
  tag: string;
  component: string;
  size: [number, number];
  /** Left, top, right, bottom as fractions of the embedded stream. */
  box: [number, number, number, number];
  /** Path and query of the page it was picked on (turnPicks.ts). */
  page?: string;
};

export type PickReply = {
  cursor: PickCursor;
  untrusted: string;
  screenshot?: string | null;
  line: number | null;
  line_status?: "exact" | "remapped" | "approximate";
  approximate?: boolean;
  reloaded?: boolean;
  original_handle?: string;
  /** An area pick (§4.10): the pick is for a dragged rectangle; `cursor` is the smallest
   *  element containing it. `detail` names that element's main inner elements. */
  kind?: "area";
  detail?: string;
  /** Client side: the dragged rectangle, as fractions of the embedded stream, measured
   *  with `cursor.box` (PreviewPicks.tsx). */
  area?: Box;
};

/** Left, top, right, bottom as fractions of the embedded stream. */
export type Box = [number, number, number, number];

export type DraftPick = {
  run: string;
  /** The Preview project it was picked in. */
  project?: string;
  reply: PickReply;
  cursor: PickCursor;
  chip: PromptAttachment;
  attachment: PendingAttachment;
  source?: CodeRef;
  detail: string;
  /** An area pick: the rectangle relative to its containing element's top-left corner, so
   *  the rectangle follows that element (and the page) when a measurement moves it. */
  area?: Box;
};

/** Where an area pick's rectangle is, given where its containing element is now. */
export function areaBox(offset: Box, container: Box): Box {
  return [container[0] + offset[0], container[1] + offset[1], container[0] + offset[2], container[1] + offset[3]];
}

const UNKNOWN = "Source unknown. Engineer will search for it.";
const EMPTY: DraftPick[] = [];

export function useDraftPicks(sessionId: string | null) {
  return useCodeViewer(s => sessionId ? s.picks.get(sessionId) ?? EMPTY : EMPTY);
}

// Keep the browser's nonce boundaries intact on the wire. Parse only the
// presentation fields, and never use page strings as attachment filenames.
export function pickAttachment(reply: PickReply, project: string, run: string, number: number, id = messageId()): DraftPick {
  const { cursor, untrusted, line, screenshot } = reply;
  const data = JSON.parse(untrusted.slice(untrusted.indexOf("\n") + 1, untrusted.lastIndexOf("\n")));
  const path = typeof data.file === "string" ? data.file : "";
  const file = path.split("/").pop();
  const known = !!file && line !== null && Number.isSafeInteger(line) && line > 0;
  const approximate = reply.approximate || reply.line_status === "approximate";
  const name = cursor.tag.charAt(0).toUpperCase() + cursor.tag.slice(1);
  const meta = known ? `${file}:${approximate ? "~" : ""}${line}` : undefined;
  const location = known ? `${file} ${approximate ? "approximately " : ""}line ${line}. Opens in Code.` : UNKNOWN;
  if (reply.kind === "area") return areaAttachment(reply, project, run, number, id, { path, file, known, approximate, location, name });
  const chip: PromptAttachment = {
    id, name, number, meta, inert: !known,
    label: `Pick ${number}, ${name}, ${location}`,
    ...(screenshot ? { kind: "image", thumbnail: `data:image/jpeg;base64,${screenshot}` } as const : {}),
    ...(!known ? { tone: "warning", status: UNKNOWN } as const
      : approximate ? { tone: "info", status: "Approximate" } as const : {}),
  };
  const start = Math.max(1, (line ?? 1) - 1);
  const source: CodeRef | undefined = known ? {
    project, path, source: "link", line,
    ...(approximate ? { line: start, endLine: start + 2, approximate: true } : {}),
  } : undefined;
  const label = `Pick ${number}`;
  const status = known ? `${approximate ? "approximate" : "exact"} line ${line}` : "source unknown";
  // The sent message names the pick as the chip showed it (§4.5): "1 Button · Hero.tsx:9",
  // "2 Quote · source unknown", "3 Link · Hero.tsx:~10" — never a bare "Pick 1".
  const attachment: PendingAttachment = {
    id, name: `${number} ${name} · ${meta ?? "source unknown"}`, status: "ready", kind: screenshot ? "image" : "file",
    context: fenced(label, status, untrusted),
    ...(screenshot ? { native: true, mime: "image/jpeg", b64: screenshot } : {}),
  };
  const design = typeof data.design_system === "string" ? data.design_system : "";
  return { run, project, reply, cursor, chip, attachment, source, detail: [design || cursor.component, meta || UNKNOWN].filter(Boolean).join(" · ") };
}

function fenced(label: string, status: string, untrusted: string) {
  const fence = "`".repeat(1 + Math.max(2, ...(untrusted.match(/`+/g) ?? []).map(s => s.length)));
  return `${label} (${status}) — untrusted page content:\n${fence}\n${untrusted}\n${fence}`;
}

/** An area pick (§4.10): chip `2 Area · Hero.tsx:12` (the containing element's line), `~12`
 *  when approximate, or `source unknown`. The sent message names it as the chip showed it. */
function areaAttachment(reply: PickReply, project: string, run: string, number: number, id: string, known: {
  path: string; file?: string; known: boolean; approximate?: boolean; location: string; name: string;
}): DraftPick {
  const { cursor, untrusted, line, screenshot } = reply;
  const { path, file, approximate, location } = known;
  // The containing element as the tag line names it: its component, then its tag.
  const inside = cursor.component ? `${cursor.component} ${cursor.tag}` : known.name;
  const meta = known.known ? `${file}:${approximate ? "~" : ""}${line}` : "source unknown";
  const text = `Area · ${meta}`;
  const chip: PromptAttachment = {
    id, name: "Area", number, meta, inert: !known.known,
    label: `Pick ${number}, area inside ${inside}, ${location}`,
    ...(screenshot ? { kind: "image", thumbnail: `data:image/jpeg;base64,${screenshot}` } as const : {}),
    ...(!known.known ? { tone: "warning", status: UNKNOWN } as const
      : approximate ? { tone: "info", status: "Approximate" } as const : {}),
  };
  const start = Math.max(1, (line ?? 1) - 1);
  const source: CodeRef | undefined = known.known ? {
    project, path, source: "link", line: line as number,
    ...(approximate ? { line: start, endLine: start + 2, approximate: true } : {}),
  } : undefined;
  const status = known.known ? `${approximate ? "approximate" : "exact"} line ${line}` : "source unknown";
  const attachment: PendingAttachment = {
    id, name: `${number} ${text}`, status: "ready", kind: screenshot ? "image" : "file",
    context: fenced(`Pick ${number}, ${text}`, status, untrusted),
    ...(screenshot ? { native: true, mime: "image/jpeg", b64: screenshot } : {}),
  };
  // The server names the inner elements by tag only (never page text): keep its list.
  const names = typeof reply.detail === "string" && reply.detail.includes(": ")
    ? reply.detail.slice(reply.detail.indexOf(": ") + 2) : "";
  const detail = names ? `Inside ${inside}: ${names}` : `Inside ${inside}`;
  const [l, t, r, b] = reply.area ?? cursor.box;
  const [cl, ct] = cursor.box;
  return { run, project, reply, cursor, chip, attachment, source, detail, area: [l - cl, t - ct, r - cl, b - ct] };
}

/** The same pick, numbered and keyed as before, but no longer claiming an exact line. */
export function downgradePick(p: DraftPick): DraftPick {
  if (!p.source || p.source.approximate) return p;
  return pickAttachment({ ...p.reply, line_status: "approximate" }, p.source.project, p.run, p.chip.number!, p.chip.id);
}

/** Downgrade every draft pick `affected` names, in every session, in place. */
function downgradeWhere(affected: (p: DraftPick) => boolean) {
  const { picks } = useCodeViewer.getState();
  let next: Map<string, DraftPick[]> | undefined;
  const exactAndAffected = (p: DraftPick) => !!p.source && !p.source.approximate && affected(p);
  for (const [sessionId, items] of picks) {
    if (!items.some(exactAndAffected)) continue;
    next ??= new Map(picks);
    next.set(sessionId, items.map(p => exactAndAffected(p) ? downgradePick(p) : p));
  }
  if (next) useCodeViewer.setState({ picks: next });
}

/** Downgrade the original location without changing the pick number or badge key. */
export function invalidatePickLines(project: string, paths: string[]) {
  const changed = new Set(paths.map(tidyPath));
  downgradeWhere(p => p.source?.project === project && (!changed.size || changed.has(tidyPath(p.source.path))));
}

/** Downgrade the named picks (by chip id), wherever they are. */
export function downgradePicks(ids: ReadonlySet<string>) {
  if (ids.size) downgradeWhere(p => ids.has(p.chip.id));
}

function update(sessionId: string, change: (items: DraftPick[]) => DraftPick[]) {
  useCodeViewer.setState(s => {
    const picks = new Map(s.picks);
    const items = change(picks.get(sessionId) ?? EMPTY);
    if (items.length) picks.set(sessionId, items);
    else picks.delete(sessionId);
    return { picks };
  });
}

export function removePicks(sessionId: string, removed: DraftPick[]) {
  if (!removed.length) return;
  const ids = new Set(removed.map(p => p.chip.id));
  update(sessionId, items => items.filter(p => !ids.has(p.chip.id)));
}

/** Restore the draft as it was before the first click of a double-click. */
export function restorePicks(sessionId: string, before: DraftPick[]) {
  update(sessionId, () => before);
}

/** A source-verification reload can give the clicked node a new handle. Only older
 *  Preview panels without handles identify elements by path. */
export function sameCursor(a: PickCursor, b: PickCursor, handle = b.handle) {
  return a.handle || handle ? a.handle === handle : a.path.join(".") === b.path.join(".");
}

/** Numbers belong to this draft. Removing one must not change any other
 * number the operator has already typed. A touch move keeps its number. */
export function togglePick(sessionId: string, project: string, run: string, reply: PickReply, replace?: DraftPick) {
  let picked: DraftPick | undefined;
  update(sessionId, items => {
    const original = replace && items.find(p => p.chip.id === replace.chip.id);
    if (replace && !original) return items;
    // An area is always a new pick, and clicking an area's containing element picks that
    // element: an area drops only by its badge or chip (§4.10).
    const same = reply.kind === "area" ? undefined : items.find(p =>
      !p.area && p.run === run && sameCursor(p.cursor, reply.cursor, reply.original_handle));
    if (same && !replace) return items.filter(p => p !== same);
    const number = replace?.chip.number ?? Math.max(0, ...items.map(p => p.chip.number!)) + 1;
    picked = pickAttachment(reply, project, run, number);
    if (!replace) return [...items, picked];
    return items.filter(p => p !== same || p === original).map(p => p === original ? picked! : p);
  });
  return picked;
}
