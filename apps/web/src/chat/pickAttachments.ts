import type { PromptAttachment } from "@protolabsai/ui/ai";

import { useCodeViewer, type CodeRef } from "../codeviewer/store";
import { messageId } from "./messageId";
import type { PendingAttachment } from "./useAttachments";

export type PickCursor = {
  path: number[];
  child: boolean;
  tag: string;
  component: string;
  size: [number, number];
  /** Left, top, right, bottom as fractions of the embedded stream. */
  box: [number, number, number, number];
};

export type PickReply = {
  cursor: PickCursor;
  untrusted: string;
  screenshot?: string | null;
  line: number | null;
  line_status?: "exact" | "remapped" | "approximate";
  approximate?: boolean;
  reloaded?: boolean;
};

export type DraftPick = {
  run: string;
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
export function pickAttachment(reply: PickReply, project: string, run: string, number: number): DraftPick {
  const { cursor, untrusted, line, screenshot } = reply;
  const data = JSON.parse(untrusted.slice(untrusted.indexOf("\n") + 1, untrusted.lastIndexOf("\n")));
  const path = typeof data.file === "string" ? data.file : "";
  const file = path.split("/").pop();
  const known = !!file && line !== null && Number.isSafeInteger(line) && line > 0;
  const approximate = reply.approximate || reply.line_status === "approximate";
  const name = cursor.tag.charAt(0).toUpperCase() + cursor.tag.slice(1);
  const id = messageId();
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
  return { run, cursor, chip, attachment, source, detail: [design || cursor.component, meta || UNKNOWN].filter(Boolean).join(" · ") };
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
  if (removed.length) update(sessionId, items => items.filter(p => !removed.includes(p)));
}

/** Numbers belong to this draft. Removing one must not change any other
 * number the operator has already typed. A touch move keeps its number. */
export function togglePick(sessionId: string, project: string, run: string, reply: PickReply, replace?: DraftPick) {
  let picked: DraftPick | undefined;
  update(sessionId, items => {
    if (replace && !items.includes(replace)) return items;
    const same = items.find(p => p.run === run && p.cursor.path.join(".") === reply.cursor.path.join("."));
    if (same && !replace) return items.filter(p => p !== same);
    const number = replace?.chip.number ?? Math.max(0, ...items.map(p => p.chip.number!)) + 1;
    picked = pickAttachment(reply, project, run, number);
    if (!replace) return [...items, picked];
    return items.filter(p => p !== same || p === replace).map(p => p === replace ? picked! : p);
  });
  return picked;
}
