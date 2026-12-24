import { Alert } from "@protolabsai/ui/data";
import { Button } from "@protolabsai/ui/primitives";
import { useQueryClient } from "@tanstack/react-query";
import { ChevronLeft, ChevronRight, X } from "lucide-react";
import { useEffect, useId, useRef, type KeyboardEvent } from "react";

import { openDiff } from "../codeviewer/open";
import { announceLocked, LOCKED_TEXT, useTextEditOpen } from "../codeviewer/PreviewTextEdit";
import type { UndoConflict } from "../lib/api";
import { pathList, splitTurnPath, turnProjects } from "./turnUndo";
import {
  clearFlipOutcome,
  dismissVariations,
  flipVariation,
  ORIGINAL,
  keepVariationMessage,
  useVariationSet,
  variantName,
  type VariationSet,
} from "./variations";
import "./variations.css";

// The variations row (docs/design/engineer-workspace.md §4.8, Josh's decision 4): while the
// agent shows a set, `‹ 3 of 6 · Tighter hierarchy ›  Use this  ×` sits directly above the
// EXISTING composer, where picks sit. ‹ › and ←/→ flip one version at a time (at every width)
// through the variations switch route; the name is live text, not a button. "Use this" sends
// a NORMAL chat message through the slot's existing send path (the agent keeps that version
// with its own Undo) and is hidden on "Original". It adds no composer, transcript or store.

/** A flip's 409 (nothing was written): the conflicting files, each opening in the Diff. The
 *  chat's row and the Preview's Compare grid both show it, so the two never disagree. */
export function VariationConflict({ set, conflicts }: {
  set: Pick<VariationSet, "sessionId" | "turn" | "row">;
  conflicts: UndoConflict[];
}) {
  const openInDiff = (display: string) => {
    const { project, path } = splitTurnPath(set.row, display);
    openDiff(project || turnProjects(set.row)[0] || "", path);
  };
  return (
    <div className="variations-row__alert" data-testid="variations-conflict">
      <Alert
        status="warning"
        title={`Can't switch: ${pathList(conflicts.map((c) => c.path))} changed after this turn.`}
        onDismiss={() => clearFlipOutcome(set.sessionId, set.turn)}
      >
        <p className="variations-row__alert-text">Switching would overwrite that later change. Nothing was changed.</p>
        <ul className="variations-row__conflicts" aria-label="Conflicting files">
          {conflicts.map((c) => (
            <li key={c.path}>
              <Button size="sm" variant="ghost" title={c.reason} onClick={() => openInDiff(c.path)}>
                <span className="variations-row__path">{c.path}</span>
              </Button>
            </li>
          ))}
        </ul>
      </Alert>
    </div>
  );
}

export function VariationsRow({
  sessionId,
  busy,
  onUseThis,
}: {
  sessionId: string;
  /** A turn is running (or a form is open): "Use this" can't start a new one. */
  busy: boolean;
  onUseThis: (message: ReturnType<typeof keepVariationMessage>) => void;
}) {
  const qc = useQueryClient();
  const set = useVariationSet(sessionId);
  // An open Preview text edit locks "Use this" (it would rewrite the file under the edit):
  // focusable, described, and announced in the Preview's status region (§4.9).
  const editing = useTextEditOpen(set ? turnProjects(set.row) : []);
  const lockedId = useId();
  // A server refusal can arrive before this tab learns the session is busy.
  // Clear it on the busy → idle edge, leaving file conflicts alone.
  const wasBusy = useRef(busy);
  const turn = set?.turn;
  const turnRunning = set?.outcome?.kind === "error" && set.outcome.turnRunning;
  useEffect(() => {
    if (wasBusy.current && !busy && turn && turnRunning) clearFlipOutcome(sessionId, turn);
    wasBusy.current = busy;
  }, [busy, sessionId, turn, turnRunning]);
  if (!set || set.dismissed) return null;
  const { variants, index, current, pending, outcome } = set;
  const total = variants.length;
  const name = variantName(current, index);
  const original = current.id === ORIGINAL;

  const flip = (step: 1 | -1) => {
    if (busy || pending) return;
    const next = variants[(index + step + total) % total];
    void flipVariation(qc, set, next.id);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (busy) return;
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    // The conflict list below the bar keeps its own keys.
    if ((event.target as HTMLElement).closest?.(".variations-row__alert")) return;
    event.preventDefault();
    flip(event.key === "ArrowLeft" ? -1 : 1);
  };

  return (
    <div
      className="variations-row"
      role="group"
      aria-label="Variations"
      aria-keyshortcuts="ArrowLeft ArrowRight"
      aria-busy={pending || undefined}
      onKeyDown={onKeyDown}
      data-testid="variations-row"
    >
      <div className="variations-row__bar">
        <div className="variations-row__stepper">
          <Button size="sm" variant="ghost" icon aria-label="Previous variation" disabled={busy} onClick={() => flip(-1)}>
            <ChevronLeft size={14} aria-hidden />
          </Button>
          <span className="variations-row__name" aria-live="polite" data-testid="variations-position">
            {index + 1} of {total} · {name}
          </span>
          <Button size="sm" variant="ghost" icon aria-label="Next variation" disabled={busy} onClick={() => flip(1)}>
            <ChevronRight size={14} aria-hidden />
          </Button>
        </div>
        <div className="variations-row__actions">
          {original ? null : (
            <>
              <Button size="sm" variant="primary" disabled={busy || pending}
                {...(editing ? { "aria-disabled": true, "aria-describedby": lockedId } as const : {})}
                onClick={() => (editing ? announceLocked() : onUseThis(keepVariationMessage(set)))}>
                Use this
              </Button>
              {editing ? <span id={lockedId} hidden>{LOCKED_TEXT}</span> : null}
            </>
          )}
          <Button
            size="sm"
            variant="ghost"
            icon
            aria-label="Close variations"
            onClick={() => dismissVariations(set.sessionId, set.turn)}
          >
            <X size={14} aria-hidden />
          </Button>
        </div>
      </div>
      {outcome?.kind === "conflict" ? (
        <VariationConflict set={set} conflicts={outcome.conflicts} />
      ) : outcome?.kind === "error" ? (
        <div className="variations-row__alert" data-testid="variations-error">
          <Alert status="error" title="Couldn't switch" onDismiss={() => clearFlipOutcome(set.sessionId, set.turn)}>
            <p className="variations-row__alert-text">{outcome.message}</p>
          </Alert>
        </div>
      ) : null}
    </div>
  );
}
