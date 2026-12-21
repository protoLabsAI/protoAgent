import { indentWithTab } from "@codemirror/commands";
import { indentUnit } from "@codemirror/language";
import { gotoLine, openSearchPanel } from "@codemirror/search";
import { Compartment, EditorState, type Extension } from "@codemirror/state";
import { Decoration, EditorView, keymap } from "@codemirror/view";
import { oneDark } from "@codemirror/theme-one-dark";
import { MultiFileDiff } from "@pierre/diffs/react";
import { useToast } from "@protolabsai/ui/overlays";
import { useQueryClient } from "@tanstack/react-query";
import { basicSetup } from "codemirror";
import { MessageSquarePlus, Save, Search, WrapText } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";

import { onChatReady } from "../app/chatSlashPalette";
import { navigate } from "../app/palette/nav";
import { useUI } from "../state/uiStore";
import { prefillChatDraft } from "../chat/slashDispatch";
import { api, type FsFile } from "../lib/api";
import { copyText } from "../lib/clipboard";
import { dirty, fileId, putBuffer, useBuffers, type Buffer } from "./buffers";
import { diffQueryKey, fileQueryPrefix } from "./liveRefresh";
import type { CodeRef } from "./store";
import { useThemeMode } from "./themeMode";

async function grammar(lang: string): Promise<Extension> {
  switch (lang) {
    case "ts": case "tsx": case "js": case "jsx":
      return (await import("@codemirror/lang-javascript")).javascript({ typescript: lang.startsWith("ts"), jsx: lang.endsWith("x") });
    case "py": return (await import("@codemirror/lang-python")).python();
    case "json": case "jsonc": return (await import("@codemirror/lang-json")).json();
    case "md": case "mdx": return (await import("@codemirror/lang-markdown")).markdown();
    case "css": return (await import("@codemirror/lang-css")).css();
    case "html": return (await import("@codemirror/lang-html")).html();
    case "rs": return (await import("@codemirror/lang-rust")).rust();
    case "go": return (await import("@codemirror/lang-go")).go();
    case "java": return (await import("@codemirror/lang-java")).java();
    case "c": case "cpp": return (await import("@codemirror/lang-cpp")).cpp();
    case "yaml": return (await import("@codemirror/lang-yaml")).yaml();
    default: return [];
  }
}

const language = new Compartment();
const appearance = new Compartment();
const highlight = new Compartment();
const shortcuts = new Compartment();

// Let CodeMirror recognize both LF and CRLF on paste. Serialize the whole
// document using the original line ending, including text pasted from elsewhere.
function contents(buffer: Buffer): string {
  const eol = buffer.base.text?.includes("\r\n") ? "\r\n" : "\n";
  return buffer.state.doc.sliceString(0, undefined, eol);
}

function initialBuffer(base: FsFile): Buffer {
  const text = base.text ?? "";
  const state = EditorState.create({
    doc: text,
    extensions: [
      basicSetup, language.of([]), appearance.of([]), highlight.of([]), shortcuts.of([]),
      indentUnit.of(base.language === "py" ? "    " : "  "),
      EditorView.contentAttributes.of({ "aria-label": `Edit ${base.path}` }),
    ],
  });
  return { session: Symbol(), base, state, original: state.doc };
}

type Props = { current: CodeRef; seq: number; disk?: FsFile; reload: () => void };

export default function CodeEditor({ current, seq, disk, reload }: Props) {
  const id = fileId(current);
  const buf = useBuffers((s) => s.files[id]);
  const qc = useQueryClient();
  const toast = useToast();
  const mode = useThemeMode();
  const host = useRef<HTMLDivElement>(null);
  const view = useRef<EditorView | null>(null);
  const [wrap, setWrap] = useState(false);
  const [compare, setCompare] = useState(false);
  const [discard, setDiscard] = useState(false);
  useEffect(() => { setDiscard(false); setCompare(false); }, [disk?.revision]);
  const [cursor, setCursor] = useState({ line: 1, column: 1, selected: 0 });
  const modified = dirty(buf);
  const stale = !!disk && !!buf && buf.base.revision !== disk.revision;
  const canSave = modified && !buf?.saving && !stale && !!disk?.revision;

  // Only a clean buffer can track disk. In particular a background refresh, failed read
  // or a chip that opens a new line must never replace the operator's draft.
  useLayoutEffect(() => {
    if (disk?.revision && !modified && !buf?.saving && disk.revision !== buf?.base.revision) {
      putBuffer(id, initialBuffer(disk));
    }
  }, [disk, modified, buf?.saving, buf?.base.revision, id]);

  async function save() {
    const start = useBuffers.getState().files[id];
    if (!start?.base.revision || start.saving || !dirty(start) || start.base.revision !== disk?.revision) return;
    putBuffer(id, { ...start, saving: true, error: undefined });
    try {
      const text = contents(start);
      const { project, path, revision } = start.base;
      const result = await api.fsSave({ project, path, text, revision });
      // Typing may continue during the request. Advance the base only to what was sent.
      const base = { ...start.base, text, revision: result.revision };
      const prefix = fileQueryPrefix(project, path);
      // Cancel even initial loads of tabs reopened mid-save. Otherwise an old
      // response can arrive after the buffer becomes clean and replace its text.
      await qc.cancelQueries({ queryKey: prefix });
      qc.setQueriesData<FsFile>({ queryKey: prefix }, (old) => old?.revision === revision ? base : old);
      putBuffer(id, { ...useBuffers.getState().files[id], saving: false, original: start.state.doc, base });
      void qc.invalidateQueries({ queryKey: prefix });
      void qc.invalidateQueries({ queryKey: diffQueryKey(project) });
    } catch (err) {
      putBuffer(id, { ...useBuffers.getState().files[id], saving: false, error: err instanceof Error ? err.message : "Save failed." });
      void qc.invalidateQueries({ queryKey: fileQueryPrefix(current.project, current.path) });
    }
  }

  const saveRef = useRef(save);
  saveRef.current = save;
  // A reload creates a new session. A save keeps focus, selection and undo history.
  const session = buf?.session;
  useLayoutEffect(() => {
    const entry = useBuffers.getState().files[id];
    if (!entry || !host.current) return;
    function report(state: EditorState) {
      const { head, from, to } = state.selection.main;
      const line = state.doc.lineAt(head);
      setCursor({ line: line.number, column: head - line.from + 1, selected: to - from });
    }
    const editor = new EditorView({
      parent: host.current,
      state: entry.state,
      dispatchTransactions(transactions, instance) {
        instance.update(transactions);
        const state = instance.state;
        if (transactions.some((t) => t.docChanged || t.selection)) {
          report(state);
          const latest = useBuffers.getState().files[id];
          if (latest) putBuffer(id, { ...latest, state });
        }
      },
    });
    view.current = editor;
    editor.dispatch({ effects: shortcuts.reconfigure(keymap.of([
      { key: "Mod-s", run: () => { void saveRef.current(); return true; } }, indentWithTab,
    ])) });
    report(editor.state);
    void grammar(entry.base.language).then((ext) => {
      if (view.current === editor) editor.dispatch({ effects: language.reconfigure(ext) });
    }).catch(() => { /* The plain text editor remains usable offline. */ });
    return () => {
      view.current = null;
      editor.destroy();
    };
  }, [id, session]);

  useEffect(() => {
    view.current?.dispatch({ effects: appearance.reconfigure([mode === "dark" ? oneDark : [], wrap ? EditorView.lineWrapping : []]) });
  }, [mode, wrap, session]);

  useEffect(() => {
    const editor = view.current;
    if (!editor) return;
    const { doc } = editor.state;
    const from = Math.min(current.line ?? 1, doc.lines);
    const to = Math.min(current.endLine ?? from, doc.lines);
    const marks = [];
    if (current.line && current.source !== "tab") {
      for (let i = from; i <= to; i++) marks.push(Decoration.line({ class: "ide-reference" }).range(doc.line(i).from));
    }
    const decorations = Decoration.set(marks);
    const pos = marks.length ? doc.line(from).from : editor.state.selection.main.head;
    editor.dispatch({
      ...(marks.length ? { selection: { anchor: pos } } : {}),
      effects: [highlight.reconfigure(EditorView.decorations.compute(["doc"], (s) => s.doc === doc ? decorations : Decoration.none)), EditorView.scrollIntoView(pos, { y: "center" })],
    });
  }, [seq, current, session]);

  async function copyDraft(buffer: Buffer) {
    if (await copyText(contents(buffer))) toast({ tone: "success", title: "Draft copied", message: current.path });
    else toast({ tone: "error", title: "Couldn’t copy draft", message: "Select all in the editor and copy manually." });
  }

  function ask() {
    const state = view.current?.state;
    if (!state) return;
    const { from, to, empty } = state.selection.main;
    const start = state.doc.lineAt(from);
    const end = state.doc.lineAt(Math.max(from, to - 1));
    const range = start.number === end.number ? start.number : `${start.number}-${end.number}`;
    const code = empty ? start.text : state.sliceDoc(from, to);
    const fence = "`".repeat((code.match(/`{3,}/g) ?? []).reduce((n, run) => Math.max(n, run.length + 1), 3));
    const draft = `In ${current.project}/${current.path}:${range}${modified ? " (unsaved draft)" : ""}\n${fence}\n${code}\n${fence}\n\n`;
    const failed = () => toast({ tone: "error", title: "Could not open chat", message: "Your code is still in the editor." });
    const compose = () => onChatReady(() => { if (!prefillChatDraft(draft)) failed(); }, navigate, failed);
    if (useUI.getState().surfaceModal?.viewId === "code") {
      useUI.getState().closeSurfaceModal();
      requestAnimationFrame(compose);
    } else compose();
  }

  return (
    <div className="ide-editor">
      <div className="ide-tools">
        <button title="Find and replace" aria-label="Find and replace" onClick={() => view.current && openSearchPanel(view.current)}><Search size={14} /></button>
        <button title="Wrap lines" aria-label="Wrap lines" aria-pressed={wrap} onClick={() => setWrap(!wrap)}><WrapText size={15} /></button>
        <strong>{buf?.saving ? "Saving…" : modified ? "Unsaved" : "Saved"}</strong>
        <button title="Add selection or current line to a chat draft" disabled={cursor.selected > 16000} onClick={ask}><MessageSquarePlus size={14} />Ask</button>
        <button className="ide-save" disabled={!canSave} onClick={() => void save()} title="Save (⌘/Ctrl+S)"><Save size={14} />Save</button>
      </div>
      {(stale || buf?.error || !disk) && (
        <div className="ide-warning" role="alert">
          {disk && !disk.revision ? "This file can no longer be edited. Your draft is preserved."
            : stale ? "File changed on disk. Your draft is preserved." : buf?.error || "Waiting for a current copy from disk."}
          {modified && buf && <button onClick={() => void copyDraft(buf)}>Copy draft</button>}
          {disk?.text != null && !disk.truncated && stale && <button onClick={() => setCompare(!compare)}>{compare ? "Hide comparison" : "Compare"}</button>}
          {!disk?.revision && <button disabled={buf?.saving} onClick={reload}>Retry</button>}
          {disk && <button disabled={buf?.saving} onClick={() => {
            if (modified && !discard) { setDiscard(true); return; }
            if (disk.revision) putBuffer(id, initialBuffer(disk));
            else {
              // Drop only the draft. The open tab falls back to the read-only viewer.
              useBuffers.setState(({ files }) => {
                const next = { ...files };
                delete next[id];
                return { files: next };
              });
              reload();
            }
            setDiscard(false);
            setCompare(false);
          }}>{discard ? "Discard draft and reload" : "Reload disk"}</button>}
          {discard && <button onClick={() => setDiscard(false)}>Cancel</button>}
          {compare && stale && disk?.revision && buf && !buf.saving && (
            <button title="Keep the editor contents as an unsaved draft against this disk version" onClick={() => {
              const next = initialBuffer(disk);
              const state = next.state.update({ changes: { from: 0, to: next.state.doc.length, insert: buf.state.doc } }).state;
              putBuffer(id, { ...next, state });
              setCompare(false);
              setDiscard(false);
            }}>Keep draft for editing</button>
          )}
        </div>
      )}
      {compare && stale && disk?.text != null && !disk.truncated && buf && (
        <div className="ide-compare">
          <MultiFileDiff oldFile={{ name: current.path, contents: disk.text }} newFile={{ name: current.path, contents: contents(buf) }}
            options={{ themeType: mode, diffStyle: "unified", disableFileHeader: true }} />
        </div>
      )}
      <div className="ide-cm" ref={host} />
      <div className="ide-status">
        <button title="Go to line" onClick={() => view.current && gotoLine(view.current)}>Ln {cursor.line}, Col {cursor.column}</button>
        {cursor.selected > 0 && <span>{cursor.selected > 16000 ? "Select ≤16k to ask" : `${cursor.selected} selected`}</span>}
        <span>{buf?.base.text?.includes("\r\n") ? "CRLF" : "LF"}</span>
        <span>{buf?.base.language.toUpperCase()}</span>
      </div>
    </div>
  );
}
