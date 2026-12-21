import type { EditorState, Text } from "@codemirror/state";
import { create } from "zustand";

import type { FsFile } from "../lib/api";
import type { CodeRef } from "./store";

// The dock unmounts whenever its neighbor opens. Keep documents and undo histories in
// memory for this window only. Only the existing Recent trail ever goes to storage.
export const fileId = (ref: Pick<CodeRef, "project" | "path">) => JSON.stringify([ref.project, ref.path]);

export type Buffer = {
  session: symbol;
  base: FsFile;
  original: Text;
  state: EditorState;
  saving?: boolean;
  error?: string;
};

export const dirty = (buf?: Buffer) => !!buf && !buf.state.doc.eq(buf.original);
export const useBuffers = create<{
  tabs: CodeRef[];
  files: Record<string, Buffer>;
}>(() => ({ tabs: [], files: {} }));

export function putBuffer(id: string, buffer: Buffer) {
  useBuffers.setState(({ files }) => ({ files: { ...files, [id]: buffer } }));
}

export function visit(ref: CodeRef) {
  const { tabs } = useBuffers.getState();
  const id = fileId(ref);
  if (tabs.some((t) => fileId(t) === id)) return;
  // Following a long run must not accumulate a tab for every tool call.
  const preview = tabs.find((t) => t.source === "follow" && !dirty(useBuffers.getState().files[fileId(t)]));
  if (preview && !useBuffers.getState().files[fileId(preview)]?.saving) closeBuffer(fileId(preview));
  useBuffers.setState((s) => ({ tabs: [...s.tabs, ref] }));
}

export function closeBuffer(id: string) {
  useBuffers.setState((s) => {
    const files = { ...s.files };
    delete files[id];
    return { files, tabs: s.tabs.filter((t) => fileId(t) !== id) };
  });
}

if (typeof window !== "undefined") {
  window.addEventListener("beforeunload", (event) => {
    if (Object.values(useBuffers.getState().files).some((b) => b.saving || dirty(b))) {
      event.preventDefault();
      event.returnValue = true;
    }
  });
}
