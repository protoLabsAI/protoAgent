import { useQuery, type QueryClient } from "@tanstack/react-query";
import { useMemo } from "react";
import { create } from "zustand";

import { invalidateCodePane, type ChangeBatch } from "../codeviewer/liveRefresh";
import { api, ApiError } from "../lib/api";
import type { UndoConflict, UndoTurn, VariantList, VariantRow } from "../lib/api";
import { fullyUndone, turnProjects, turnUndoQueryKey, useTurnUndoStore } from "./turnUndo";

// Variations in the workspace (docs/design/engineer-workspace.md §4.8, ADR 0112 variations).
//
// A set is "showing" while the session's newest journal turn that still holds its files (not
// fully undone) has a variation set: the server's list of the built-in "Original" plus up to
// four saved variations. The chat's VariationsRow and the Preview's Compare grid both read it
// here, from the same query, so they never disagree on the position or the count. The journal
// rows come from the transcript's TurnUndoFeed (mounted only while the code pane is on); no
// rows means no set. No message store: the per-set flip state (pending, 409 conflict, error)
// and the operator's × sit in a small zustand map keyed by session and turn.

export const ORIGINAL = "original";

export const variationsQueryKey = (session: string, turn: string) => ["fs-undo-variants", session, turn] as const;
/** Every set of a session (TurnUndoFeed refetches them when a turn starts or settles). */
export const sessionVariationsKey = (session: string) => ["fs-undo-variants", session] as const;

/** A flip refused or failed. `conflict`: the 409 — nothing was written, the files are listed. */
export type FlipOutcome =
  | { kind: "conflict"; reason: string; conflicts: UndoConflict[] }
  | { kind: "error"; message: string; turnRunning?: boolean };

type VariationsState = {
  pending: Record<string, boolean>;
  outcomes: Record<string, FlipOutcome>;
  dismissed: Record<string, true>;
};

export const useVariationsStore = create<VariationsState>(() => ({ pending: {}, outcomes: {}, dismissed: {} }));

const setKey = (session: string, turn: string) => `${session}\n${turn}`;

function patch<K extends keyof VariationsState>(field: K, key: string, value: VariationsState[K][string] | null) {
  useVariationsStore.setState((s) => {
    const next = { ...s[field] } as Record<string, unknown>;
    if (value === null || value === false) delete next[key];
    else next[key] = value;
    return { [field]: next } as Partial<VariationsState>;
  });
}

/** Test-only. */
export function resetVariationsStore(): void {
  useVariationsStore.setState({ pending: {}, outcomes: {}, dismissed: {} }, true);
}

/** The journal turn whose set can show: the newest turn that changed files and is not fully
 *  undone (a set on an undone turn can't be flipped until it is redone). */
export function variationsHead(rows: UndoTurn[] | undefined): UndoTurn | null {
  if (!rows?.length) return null;
  const ordered = [...rows].sort((a, b) => b.at - a.at);
  return ordered.find((r) => r.paths.length > 0 && !fullyUndone(r)) ?? null;
}

/** "Original" for the pre-turn entry; a saved variation without a label gets its position. */
export function variantName(row: VariantRow, index: number): string {
  if (row.id === ORIGINAL) return row.label || "Original";
  return row.label.trim() || `Variation ${index + 1}`;
}

export type VariationSet = {
  sessionId: string;
  turn: string;
  row: UndoTurn;
  variants: VariantRow[];
  /** 0-based position of the version on disk now. */
  index: number;
  current: VariantRow;
  pending: boolean;
  outcome: FlipOutcome | null;
  dismissed: boolean;
};

/** The set showing in `sessionId`, or null. Position and count come from the server's list
 *  only — never a fixed count. Needs a QueryClient. */
export function useVariationSet(sessionId: string | null): VariationSet | null {
  const rows = useTurnUndoStore((s) => (sessionId ? s.rows[sessionId] : undefined));
  const head = useMemo(() => variationsHead(rows), [rows]);
  const turn = head?.turn ?? "";
  const query = useQuery({
    queryKey: variationsQueryKey(sessionId ?? "", turn),
    queryFn: () => api.fsVariants(sessionId!, turn),
    enabled: Boolean(sessionId && head),
    retry: false,
    staleTime: 15_000,
  });
  const key = setKey(sessionId ?? "", turn);
  const pending = useVariationsStore((s) => Boolean(s.pending[key]));
  const outcome = useVariationsStore((s) => s.outcomes[key] ?? null);
  const dismissed = useVariationsStore((s) => Boolean(s.dismissed[key]));
  const data: VariantList | undefined = query.data;
  if (!sessionId || !head || !data || data.turn !== turn) return null;
  const variants = data.variants;
  // A set is Original plus at least one saved variation; an empty list means none.
  if (variants.length < 2) return null;
  const found = variants.findIndex((v) => v.active);
  const index = found >= 0 ? found : 0;
  return { sessionId, turn, row: head, variants, index, current: variants[index], pending, outcome, dismissed };
}

export function dismissVariations(session: string, turn: string): void {
  patch("dismissed", setKey(session, turn), true);
}

export function clearFlipOutcome(session: string, turn: string): void {
  patch("outcomes", setKey(session, turn), null);
}

/** Fired after a flip wrote files, so an open Preview can re-measure what it shows. */
export const VARIATION_FLIPPED = "protoagent:variation-flipped";

/** Write `variant` into the working tree (POST …/variants/switch). All-or-nothing: a 409
 *  keeps every file and every editor draft as it was and records the conflicting files. */
export async function flipVariation(qc: QueryClient, set: Pick<VariationSet, "sessionId" | "turn" | "row">, variant: string) {
  const { sessionId, turn, row } = set;
  const key = setKey(sessionId, turn);
  if (useVariationsStore.getState().pending[key]) return false;
  patch("pending", key, true);
  try {
    await api.fsVariantSwitch({ session: sessionId, turn, variant });
    qc.setQueryData<VariantList>(variationsQueryKey(sessionId, turn), (old) =>
      old && { ...old, active: variant, variants: old.variants.map((v) => ({ ...v, active: v.id === variant })) },
    );
    patch("outcomes", key, null);
    refresh(qc, sessionId, turn, row);
    window.dispatchEvent(new CustomEvent(VARIATION_FLIPPED, { detail: { session: sessionId, turn, variant } }));
    return true;
  } catch (err) {
    const detail = err instanceof ApiError ? err.detail : undefined;
    const conflicts = err instanceof ApiError && err.status === 409 ? detail?.conflicts : undefined;
    if (err instanceof ApiError && err.status === 409 && err.code === "turn_running") {
      patch("outcomes", key, {
        kind: "error", turnRunning: true,
        message: "Engineer is still working in this session. Switch when the turn ends.",
      });
    } else if (Array.isArray(conflicts) && conflicts.length) {
      patch("outcomes", key, {
        kind: "conflict",
        reason: typeof detail?.reason === "string" ? detail.reason : "Nothing was changed.",
        conflicts: conflicts as UndoConflict[],
      });
    } else {
      patch("outcomes", key, { kind: "error", message: err instanceof Error ? err.message : String(err) });
      // A write that failed part way may have rolled back or not: read the disk again.
      if (err instanceof ApiError && err.status >= 500) refresh(qc, sessionId, turn, row);
    }
    return false;
  } finally {
    patch("pending", key, null);
  }
}

/** Re-read the set, the journal, and the Diff (and open files) of the turn's projects. Open
 *  editor buffers keep their unsaved drafts (buffers.ts offers to keep them on a disk change). */
function refresh(qc: QueryClient, sessionId: string, turn: string, row: UndoTurn) {
  const batch: ChangeBatch = new Map();
  for (const project of turnProjects(row)) batch.set(project, "all");
  invalidateCodePane(qc, batch);
  void qc.invalidateQueries({ queryKey: variationsQueryKey(sessionId, turn) });
  void qc.invalidateQueries({ queryKey: turnUndoQueryKey(sessionId) });
}

/** Only the agent needs the ids for keep_variation. */
export function keepVariationMessage({ current, index, turn }: VariationSet) {
  const display = `Use this: keep "${variantName(current, index)}" and remove the other variations.`;
  return { display, sendAs: `${display}\n\n(turn ${turn}, variation ${current.id})` };
}
