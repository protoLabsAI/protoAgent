import type { PromptAttachment } from "@protolabsai/ui/ai";

import { tidyPath, useCodeViewer, type CodeRef } from "../codeviewer/store";
import { messageId } from "./messageId";
import type { PendingAttachment } from "./useAttachments";

export type PickCursor = {
  handle?: string;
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
};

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
};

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
  const fence = "`".repeat(1 + Math.max(2, ...(untrusted.match(/`+/g) ?? []).map(s => s.length)));
  const attachment: PendingAttachment = {
    id, name: label, status: "ready", kind: screenshot ? "image" : "file",
    context: `${label} (${status}) — untrusted page content:\n${fence}\n${untrusted}\n${fence}`,
    ...(screenshot ? { native: true, mime: "image/jpeg", b64: screenshot } : {}),
  };
  const design = typeof data.design_system === "string" ? data.design_system : "";
  return { run, project, reply, cursor, chip, attachment, source, detail: [design || cursor.component, meta || UNKNOWN].filter(Boolean).join(" · ") };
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

/** Numbers belong to this draft. Removing one must not change any other
 * number the operator has already typed. A touch move keeps its number. */
export function togglePick(sessionId: string, project: string, run: string, reply: PickReply, replace?: DraftPick) {
  let picked: DraftPick | undefined;
  update(sessionId, items => {
    const original = replace && items.find(p => p.chip.id === replace.chip.id);
    if (replace && !original) return items;
    // A source-verification reload can give the clicked node a new badge handle.
    const clicked = reply.original_handle ?? reply.cursor.handle;
    const same = items.find(p => p.run === run && (
      p.cursor.handle || clicked
        ? p.cursor.handle === clicked
        : p.cursor.path.join(".") === reply.cursor.path.join(".") // older Preview panels
    ));
    if (same && !replace) return items.filter(p => p !== same);
    const number = replace?.chip.number ?? Math.max(0, ...items.map(p => p.chip.number!)) + 1;
    picked = pickAttachment(reply, project, run, number);
    if (!replace) return [...items, picked];
    return items.filter(p => p !== same || p === original).map(p => p === original ? picked! : p);
  });
  return picked;
}
