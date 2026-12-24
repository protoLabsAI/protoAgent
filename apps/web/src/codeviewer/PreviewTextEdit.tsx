// Text edit in Preview (docs/design/engineer-workspace.md §4.9): with Pick on, double-click a
// text run, press F2 on the outlined element, or use "Edit text" on touch to edit ONE source
// literal (a text run) in a small nonmodal panel, then save it as the operator's own save,
// with one Undo in the Preview bar. The server (plugins/agent_browser/text_edit.py) resolves
// the element, re-reads the file and refuses whatever it can't prove: the browser sends only
// the element handle, the run index, the text it read, the new text, the revision and the
// Code pane's unsaved drafts (`dirty_files`), never a path.
//
// The edit lives in a module store, not component state, so it survives a tab switch
// (File / Diff / Preview) or the phone's Chat/Workspace switch: an open edit never locks the
// chat or the tabs. Only four controls lock while it is open — Pick off, Compare, Use this and
// Back to message — and they stay focusable, described by LOCKED_TEXT.
import { Textarea } from "@protolabsai/ui/forms";
import { Alert } from "@protolabsai/ui/data";
import { Button } from "@protolabsai/ui/primitives";
import { useEffect, useId, useLayoutEffect, useRef, useState, type ClipboardEvent, type CSSProperties, type KeyboardEvent } from "react";
import { create } from "zustand";

import type { Box, PickCursor } from "../chat/pickAttachments";
import { api, ApiError, type PreviewTextRun } from "../lib/api";
import { dirty, useBuffers } from "./buffers";
import { openCode, openDiff } from "./open";
import { tidyPath } from "./store";

/** The static description every locked control carries (and announces when activated). */
export const LOCKED_TEXT = "Save or Cancel this text edit first.";
export const REFUSED_TITLE = "Can't edit this text here.";

type Phase = "checking" | "editing" | "saving" | "failed" | "conflict" | "dirty" | "gone" | "refused";

export type TextEdit = {
  project: string;
  /** The Preview run (server start) the element was on. */
  run: string;
  cursor: PickCursor;
  phase: Phase;
  file: string | null;
  line: number | null;
  revision: string | null;
  /** The element's editable runs, in DOM order (refused and whitespace-only runs skipped). */
  runs: PreviewTextRun[];
  at: number;
  /** The source literal's text, as the server read it when the edit (or run) opened. */
  original: string;
  text: string;
  /** The status line: the next step, or what went wrong. */
  status: string;
  /** A refusal's reason, exactly as the server sent it ("" = heading only). */
  reason: string;
  /** Where focus returns after save, cancel or unchanged text. */
  returnTo: HTMLElement | null;
  /** Bumps when the field's text should be selected (entry and run moves only). */
  select: number;
};

type UndoRecord = { project: string; file: string };
type UndoAlert = { status: "error" | "warning"; title: string; file: string; project: string };

type State = {
  edit: TextEdit | null;
  undo: UndoRecord | null;
  undoing: boolean;
  undoAlert: UndoAlert | null;
  /** The live status region's text, with a sequence so a repeat is re-announced. */
  announce: { text: string; seq: number };
};

const initial = (): State => ({ edit: null, undo: null, undoing: false, undoAlert: null, announce: { text: "", seq: 0 } });
export const useTextEdit = create<State>(initial);

/** Test seam: back to no edit and no Undo. */
export function resetTextEdit() {
  useTextEdit.setState(initial());
}

const base = (file: string | null) => (file ?? "").split("/").pop() || "the file";

function say(text: string) {
  useTextEdit.setState((s) => ({ announce: { text, seq: s.announce.seq + 1 } }));
}

/** A locked control was activated: say why, change nothing. */
export function announceLocked() {
  say(LOCKED_TEXT);
}

/** A variation turn can touch more than one project. Match any of them, on any run. */
export function useTextEditOpen(project?: string | readonly string[]) {
  const projects = typeof project === "string" ? [project] : project;
  return useTextEdit((s) => !!s.edit && (projects === undefined || projects.includes(s.edit.project)));
}

/** The Code pane's unsaved drafts of `project` (project-relative paths), sent with save and
 *  undo so the server refuses a file Code is still editing. A buffer mid-save counts too. */
export function dirtyFiles(project: string): string[] {
  const out: string[] = [];
  for (const [id, buf] of Object.entries(useBuffers.getState().files)) {
    if (!dirty(buf) && !buf.saving) continue;
    try {
      const [p, path] = JSON.parse(id) as [string, string];
      if (p === project && path) out.push(tidyPath(path));
    } catch {
      /* not a file id */
    }
  }
  return out.slice(0, 1024);
}

function patch(change: Partial<TextEdit>, edit = useTextEdit.getState().edit) {
  // Only the edit that asked: a reply for a cancelled or replaced edit changes nothing.
  useTextEdit.setState((s) => (s.edit && s.edit === edit ? { edit: { ...s.edit, ...change } } : s));
}

function editableRuns(runs: PreviewTextRun[]) {
  return runs.filter((r) => r.editable && r.text.trim() !== "");
}

function detailOf(error: unknown): { code: string; reason: string; file?: string } {
  if (!(error instanceof ApiError)) return { code: "", reason: "" };
  const d = error.detail ?? {};
  return {
    code: error.code ?? (typeof d.code === "string" ? d.code : ""),
    reason: typeof d.reason === "string" ? d.reason : "",
    ...(typeof d.file === "string" ? { file: d.file } : {}),
  };
}

const GONE_CODES = new Set(["gone", "no_run", "no_page", "no_preview"]);
const GONE_TEXT = "That element is no longer on the page.";
const EDITING_TEXT = "Enter to save · Esc to cancel.";

/** Only a double-click targets a specific run. F2 and Edit text use the first editable run. */
export async function openTextEdit(project: string, run: string, cursor: PickCursor, returnTo: HTMLElement | null,
  runIndex?: number) {
  if (useTextEdit.getState().edit || (!cursor.handle && !cursor.path.length)) return;
  const edit: TextEdit = {
    project, run, cursor, phase: "checking", file: null, line: null, revision: null, runs: [], at: 0,
    original: "", text: "", status: "Checking source…", reason: "", returnTo, select: 0,
  };
  useTextEdit.setState({ edit });
  say("Checking source…");
  try {
    const r = await api.previewTextResolve({ handle: cursor.handle, run: runIndex });
    if (useTextEdit.getState().edit !== edit) return;
    const runs = editableRuns(r.runs);
    // DOM indices include refused runs and spacers. The editor's position skips both.
    const at = runIndex === undefined ? 0 : runs.findIndex((x) => x.index === runIndex);
    if (!runs[at] || !r.revision) {
      const refused = runIndex === undefined
        ? r.runs.find((x) => !x.editable && x.reason)
        : r.runs.find((x) => x.index === runIndex);
      patch({ phase: "refused", file: r.file, line: r.line, reason: refused?.reason ?? "", status: "" }, edit);
      say(refused?.reason ? `${REFUSED_TITLE} ${refused.reason}` : REFUSED_TITLE);
      return;
    }
    patch({
      phase: "editing", file: r.file, line: r.line, revision: r.revision, runs, at,
      original: runs[at].text, text: runs[at].text, status: EDITING_TEXT, select: 1,
    }, edit);
  } catch (error) {
    if (useTextEdit.getState().edit !== edit) return;
    const d = detailOf(error);
    if (GONE_CODES.has(d.code) || (error instanceof ApiError && error.status === 404)) {
      patch({ phase: "gone", status: GONE_TEXT }, edit);
      say(GONE_TEXT);
      return;
    }
    patch({ phase: "refused", reason: d.reason || (error instanceof ApiError ? "" : String(error)), status: "", file: d.file ?? null }, edit);
    say(d.reason ? `${REFUSED_TITLE} ${d.reason}` : REFUSED_TITLE);
  }
}

/** Close the editor and give focus back to where the edit started (Pick if that's gone). */
export function closeTextEdit(message = "") {
  const edit = useTextEdit.getState().edit;
  if (!edit || edit.phase === "saving") return;
  useTextEdit.setState({ edit: null });
  if (message) say(message);
  restoreFocus(edit.returnTo);
}

function restoreFocus(to: HTMLElement | null) {
  const target = to?.isConnected ? to : document.querySelector<HTMLElement>("[data-testid=preview-pick]");
  target?.focus();
}

/** The Preview run changed under an open edit (a restart): the element is gone. */
export function markTextEditGone() {
  const edit = useTextEdit.getState().edit;
  if (edit && edit.phase !== "gone") {
    patch({ phase: "gone", status: GONE_TEXT }, edit);
    say(GONE_TEXT);
  }
}

export function setEditText(text: string) {
  const edit = useTextEdit.getState().edit;
  if (!edit) return;
  // Conflict states keep the text editable, but the status (what happened) stays.
  patch({ text, ...(edit.phase === "editing" || edit.phase === "failed" ? { status: EDITING_TEXT, phase: "editing" as const } : {}) }, edit);
}

/** Move to the previous or next editable run; only while the field is unchanged. */
export function moveRun(step: 1 | -1): boolean {
  const edit = useTextEdit.getState().edit;
  if (!edit || edit.phase !== "editing" || edit.text !== edit.original) return false;
  const at = edit.at + step;
  if (at < 0 || at >= edit.runs.length) return false;
  patch({ at, original: edit.runs[at].text, text: edit.runs[at].text, select: edit.select + 1 }, edit);
  say(`Text ${at + 1} of ${edit.runs.length}`);
  return true;
}

/** Enter or Save (or Retry after a confirmed failed write): one request at a time. */
export async function saveTextEdit() {
  const edit = useTextEdit.getState().edit;
  if (!edit || (edit.phase !== "editing" && edit.phase !== "failed") || !edit.revision) return;
  const { text } = edit;
  if (/[\r\n]/.test(text)) {
    patch({ status: "Enter one line of text." }, edit);
    say("Enter one line of text.");
    return;
  }
  if (!text) {
    patch({ status: "Enter some text. To remove it, Ask Engineer." }, edit);
    say("Enter some text. To remove it, Ask Engineer.");
    return;
  }
  if (text === edit.original) {
    closeTextEdit("Text unchanged.");
    return;
  }
  const saving = { ...edit, phase: "saving" as const, status: "Saving…" };
  useTextEdit.setState({ edit: saving });
  say("Saving…");
  try {
    const r = await api.previewTextSave({
      handle: edit.cursor.handle, run: edit.runs[edit.at].index, expected_text: edit.original,
      new_text: text, revision: edit.revision, dirty_files: dirtyFiles(edit.project),
    });
    if (useTextEdit.getState().edit !== saving) return;
    // The next successful edit replaces the one Undo; a failed one never consumes it.
    useTextEdit.setState({ edit: null, undo: { project: edit.project, file: r.file }, undoAlert: null });
    // No reload: the dev server's hot reload shows the change and keeps the page's state
    // (an open dialog, a half-filled form).
    say(`Text updated · ${base(r.file)}`);
    restoreFocus(edit.returnTo);
  } catch (error) {
    if (useTextEdit.getState().edit !== saving) return;
    const d = detailOf(error);
    const name = base(d.file ?? edit.file);
    // The typed text is always kept: a refusal changes the state, never the field.
    if (d.code === "conflict") {
      const status = `${name} changed after editing started. Your text is kept. Nothing was overwritten.`;
      patch({ phase: "conflict", status }, saving);
      say(status);
    } else if (d.code === "dirty") {
      const status = `${name} has unsaved changes in Code. Your text is kept. Nothing was overwritten.`;
      patch({ phase: "dirty", status }, saving);
      say(status);
    } else if (GONE_CODES.has(d.code)) {
      patch({ phase: "gone", status: GONE_TEXT }, saving);
      say(GONE_TEXT);
    } else if (d.code === "space" || d.code === "empty" || d.code === "too_long") {
      patch({ phase: "editing", status: d.reason }, saving);
      say(d.reason);
    } else if (d.reason || (error instanceof ApiError && error.status === 422)) {
      // Any refusal the server explains (not a source literal, read_only, no_project…): the
      // reason as sent, the typed text kept, and no Retry — retrying can't change the answer.
      patch({ phase: "refused", reason: d.reason, status: "" }, saving);
      say(d.reason ? `${REFUSED_TITLE} ${d.reason}` : REFUSED_TITLE);
    } else {
      // A failed write with no reason. Retry re-sends the same revision: if this write did
      // land, the server answers 409 (the file's revision moved), so a retry never writes twice.
      patch({ phase: "failed", status: "Couldn't save. Your text is kept." }, saving);
      say("Couldn't save. Your text is kept.");
    }
  }
}

/** The one Undo: restore the literal the last save replaced, through the same revision and
 *  unsaved-draft checks (the request carries the Code pane's drafts, as save does). */
export async function undoTextEdit() {
  const { undo, undoing, edit } = useTextEdit.getState();
  if (!undo || undoing || edit?.phase === "saving") return;
  useTextEdit.setState({ undoing: true, undoAlert: null });
  const hadFocus = document.activeElement?.closest?.("[data-testid=preview-text-undo]") != null;
  const name = base(undo.file);
  try {
    await api.previewTextUndo({ dirty_files: dirtyFiles(undo.project) });
    useTextEdit.setState((s) => ({ undoing: false, undo: s.undo === undo ? null : s.undo }));
    say(`Text edit undone · ${name}`);
    if (hadFocus) restoreFocus(null);
  } catch (error) {
    const d = detailOf(error);
    if (d.code === "nothing") {
      useTextEdit.setState((s) => ({ undoing: false, undo: s.undo === undo ? null : s.undo }));
      if (hadFocus) restoreFocus(null);
      return;
    }
    const title = d.code === "dirty" ? `Can't undo: ${name} has unsaved changes in Code.`
      : d.code === "conflict" ? `Can't undo: ${name} changed after this text edit.`
      : "Couldn't undo the text edit.";
    useTextEdit.setState({ undoing: false, undoAlert: { status: d.code ? "warning" : "error", title, file: undo.file, project: undo.project } });
    say(title);
  }
}

export function dismissUndoAlert() {
  useTextEdit.setState({ undoAlert: null });
}

// ── The panel ──────────────────────────────────────────────────────────────────────────────

const GAP = 8; // var(--pl-space-2)

export type Placement =
  | { kind: "dock" }
  | { kind: "below" | "above" | "cover"; top: number }
  | { kind: "scroll"; dy: number };

/** Where the panel goes (§4.9), in px of the Preview pane: below the text if the measured
 *  panel fits there, else above it, else scroll the page so the text sits at the top with the
 *  panel below it (`dy`, once). Only when none of that fits (or the scroll was already asked)
 *  does it cover the text, clamped inside the pane. Off screen or unmeasured: dock at the
 *  bottom. `box` is in stream fractions; `pane` is the pane's height, `panel` the panel's. */
export function placePanel(box: Box | undefined, panel: number, pane: number, scrolled = false): Placement {
  const visible = box && box[2] > 0 && box[3] > 0 && box[0] < 1 && box[1] < 1;
  if (!visible || pane <= 0) return { kind: "dock" };
  const top = box[1] * pane, bottom = box[3] * pane;
  if (bottom + GAP + panel <= pane - GAP) return { kind: "below", top: bottom + GAP };
  if (top - GAP - panel >= GAP) return { kind: "above", top: top - GAP - panel };
  const text = Math.max(0, bottom - Math.max(top, 0));
  if (!scrolled && top > GAP && text + panel + 3 * GAP <= pane) return { kind: "scroll", dy: top - GAP };
  return { kind: "cover", top: Math.max(GAP, Math.min(bottom + GAP, pane - GAP - panel)) };
}

const percent = (n: number) => `${n * 100}%`;

function placementStyle(box: Box | undefined, where: Placement): CSSProperties {
  if (!box || where.kind === "dock" || where.kind === "scroll") {
    return { left: "var(--pl-space-2)", right: "var(--pl-space-2)", bottom: "var(--pl-space-2)" };
  }
  const left = `clamp(var(--pl-space-2), ${percent(box[0])}, 100% - min(28rem, 100% - 2 * var(--pl-space-2)) - var(--pl-space-2))`;
  return { left, top: where.top };
}

/** The editor panel over the Preview, shown while an edit for this project and run is open.
 *  `onAskEngineer` adds the element once to the composer's picks and focuses the message box. */
export function PreviewTextEditPanel({ project, run, box, onAskEngineer, onScroll }: {
  project: string;
  run: string;
  /** The element's last measured box (stream fractions), for placement. */
  box?: Box;
  onAskEngineer: (cursor: PickCursor) => void;
  /** Scroll the Preview page by `dy` console px, when neither below nor above the text fits. */
  onScroll?: (dy: number) => void;
}) {
  const edit = useTextEdit((s) => (s.edit && s.edit.project === project ? s.edit : null));
  const panelRef = useRef<HTMLDivElement>(null);
  // The panel's and the pane's measured heights: placement follows the real panel, not a guess.
  const [size, setSize] = useState({ panel: 0, pane: 0 });
  // The one page scroll asked for this edit's element, so its last box can follow it until
  // the element is measured again.
  const [shift, setShift] = useState<{ cursor: PickCursor; dy: number } | null>(null);
  const open = !!edit;
  const phaseNow = edit?.phase;
  useLayoutEffect(() => {
    const el = panelRef.current;
    if (!open || !el) return;
    const measure = () => {
      const panel = el.offsetHeight, pane = (el.offsetParent as HTMLElement | null)?.clientHeight ?? 0;
      setSize((s) => (s.panel === panel && s.pane === pane ? s : { panel, pane }));
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    if (el.offsetParent) observer.observe(el.offsetParent);
    return () => observer.disconnect();
  }, [open, phaseNow]);
  const cursor = edit?.cursor;
  const shifted = shift && shift.cursor === cursor && size.pane > 0 ? shift.dy / size.pane : 0;
  const anchor: Box | undefined = box ?? (cursor
    ? [cursor.box[0], cursor.box[1] - shifted, cursor.box[2], cursor.box[3] - shifted] : undefined);
  const scrolled = !!shift && shift.cursor === cursor;
  const want = placePanel(anchor, size.panel, size.pane, scrolled || !onScroll);
  const scrollBy = want.kind === "scroll" ? want.dy : 0;
  useEffect(() => {
    if (!scrollBy || !cursor || !onScroll) return;
    setShift({ cursor, dy: scrollBy });
    onScroll(scrollBy);
  }, [scrollBy, cursor, onScroll]);
  // Until the scroll lands, sit where it would if nothing could move (never a jump twice).
  const placed = want.kind === "scroll" ? placePanel(anchor, size.panel, size.pane, true) : want;
  // The DS Textarea takes no ref: reach the field through its label.
  const fieldWrap = useRef<HTMLLabelElement>(null);
  const heading = useRef<HTMLParagraphElement>(null);
  const titleId = useId();
  const statusId = useId();
  const composing = useRef(false);

  // A restart under an open edit: the element is gone, the typed text stays.
  useEffect(() => {
    if (edit && edit.run !== run) markTextEditGone();
  }, [edit, run]);

  // Focus the field and select its text once per entry or run move — never on a resize,
  // theme change or conflict.
  const select = edit?.select ?? 0;
  useLayoutEffect(() => {
    const field = fieldWrap.current?.querySelector("textarea");
    if (!select || !field) return;
    field.focus();
    field.select();
  }, [select]);
  const refused = edit?.phase === "refused";
  useLayoutEffect(() => {
    if (refused) heading.current?.focus();
  }, [refused]);

  if (!edit) return null;
  const { phase, runs, at } = edit;
  const runCount = runs.length;
  const conflicted = phase === "conflict" || phase === "dirty";
  // A refusal at save keeps the operator's typed text in view (read-only: Save can't help).
  const fieldShown = phase !== "checking" && (phase !== "refused" || edit.text !== edit.original);
  const saving = phase === "saving";
  const element = edit.cursor.tag.charAt(0).toUpperCase() + edit.cursor.tag.slice(1);

  function onKeyDown(e: KeyboardEvent<HTMLTextAreaElement>) {
    // IME composition owns Enter and Esc (including the confirming key event).
    if (composing.current || e.nativeEvent.isComposing || e.keyCode === 229) return;
    if (e.key === "Enter") {
      e.preventDefault();
      if (phase === "editing" || phase === "failed") void saveTextEdit();
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      closeTextEdit();
    } else if (e.key === "Tab" && !e.altKey && !e.ctrlKey && !e.metaKey) {
      // Unchanged: Tab / Shift+Tab move between the element's runs; past either end (or once
      // the text changed) focus follows the normal order. Not a focus trap.
      if (moveRun(e.shiftKey ? -1 : 1)) e.preventDefault();
    }
  }

  function onPaste(e: ClipboardEvent<HTMLTextAreaElement>) {
    if (/[\r\n]/.test(e.clipboardData.getData("text"))) {
      e.preventDefault();
      patch({ status: "Enter one line of text." });
      say("Enter one line of text.");
    }
  }

  function copyText() {
    void navigator.clipboard?.writeText(edit!.text).catch(() => undefined);
  }

  const where = edit.file ? `${edit.file}${edit.line ? `:${edit.line}` : ""}` : "";
  return (
    <div ref={panelRef} className="preview-text-edit" role="group" aria-labelledby={titleId} data-testid="preview-text-edit"
      data-phase={phase} data-place={placed.kind} style={placementStyle(anchor, placed)}
      onPointerDown={(e) => e.stopPropagation()} onClick={(e) => e.stopPropagation()}
      onDoubleClick={(e) => e.stopPropagation()}>
      <div className="preview-text-edit__head">
        <p className="preview-text-edit__title" id={titleId}>Edit text · {element}</p>
        {where ? <p className="preview-text-edit__file" data-testid="preview-text-edit-file">{where}</p> : null}
        {runCount > 1 && fieldShown ? (
          <div className="preview-text-edit__runs">
            <span>Text {at + 1} of {runCount}</span>
            <Button size="sm" variant="ghost" disabled={at === 0 || phase !== "editing" || edit.text !== edit.original}
              onClick={() => moveRun(-1)}>Previous text</Button>
            <Button size="sm" variant="ghost" disabled={at === runCount - 1 || phase !== "editing" || edit.text !== edit.original}
              onClick={() => moveRun(1)}>Next text</Button>
          </div>
        ) : null}
      </div>
      <div className="preview-text-edit__body">
        {refused ? (
          <div className="preview-text-edit__refused" data-testid="preview-text-edit-refused">
            <p className="preview-text-edit__heading" ref={heading} tabIndex={-1}>{REFUSED_TITLE}</p>
            {edit.reason ? <p className="preview-text-edit__reason">{edit.reason}</p> : null}
          </div>
        ) : null}
        {fieldShown ? (
          <label className="preview-text-edit__label" ref={fieldWrap}>
            <span>Text</span>
            <Textarea className="preview-text-edit__field" rows={1} value={edit.text}
              aria-describedby={statusId} readOnly={saving || refused} data-testid="preview-text-edit-field"
              onChange={(e) => setEditText(e.currentTarget.value)} onKeyDown={onKeyDown} onPaste={onPaste}
              onCompositionStart={() => { composing.current = true; }}
              onCompositionEnd={() => { composing.current = false; }} />
          </label>
        ) : null}
        {edit.status ? (
          conflicted || phase === "failed" || phase === "gone" ? (
            <Alert status={phase === "failed" ? "error" : "warning"} className="preview-text-edit__alert">
              <span id={statusId} data-testid="preview-text-edit-status">{edit.status}</span>
            </Alert>
          ) : (
            <p className="preview-text-edit__status" id={statusId} data-testid="preview-text-edit-status">{edit.status}</p>
          )
        ) : null}
        <div className="preview-text-edit__actions">
          {phase === "editing" || saving ? (
            <Button size="sm" variant="primary" disabled={saving} loading={saving} onClick={() => void saveTextEdit()}>Save</Button>
          ) : null}
          {phase === "failed" ? <Button size="sm" variant="primary" onClick={() => void saveTextEdit()}>Retry</Button> : null}
          {conflicted && edit.file ? (
            <Button size="sm" onClick={() => openCode({ project, path: edit.file!, line: edit.line ?? undefined, source: "link" })}>
              Open in Code
            </Button>
          ) : null}
          {phase === "gone" ? <Button size="sm" onClick={copyText}>Copy text</Button> : null}
          {refused ? (
            <Button size="sm" variant="primary" onClick={() => onAskEngineer(edit.cursor)}>Ask Engineer</Button>
          ) : null}
          <Button size="sm" variant="ghost" disabled={saving} onClick={() => closeTextEdit()}>Cancel</Button>
        </div>
      </div>
    </div>
  );
}

/** The Preview bar's one Undo (until the next successful text edit), and its refusal. */
export function TextEditUndo({ project }: { project: string }) {
  const undo = useTextEdit((s) => (s.undo?.project === project ? s.undo : null));
  const undoing = useTextEdit((s) => s.undoing);
  const saving = useTextEdit((s) => s.edit?.phase === "saving");
  if (!undo) return null;
  const name = base(undo.file);
  return (
    <Button size="sm" variant="ghost" aria-label={`Undo text edit in ${name}`} disabled={saving} loading={undoing}
      data-testid="preview-text-undo" onClick={() => void undoTextEdit()}>
      Undo
    </Button>
  );
}

export function TextEditUndoAlert({ project }: { project: string }) {
  const alert = useTextEdit((s) => (s.undoAlert?.project === project ? s.undoAlert : null));
  if (!alert) return null;
  return (
    <Alert status={alert.status} title={alert.title} onDismiss={dismissUndoAlert} className="preview-text-edit__undo-alert"
      action={<Button size="sm" onClick={() => openDiff(alert.project, alert.file)}>Open in Diff</Button>} />
  );
}

/** The live status region's text for the editor (polite). */
export function useTextEditAnnouncement() {
  return useTextEdit((s) => s.announce);
}
