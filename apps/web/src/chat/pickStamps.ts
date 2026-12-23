import { useEffect } from "react";

import { STAMP_POLL_MS } from "../codeviewer/liveRefresh";
import { useCodeViewer } from "../codeviewer/store";
import { nextStampInterval } from "../codeviewer/useStampPoll";
import { api, ApiError, type FsStamp } from "../lib/api";
import { downgradePick, downgradePicks, type DraftPick } from "./pickAttachments";

// A pick's "exact line" holds only while its file is the one the pick read. `fs.changed`
// (liveRefresh.ts) reports the writes protoAgent sees; an outside editor, a terminal or the
// agent's own run_command reports nothing. So each exact pick keeps the file's stamp
// (`/api/fs/stamp`, ADR 0112) from right after the pick, and:
//  - while the Preview shows the draft's picks, the same fallback poll the code pane uses
//    downgrades a pick whose file stamp moved;
//  - at send, one more check (bounded by SEND_CHECK_MS) catches an edit the poll missed.
// Anything that can't PROVE the file unchanged — no baseline, a failed or slow check —
// sends the pick as approximate. Never the other way: no check ever claims a new exact line.

/** The longest a send waits on the picked files' stamps before sending them as approximate. */
export const SEND_CHECK_MS = 1_000;

/** Chip id → the picked file's stamp right after the pick (null = couldn't read one). */
const baselines = new Map<string, Promise<string | null>>();

type Read = { sig: string | null; slow: boolean; gone: boolean };

const exact = (p: DraftPick) => !!p.source && !p.source.approximate;
const fileKey = (p: DraftPick) => `${p.source!.project}\0${p.source!.path}`;
// An older server has no per-file `file`: the whole-tree stamp is stricter (any edit
// downgrades), never looser.
const signature = (r: FsStamp) => r.file ?? r.stamp;

function readStamp(project: string, path: string): Promise<Read> {
  return api.fsStamp(project, path).then(
    r => ({ sig: signature(r), slow: Boolean(r.slow), gone: false }),
    e => ({ sig: null, slow: false, gone: e instanceof ApiError && e.status === 404 }),
  );
}

function byFile(picks: DraftPick[]): DraftPick[][] {
  const groups = new Map<string, DraftPick[]>();
  for (const p of picks) groups.set(fileKey(p), [...(groups.get(fileKey(p)) ?? []), p]);
  return [...groups.values()];
}

const livePicks = () => [...useCodeViewer.getState().picks.values()].flat();

/** Read the picked file's stamp now, as the baseline its exact line is held to. */
export function notePickBaseline(pick: DraftPick | undefined): void {
  if (!pick || !exact(pick) || baselines.has(pick.chip.id)) return;
  baselines.set(pick.chip.id, readStamp(pick.source!.project, pick.source!.path).then(r => r.sig));
}

/** One poll: downgrade every exact pick whose file stamp moved since its baseline. A pick
 *  with no baseline yet (or a failed one) takes this reading as its baseline. */
export async function checkPickStamps(): Promise<{ slow: boolean; gone: boolean }> {
  const groups = byFile(livePicks().filter(exact));
  const stale = new Set<string>();
  const reads = await Promise.all(groups.map(async items => {
    const now = await readStamp(items[0].source!.project, items[0].source!.path);
    if (now.sig === null) return now;
    for (const p of items) {
      const base = await (baselines.get(p.chip.id) ?? Promise.resolve(null));
      if (base === null) baselines.set(p.chip.id, Promise.resolve(now.sig));
      else if (base !== now.sig) stale.add(p.chip.id);
    }
    return now;
  }));
  downgradePicks(stale);
  // Forget picks that are gone or no longer exact (read AFTER the awaits: a pick made
  // meanwhile keeps its baseline).
  const keep = new Set(livePicks().filter(exact).map(p => p.chip.id));
  for (const id of baselines.keys()) if (!keep.has(id)) baselines.delete(id);
  return { slow: reads.some(r => r.slow), gone: reads.length > 0 && reads.every(r => r.gone) };
}

/** Poll the draft's picked files while `picks` (the Preview's draft) has an exact one —
 *  STAMP_POLL_MS, backing off like the code pane's poll on a slow stamp, skipped while the
 *  browser tab is hidden, stopped by a 404 (code pane off / older server). */
export function usePickStampPoll(picks: DraftPick[]): void {
  const key = picks.filter(exact).map(p => p.chip.id).join(",");
  useEffect(() => {
    if (!key) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let interval = STAMP_POLL_MS;
    const tick = async () => {
      if (stopped) return;
      if (typeof document === "undefined" || document.visibilityState !== "hidden") {
        const { slow, gone } = await checkPickStamps();
        if (gone) return;
        interval = nextStampInterval(interval, slow, false);
      }
      if (!stopped) timer = setTimeout(() => void tick(), interval);
    };
    void tick();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [key]);
}

/** At send: the picks as they should go out. An exact pick whose file changed since the pick
 *  — or whose check failed, had no baseline, or took longer than `timeoutMs` — goes out
 *  approximate (chip and fenced text alike). Resolves within `timeoutMs`, never rejects. */
export async function freshPickLines(picks: DraftPick[], timeoutMs = SEND_CHECK_MS): Promise<DraftPick[]> {
  const targets = picks.filter(exact);
  if (!targets.length) return picks;
  const proven = new Set<string>();
  const check = Promise.all(byFile(targets).map(async items => {
    const now = await readStamp(items[0].source!.project, items[0].source!.path);
    for (const p of items) {
      const base = await (baselines.get(p.chip.id) ?? Promise.resolve(null));
      if (now.sig !== null && base === now.sig) proven.add(p.chip.id);
    }
  }));
  let timer: ReturnType<typeof setTimeout> | undefined;
  const late = new Promise<void>(done => { timer = setTimeout(done, timeoutMs); });
  // Snapshot what was proven by the deadline: a check finishing later must not upgrade.
  const settled = await Promise.race([check.then(() => new Set(proven)), late.then(() => new Set(proven))])
    .catch(() => new Set<string>());
  clearTimeout(timer);
  const stale = new Set(targets.filter(p => !settled.has(p.chip.id)).map(p => p.chip.id));
  if (!stale.size) return picks;
  downgradePicks(stale);
  // The store's copy, or the send's own when the pick left the draft during the check.
  const live = new Map(livePicks().map(p => [p.chip.id, p]));
  return picks.map(p => stale.has(p.chip.id) ? live.get(p.chip.id) ?? downgradePick(p) : p);
}
