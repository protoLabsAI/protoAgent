import { Alert, ImageThumb } from "@protolabsai/ui/data";
import { ConfirmDialog } from "@protolabsai/ui/overlays";
import { Badge, Button } from "@protolabsai/ui/primitives";
import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";

import { useCodePaneEnabled } from "../codeviewer/enabled";
import { invalidateCodePane, type ChangeBatch } from "../codeviewer/liveRefresh";
import { openDiff } from "../codeviewer/open";
import { api, ApiError } from "../lib/api";
import type { UndoConflict, UndoResult, UndoTurn } from "../lib/api";
import { onTopic } from "../lib/events";
import {
  forgetUndoGroup,
  fullyUndone,
  pathList,
  recordUndoGroup,
  redoRun,
  requestTurnFocus,
  setTurnOutcome,
  splitTurnPath,
  turnKey,
  turnProjects,
  turnUndoQueryKey,
  useTurnUndoStore,
  type TurnOutcome,
  type TurnUndoModel,
} from "./turnUndo";
import "./turn-result.css";

// The turn result (docs/design/engineer-workspace.md §4.6, §4.6a, §4.7, §6): one block at the
// end of an assistant turn that changed files — the Preview before/after, the changed files
// (each opens in Diff) and Undo / Undo to here / Redo. Rendered INSIDE the existing message
// view (ChatMessageView); it adds no panel, transcript or message store. Undo never merges
// or overwrites: a file that changed after the turn refuses the whole undo, names the file,
// and offers to undo the other files (Josh's decision 3, §7).
//
// Undo / Redo need only the filesystem tools, not the code pane (#6070): with the pane off the
// block still renders and undoes, but everything that would open the pane (the file links,
// "Open in Diff") renders as plain text or not at all, and the Preview pair (a pane route) is
// never asked for.

/** "`a`" / "`a` and `b`" as code runs, for the command copy. */
function CommandList({ commands }: { commands: string[] }) {
  if (!commands.length) return <>a command</>;
  return (
    <>
      {commands.map((cmd, i) => (
        <span key={cmd}>
          {i > 0 ? (i === commands.length - 1 ? " and " : ", ") : null}
          <code>{cmd}</code>
        </span>
      ))}
    </>
  );
}

/** "Undo turns 3 and 4?" + its body + its confirm label (§9.5). */
export function undoToHereCopy(number: number, numbers: number[], count: number) {
  const known = numbers.length === count;
  const later = numbers.filter((n) => n !== number);
  const title = !known
    ? `Undo ${count} turns?`
    : numbers.length === 2
      ? `Undo turns ${numbers[0]} and ${numbers[1]}?`
      : `Undo turns ${numbers[0]} to ${numbers[numbers.length - 1]}?`;
  const also = !known
    ? `This also undoes ${count - 1} later ${count - 1 === 1 ? "turn" : "turns"}.`
    : later.length === 1
      ? `This also undoes turn ${later[0]}, which came after it.`
      : `This also undoes turns ${pathList(later.map(String), later.length)}, which came after it.`;
  return {
    title,
    body: `${also} Files you saved yourself are not touched.`,
    confirm: count === 2 ? "Undo both" : `Undo all ${count}`,
  };
}

/** Mark `turns` as undone in the cached journal right away (the refetch confirms it), so the
 *  Redo that replaces Undo exists in the same commit focus moves to it. */
function applyUndone(qc: QueryClient, session: string, turns: string[], restored: string[]) {
  const done = new Set(restored);
  qc.setQueryData<{ session: string; turns: UndoTurn[] }>(turnUndoQueryKey(session), (old) =>
    old && {
      ...old,
      turns: old.turns.map((r) =>
        turns.includes(r.turn)
          ? { ...r, undone_paths: [...new Set([...r.undone_paths, ...r.paths.filter((p) => done.has(p))])], redoable: true }
          : r,
      ),
    },
  );
}

function applyRedone(qc: QueryClient, session: string, turns: string[], restored: string[]) {
  const back = new Set(restored);
  qc.setQueryData<{ session: string; turns: UndoTurn[] }>(turnUndoQueryKey(session), (old) =>
    old && {
      ...old,
      turns: old.turns.map((r) =>
        turns.includes(r.turn) ? { ...r, undone_paths: r.undone_paths.filter((p) => !back.has(p)), redoable: false } : r,
      ),
    },
  );
}

/** Refresh the journal and the Diff (and any open file) of every project the turns touched. */
function refresh(qc: QueryClient, session: string, rows: UndoTurn[]) {
  const batch: ChangeBatch = new Map();
  for (const row of rows) for (const project of turnProjects(row)) batch.set(project, "all");
  invalidateCodePane(qc, batch);
  void qc.invalidateQueries({ queryKey: turnUndoQueryKey(session) });
}

/** The DS Alert picks its role from its tone (warning/error → `alert`). §4.6a/§4.7 need a
 *  warning that is `status` (a result, or a state the history loaded in), so the role is set
 *  on the rendered element — the component itself is used as is, never forked. */
function RoleAlert({ role, alertRef, children }: { role: "alert" | "status"; alertRef: RefObject<HTMLDivElement | null>; children: ReactNode }) {
  useLayoutEffect(() => {
    alertRef.current?.querySelector(".pl-alert")?.setAttribute("role", role);
  });
  return (
    <div ref={alertRef} className="turn-result__alert" tabIndex={-1} data-testid="turn-result-alert">
      {children}
    </div>
  );
}

export function TurnResult({ model, onDraft }: { model: TurnUndoModel; onDraft?: (text: string) => void }) {
  const { sessionId, row, number, commands, undoTurns, undoNumbers, redoTurns } = model;
  const qc = useQueryClient();
  const key = turnKey(sessionId, row.turn);
  const outcome = useTurnUndoStore((s) => s.outcomes[key]) as TurnOutcome | undefined;
  const focus = useTurnUndoStore((s) =>
    s.focus?.session === sessionId && s.focus.turns.includes(row.turn) ? s.focus.target : null,
  );
  const [mountedAt] = useState(() => Date.now());
  const [pending, setPending] = useState<"undo" | "redo" | "others" | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [shown, setShown] = useState<"before" | "after">("after");
  const alertRef = useRef<HTMLDivElement>(null);

  const undoneAll = fullyUndone(row);
  const someUndone = row.undone_paths.length > 0;
  const partly = someUndone && (!undoneAll || row.unrecorded.length > 0 || outcome?.kind === "partly");
  const undone = undoneAll && !partly;
  const ranCommand = row.unrecorded.some((u) => u.tool === "run_command");
  const firstProject = turnProjects(row)[0] ?? "";
  const paneOn = useCodePaneEnabled();

  // §6: when an action removes the control that was used, focus moves to what replaces it.
  // The request lives in the store because the target may render on ANOTHER turn's block
  // ("Undo both" → the later turn's Redo); it waits until the target exists.
  useLayoutEffect(() => {
    if (!focus) return;
    const request = useTurnUndoStore.getState().focus;
    if (!request) return;
    // The FIRST listed turn that renders the target wins (newest first), whichever block runs this.
    for (const turn of request.turns) {
      const section = [...document.querySelectorAll<HTMLElement>("section[data-turn]")].find(
        (el) => el.dataset.turn === turn && el.dataset.turnSession === sessionId,
      );
      const el =
        request.target === "alert"
          ? section?.querySelector<HTMLElement>("[data-testid='turn-result-alert']")
          : section?.querySelector<HTMLElement>(`[data-turn-focus="${request.target}"]`);
      if (el) {
        el.focus();
        useTurnUndoStore.setState({ focus: null });
        return;
      }
    }
  });

  const previewEnabled = paneOn && Boolean(row.project && row.preview) && !someUndone;
  useLayoutEffect(() => {
    if (!previewEnabled) return;
    const queryKey = ["fs-undo-preview", sessionId, row.turn];
    const offReady = onTopic("agent_browser.preview_ready", (data) => {
      if (data.session_id === sessionId && data.task_id === row.task) {
        // Reset even an in-flight first read: it may have seen only the before image.
        void qc.resetQueries({ queryKey });
      }
    });
    // A reconnect beyond the replay window may have missed the ready event.
    const offResync = onTopic("resync_required", () => void qc.resetQueries({ queryKey, stale: true }));
    return () => {
      offReady();
      offResync();
    };
  }, [previewEnabled, qc, sessionId, row.task, row.turn]);

  const preview = useQuery({
    queryKey: ["fs-undo-preview", sessionId, row.turn],
    queryFn: () => api.fsUndoPreview(sessionId, row.turn),
    // The journal advertises a baseline even while the after image is pending.
    enabled: previewEnabled,
    retry: false,
    staleTime: (query) => (query.state.data?.after ? Infinity : 0),
  });
  const pair = preview.data?.before && preview.data.after ? preview.data : null;

  const rangeRows = (turns: string[]) => {
    const rows = useTurnUndoStore.getState().rows[sessionId] ?? [row];
    return rows.filter((r) => turns.includes(r.turn));
  };

  async function runUndo(turns: string[], paths?: string[]) {
    const via = paths ? "others" : "undo";
    setPending(via);
    const rows = rangeRows(turns);
    try {
      const result: UndoResult = await api.fsUndo({ session: sessionId, turns, ...(paths ? { paths } : {}) });
      applyUndone(qc, sessionId, turns, result.restored);
      recordUndoGroup(sessionId, turns);
      refresh(qc, sessionId, rows);
      if (via === "others") {
        const left = outcome?.kind === "blocked" ? outcome.conflicts.map((c) => c.path) : [];
        setTurnOutcome(sessionId, row.turn, { kind: "partly", restored: result.restored.length, commands: result.incomplete ? commands : [], left, at: Date.now() });
        requestTurnFocus(sessionId, row.turn, "alert");
      } else if (result.incomplete) {
        setTurnOutcome(sessionId, row.turn, { kind: "partly", restored: result.restored.length, commands, left: [], at: Date.now() });
        requestTurnFocus(sessionId, row.turn, paneOn ? "openDiff" : "alert");
      } else {
        setTurnOutcome(sessionId, row.turn, null);
        requestTurnFocus(sessionId, turns, "redo");
      }
    } catch (err) {
      const conflicts = err instanceof ApiError && err.status === 409 ? err.detail?.conflicts : undefined;
      if (Array.isArray(conflicts) && conflicts.length) {
        // Nothing was written. Offer the files that did NOT change since (if any).
        const blocked = new Set((conflicts as UndoConflict[]).map((c) => c.path));
        const others = [...new Set(rows.flatMap((r) => r.paths.filter((p) => !r.undone_paths.includes(p))))].filter((p) => !blocked.has(p));
        setTurnOutcome(sessionId, row.turn, { kind: "blocked", conflicts: conflicts as UndoConflict[], others, at: Date.now() });
      } else {
        setTurnOutcome(sessionId, row.turn, { kind: "error", op: "undo", message: err instanceof Error ? err.message : String(err), at: Date.now() });
        if (err instanceof ApiError && err.status >= 500) refresh(qc, sessionId, rows);
      }
    } finally {
      setPending(null);
    }
  }

  async function runRedo() {
    if (!redoTurns) return;
    setPending("redo");
    let turns = redoTurns;
    try {
      let result: UndoResult;
      try {
        result = await api.fsRedo({ session: sessionId, turns });
      } catch (err) {
        // Undone together with other turns in an earlier visit (this tab has no record of it):
        // redo the whole run the server undid as one.
        const run = redoRun(useTurnUndoStore.getState().rows[sessionId], row.turn);
        if (!(err instanceof ApiError && err.status === 400 && turns.length === 1 && run.length > 1)) throw err;
        turns = run;
        result = await api.fsRedo({ session: sessionId, turns });
      }
      applyRedone(qc, sessionId, turns, result.restored);
      forgetUndoGroup(sessionId, turns[0]);
      for (const t of turns) setTurnOutcome(sessionId, t, null);
      refresh(qc, sessionId, rangeRows(turns));
      requestTurnFocus(sessionId, turns, "undo");
    } catch (err) {
      setTurnOutcome(sessionId, row.turn, { kind: "error", op: "redo", message: err instanceof Error ? err.message : String(err), at: Date.now() });
      if (err instanceof ApiError && err.status >= 500) refresh(qc, sessionId, rangeRows(turns));
    } finally {
      setPending(null);
    }
  }

  const onUndo = () => {
    if (!undoTurns) return;
    if (undoTurns.length > 1) setConfirming(true);
    else void runUndo(undoTurns);
  };

  const openDiffAt = (display?: string) => {
    if (!display) return openDiff(firstProject);
    const { project, path } = splitTurnPath(row, display);
    openDiff(project || firstProject, path);
  };

  let alert: ReactNode = null;
  if (outcome?.kind === "blocked") {
    const during = outcome.conflicts.every((c) => /during the turn/.test(c.reason));
    alert = (
      <RoleAlert role={outcome.at > mountedAt ? "alert" : "status"} alertRef={alertRef}>
        <Alert status="warning" title={`Can't undo: ${pathList(outcome.conflicts.map((c) => c.path))} changed ${during ? "during" : "after"} this turn.`}>
          <p className="turn-result__alert-text">Undo would overwrite that later change. Nothing was changed.</p>
          <div className="turn-result__alert-actions">
            {paneOn ? <Button size="sm" onClick={() => openDiffAt(outcome.conflicts[0]?.path)}>Open in Diff</Button> : null}
            {outcome.others.length && undoTurns ? (
              <Button size="sm" loading={pending === "others"} onClick={() => void runUndo(undoTurns, outcome.others)}>
                Undo the other files
              </Button>
            ) : null}
          </div>
        </Alert>
      </RoleAlert>
    );
  } else if (outcome?.kind === "partly") {
    const files = `${outcome.restored} ${outcome.restored === 1 ? "file" : "files"}`;
    alert = (
      <RoleAlert role="status" alertRef={alertRef}>
        <Alert status="warning" title="Partly undone">
          <p className="turn-result__alert-text">
            Undid {files}. Not undone:{" "}
            {outcome.left.length ? (
              <>{pathList(outcome.left)}, which changed after this turn{outcome.commands.length ? <>, and changes made by <CommandList commands={outcome.commands} />, which weren't recorded</> : null}.</>
            ) : ranCommand || outcome.commands.length ? (
              <>changes made by <CommandList commands={outcome.commands} />, which weren't recorded.</>
            ) : (
              <>changes this turn made that weren't recorded.</>
            )}{" "}
            {paneOn ? "Check Diff for anything left." : "Check the files for anything left."}
          </p>
          <div className="turn-result__alert-actions">
            {paneOn ? (
              <Button data-turn-focus="openDiff" size="sm" onClick={() => openDiffAt(outcome.left[0])}>Open in Diff</Button>
            ) : null}
            {onDraft && outcome.commands.length ? (
              <Button
                size="sm"
                onClick={() => onDraft(`Revert what ${outcome.commands.map((c) => `\`${c}\``).join(" and ")} changed in turn ${number}. Undo didn't cover it.`)}
              >
                Ask Engineer to revert it
              </Button>
            ) : null}
          </div>
        </Alert>
      </RoleAlert>
    );
  } else if (outcome?.kind === "error") {
    alert = (
      <RoleAlert role="alert" alertRef={alertRef}>
        <Alert status="error" title={outcome.op === "redo" ? "Couldn't redo" : "Couldn't undo"}>
          <p className="turn-result__alert-text">{outcome.message}</p>
        </Alert>
      </RoleAlert>
    );
  }

  const confirmCopy = undoTurns && undoTurns.length > 1 ? undoToHereCopy(number, undoNumbers, undoTurns.length) : null;
  const n = row.paths.length;

  return (
    <section
      className={["turn-result", undone && "turn-result--undone", partly && "turn-result--partly"].filter(Boolean).join(" ")}
      data-turn-session={sessionId}
      data-turn={row.turn}
      aria-label={`Turn ${number} changes`}
      data-testid="turn-result"
    >
      <div className="turn-result__head">
        <span className="turn-result__title">
          Changed {n} {n === 1 ? "file" : "files"}
        </span>
        {partly ? <Badge status="warning">partly undone</Badge> : undone ? <Badge>undone</Badge> : null}
      </div>
      {pair ? (
        <div className="turn-result__compare" data-shown={shown}>
          <div className="turn-result__toggle" role="group" aria-label="Before and after">
            <Button size="sm" variant="ghost" aria-pressed={shown === "before"} onClick={() => setShown("before")}>Before</Button>
            <Button size="sm" variant="ghost" aria-pressed={shown === "after"} onClick={() => setShown("after")}>After</Button>
          </div>
          <div className="turn-result__pair">
            <figure className="turn-result__shot turn-result__shot--before">
              <ImageThumb src={pair.before!} alt="Before this turn" onSelect={() => setShown("before")} />
              <figcaption>Before</figcaption>
            </figure>
            <figure className="turn-result__shot turn-result__shot--after">
              <ImageThumb src={pair.after!} alt="After this turn" onSelect={() => setShown("after")} />
              <figcaption>After</figcaption>
            </figure>
          </div>
        </div>
      ) : null}
      <ul className="turn-result__files" aria-label="Changed files">
        {row.paths.map((p) => (
          <li key={p}>
            {paneOn ? (
              <Button size="sm" variant="ghost" title={`Open ${p} in Diff`} onClick={() => openDiffAt(p)}>
                <span className="turn-result__path">{p}</span>
              </Button>
            ) : (
              <span className="turn-result__path">{p}</span>
            )}
          </li>
        ))}
      </ul>
      {ranCommand && !someUndone ? (
        <p className="turn-result__note">
          This turn also ran <CommandList commands={commands} />. Undo won't cover what that command changed.
        </p>
      ) : null}
      {alert}
      <div className="turn-result__actions">
        {undoTurns ? (
          <Button data-turn-focus="undo" size="sm" loading={pending === "undo"} disabled={pending !== null} onClick={onUndo}>
            {undoTurns.length > 1 ? "Undo to here" : "Undo"}
          </Button>
        ) : null}
        {redoTurns ? (
          <Button data-turn-focus="redo" size="sm" loading={pending === "redo"} disabled={pending !== null} onClick={() => void runRedo()}>
            Redo
          </Button>
        ) : null}
      </div>
      {confirmCopy ? (
        <ConfirmDialog
          open={confirming}
          title={confirmCopy.title}
          confirmLabel={confirmCopy.confirm}
          onClose={() => {
            setConfirming(false);
            // The DS Dialog does not hand focus back to its opener.
            requestTurnFocus(sessionId, row.turn, "undo");
          }}
          onConfirm={() => {
            setConfirming(false);
            void runUndo(undoTurns!);
          }}
        >
          <p>{confirmCopy.body}</p>
        </ConfirmDialog>
      ) : null}
    </section>
  );
}
