/**
 * Workspace filesystem: server-side path pickers, the fs fence roots/projects (ADR 0095),
 * the code pane (ADR 0112), artifact refs and the Zed handoff.
 *
 * One domain slice of the console `api` object (#3822). `lib/api.ts` composes every slice
 * into the single `api` object importers, `vi.mock` and `vi.spyOn(api, …)` all use — so
 * never import `lib/api.ts` from here, and never call a sibling method via `api.`/`this.`
 * (cross-domain orchestration stays in `lib/api.ts`, where it goes through `api.`).
 */
import type { BrowseListing, FsProject, ManagedProjects } from "../types";
import { request } from "./http";

/** GET /api/fs/file (ADR 0112). `text` is lines start..end (1-based, inclusive); null when
 *  the file is binary. `truncated` = a server cap cut the read — page with start/end. */
export type FsFile = {
  project: string;
  path: string;
  size: number;
  /** null for a binary file (no lines to count). */
  line_count: number | null;
  start: number | null;
  end: number | null;
  /** A server cap cut the read: lines past `end` (page with start/end) and/or single lines
   *  past the per-line cap (each cut line ends with " … [line truncated]"). */
  truncated: boolean;
  language: string;
  binary: boolean;
  text: string | null;
  /** Only complete, editable documents have a save token. */
  revision?: string;
};

export type FsDiffFile = {
  path: string;
  status: "M" | "A" | "D" | "R" | "?";
  additions: number;
  deletions: number;
  binary: boolean;
  denied: boolean;
  /** A rename's previous path (status "R"). */
  old_path?: string;
  /** An untracked file over the server's 256 KB cap — listed, content not in `patch`. */
  too_large?: boolean;
};

/** GET /api/fs/diff (ADR 0112) — the working tree vs HEAD, untracked files included. */
export type FsDiff = {
  project: string;
  is_git: boolean;
  head?: string;
  branch?: string;
  files: FsDiffFile[];
  patch: string;
  truncated?: boolean;
};

/** GET /api/fs/stamp (ADR 0112) — a cheap fingerprint of the project's working tree (and,
 *  with `path`, of that file) for the code pane's fallback poll. Compare, never parse. */
export type FsStamp = {
  project: string;
  is_git: boolean;
  stamp: string;
  /** How long the server took, and whether that was past its slow threshold — the poll
   *  backs off on `slow` (absent on an older server: treated as fast). */
  elapsed_ms?: number;
  slow?: boolean;
  /** With `path`: that file's own fingerprint, unmoved by edits elsewhere in the tree
   *  (absent on an older server). */
  file?: string;
};

/** The Workspace Preview's dev server (agent_browser `preview.py`, `DevServer.to_dict`).
 *  `running` is true only once the server printed its own local URL (`url_confirmed`);
 *  until then `url` is the framework's expected address. `exit_code` set = it stopped. */
export type PreviewServer = {
  running: boolean;
  url_confirmed: boolean;
  url: string;
  framework: string;
  command: string;
  pid: number | null;
  exit_code: number | null;
  /** The server's last few output lines (absent on an older plugin). */
  log?: string[];
  /** When this run started (epoch seconds): the run's identity across mounts and reloads. */
  started_at?: number;
  /** The package.json revision the operator approved for this run — Retry echoes it, so a
   *  script edited since is a 409, never a silent re-run. "" = none recorded. */
  package_json_revision?: string;
  /** The predev/dev/postdev scripts that approval covered. */
  scripts?: Record<string, string>;
};

/** GET /api/plugins/agent_browser/preview — the one Preview session per instance. */
export type PreviewState = {
  project: string;
  device: string;
  presets: Record<string, { width: number; height: number }>;
  server: PreviewServer | null;
};

/** GET …/preview/command (operator only) — what Start will run, and the package.json
 *  revision the Start request must echo back (a mismatch is a 409). */
/** One DOM text node of a picked element (preview text edit, §4.9). `text` is the source
 *  literal's decoded text when editable; `code`/`reason` say why not otherwise. */
export type PreviewTextRun = { index: number; editable: boolean; text: string; code?: string; reason?: string };
export type PreviewTextResolve = {
  file: string | null;
  line: number | null;
  line_status: string;
  revision: string | null;
  tag: string;
  runs: PreviewTextRun[];
  first_editable: number | null;
};
/** The element the editor targets: the stream's element handle (never a path). */
export type PreviewTextTarget = { handle?: string; nonce?: string };

export type PreviewCommand = {
  command: string;
  cwd: string;
  framework: string;
  port: number | null;
  package_json_revision: string;
  scripts?: Record<string, string>;
};

/** One agent turn in the session's undo journal (GET /api/fs/undo, ADR 0112 turn-undo).
 *  `turn` is the server's id for the operator message that started the turn; `at` is when
 *  the turn first wrote a file (epoch seconds). Paths are project-relative when the turn
 *  touched one project (`project` set), else `<url-encoded project>/<path>`. */
export type UndoTurn = {
  turn: string;
  /** The A2A task id of the turn that journaled it — the id the console keeps on that turn's
   *  persisted messages (`ChatMessage.taskId`). The chat pairs journal and transcript turns by
   *  this id only; null for a turn journaled before it was recorded (it gets no block). */
  task: string | null;
  /** The journal holds a Preview before/after pair for this turn (GET /api/fs/undo/preview). */
  preview: boolean;
  at: number;
  project: string | null;
  paths: string[];
  not_undoable: { path: string; reason: string }[];
  changed_during_turn: string[];
  captured_during_command: string[];
  /** Writers the journal could not track (`run_command`, `delegate_to`, …), one per tool. */
  unrecorded: { tool: string; reason: string }[];
  undone_paths: string[];
  /** An unexpired redo record covers this turn (until the next operator message). */
  redoable: boolean;
};

/** 200 from POST /api/fs/undo (and /redo, which omits the undo-only fields). */
export type UndoResult = {
  restored: string[];
  not_restored: { path: string; reason: string }[];
  message: string;
  incomplete: boolean;
  incomplete_reasons: string[];
  captured_during_command?: string[];
  already_undone?: string[];
  not_redoable?: { path: string; reason: string }[];
};

/** The 409 `conflict` detail: nothing was written. */
export type UndoConflict = { path: string; reason: string };

/** One entry of a turn's variation set (GET /api/fs/undo/variants, ADR 0112 variations).
 *  The list starts with the built-in "Original" (`id: "original"`, the pre-turn state) and
 *  then the saved variations, oldest first. */
export type VariantRow = {
  id: string; label: string; at: number; active: boolean; paths: string[];
  /** Preview image URL when available. Metadata-only responses omit it (bd-kta.35). */
  screenshot?: string | null;
};

/** The turn's set: `variants` is empty when the turn holds no set. */
export type VariantList = {
  turn: string;
  active: string | null;
  max: number;
  variants: VariantRow[];
  not_included: UndoConflict[];
};

/** 200 from POST /api/fs/undo/variants/switch. */
export type VariantSwitchResult = {
  variant: string;
  written: string[];
  not_included: UndoConflict[];
  message: string;
};

const PREVIEW = "/api/plugins/agent_browser/preview";

export const workspaceApi = {
  // Server-side directory listing behind the path pickers. Deliberately the SERVER's
  // filesystem: the console may be configuring a different machine, and the browser's
  // own pickers can't produce an absolute path on it.
  browseDir(opts: { path?: string; files?: boolean; hidden?: boolean } = {}) {
    const qs = new URLSearchParams();
    if (opts.path) qs.set("path", opts.path);
    if (opts.files) qs.set("files", "true");
    if (opts.hidden) qs.set("hidden", "true");
    const q = qs.toString();
    return request<BrowseListing>(`/api/fs/browse${q ? `?${q}` : ""}`);
  },
  // `{project name: absolute root}` for the LIVE fs fence — the same registry the fs tools
  // resolve through (not /api/projects, which the fence can shadow). Backs the tool cards'
  // "open in editor" links, which join a tool's project-relative path onto its root.
  fsRoots() {
    return request<{ roots: Record<string, string> }>("/api/fs/roots");
  },
  // The code pane (ADR 0112): one file's text through the SAME fence read_file uses, and the
  // project's read-only working-tree diff vs HEAD. Both are GETs with no side effects.
  fsFile(project: string, path: string, range: { start?: number; end?: number } = {}) {
    const qs = new URLSearchParams({ project, path });
    if (range.start) qs.set("start", String(range.start));
    if (range.end) qs.set("end", String(range.end));
    return request<FsFile>(`/api/fs/file?${qs.toString()}`);
  },
  fsExplore(project: string, path: string, query: string) {
    const params = new URLSearchParams({ project, path, query });
    return request<{
      write: boolean;
      entries: { path: string; kind: "dir" | "file"; line?: number; preview?: string }[];
      truncated: boolean;
    }>(`/api/fs/explore?${params}`);
  },
  fsSave(body: { project: string; path: string; text: string } & ({ revision: string } | { create: true })) {
    return request<{ path: string; revision: string }>("/api/fs/file", { method: "POST", body });
  },
  fsDiff(project: string) {
    return request<FsDiff>(`/api/fs/diff?${new URLSearchParams({ project }).toString()}`);
  },
  fsStamp(project: string, path?: string) {
    const qs = new URLSearchParams({ project });
    if (path) qs.set("path", path);
    return request<FsStamp>(`/api/fs/stamp?${qs.toString()}`);
  },
  // The artifact plugin's chip metadata (#3617): for each id still in the store, its lifetime
  // version count and the oldest version it still keeps. An evicted/deleted id is absent.
  artifactRefs(ids: string[]) {
    return request<{
      artifacts: Record<string, { title: string; kind: string; version_count: number; oldest: number }>;
    }>(`/api/plugins/artifact/refs?${new URLSearchParams({ ids: ids.join(",") }).toString()}`);
  },
  // "Continue in Zed": offer this chat to the next agent thread the operator starts in Zed
  // under `project`'s root (no project = any folder). The protoagent-acp shim claims it on
  // session/new and continues the same A2A context. 120 s TTL, one-shot, latest wins.
  editorHandoff(body: { session_id: string; project?: string; path?: string; line?: number; title?: string }) {
    return request<{ id: string; expires_at: string; root: string | null }>("/api/editor/handoff", {
      method: "POST",
      body,
    });
  },
  // Open a fenced file in the HOST's `filesystem.editor_command` (the agent's open_in_editor,
  // for the console). 403 `not_local` unless this console runs on the server's machine.
  fsOpenInEditor(body: { project: string; path: string; line?: number }) {
    return request<{ ok: boolean; editor: string }>("/api/fs/open-in-editor", { method: "POST", body });
  },
  // Workspace Preview (the agent_browser plugin's preview session, docs/design/
  // engineer-workspace.md §4.3/§4.4). The Code pane binds the session to its project — a
  // different project stops the old dev server — and polls the state.
  previewState() {
    return request<PreviewState>(PREVIEW);
  },
  previewBindProject(project: string, signal?: AbortSignal) {
    return request<PreviewState>(`${PREVIEW}/project`, { method: "POST", signal, body: { project } });
  },
  previewDevice(device: string) {
    return request<PreviewState & { ok: boolean }>(`${PREVIEW}/device`, { method: "POST", body: { device } });
  },
  // Operator-only (a human credential): the exact command Start will run.
  previewCommand() {
    return request<PreviewCommand>(`${PREVIEW}/command`);
  },
  // Operator-only. Pressing Start is the operator's OK: it echoes the command and the
  // package.json revision the card showed, and the server refuses (409) if either changed.
  previewStart(body: { command: string; package_json_revision: string }) {
    return request<PreviewState & { ok: boolean }>(`${PREVIEW}/start`, { method: "POST", body });
  },
  // The shared browser session's toolbar route (open / reload / back / forward). A failed
  // command answers 200 with `{ok: false, error}`. `unlessOnOrigin`: leave a page already on
  // that origin alone (`skipped: true`).
  previewNav(action: "open" | "reload", url?: string, opts?: { unlessOnOrigin?: boolean }) {
    return request<{ ok: boolean; error?: string; skipped?: boolean }>("/api/plugins/agent_browser/nav", {
      method: "POST",
      body: url ? { action, url, ...(opts?.unlessOnOrigin ? { unless_on_origin: true } : {}) } : { action },
    });
  },
  // Preview text edit (§4.9, plugins/agent_browser/text_edit.py): the browser sends the
  // element handle, never a path. `dirty_files` are the Code pane's unsaved drafts; the server
  // refuses (409 `dirty`) a save or undo of a file with one. Structured refusals carry
  // `{code, reason, file?, text?}` on `ApiError.detail`.
  previewTextResolve(body: PreviewTextTarget & { run?: number }) {
    return request<PreviewTextResolve>(`${PREVIEW}/text-edit/resolve`, { method: "POST", body });
  },
  previewTextSave(body: PreviewTextTarget & {
    run: number; expected_text: string; new_text: string; revision: string; dirty_files: string[];
  }) {
    return request<{ file: string; line: number | null; revision: string; undo: boolean }>(
      `${PREVIEW}/text-edit/save`, { method: "POST", body });
  },
  previewTextUndo(body: { dirty_files: string[] }) {
    return request<{ file: string; revision: string; undone: boolean }>(`${PREVIEW}/text-edit/undo`, { method: "POST", body });
  },
  // Per-turn undo of agent edits (ADR 0112 turn-undo): the session's journal (metadata
  // only), undo/redo of a newest-first contiguous range (`paths` = only those files), and
  // the turn's Preview before/after pair. A 409 `conflict` carries `conflicts` on
  // `ApiError.detail` and means nothing was written.
  fsUndoList(session: string) {
    return request<{ session: string; turns: UndoTurn[] }>(`/api/fs/undo?${new URLSearchParams({ session })}`);
  },
  fsUndo(body: { session: string; turns: string[]; paths?: string[] }) {
    return request<UndoResult>("/api/fs/undo", { method: "POST", body });
  },
  fsRedo(body: { session: string; turns: string[]; paths?: string[] }) {
    return request<UndoResult>("/api/fs/undo/redo", { method: "POST", body });
  },
  // `{before: null, after: null}` when the turn has no pair (normal); ask only when the
  // list row's `preview` is true.
  // Variations of one turn (ADR 0112): the set (Original + saved ones), and flipping the
  // working tree to one of them. A 409 `conflict` carries `conflicts` on `ApiError.detail`
  // and means nothing was written.
  fsVariants(session: string, turn: string) {
    return request<VariantList>(`/api/fs/undo/variants?${new URLSearchParams({ session, turn })}`);
  },
  fsVariantSwitch(body: { session: string; turn: string; variant: string }) {
    return request<VariantSwitchResult>("/api/fs/undo/variants/switch", { method: "POST", body });
  },
  fsUndoPreview(session: string, turn: string) {
    return request<{ before: string | null; after: string | null }>(
      `/api/fs/undo/preview?${new URLSearchParams({ session, turn })}`,
    );
  },
  resolveMissingFolder(body: { name: string; path: string; action: "remove" | "relocate"; new_path?: string }) {
    return request<{ ok: boolean; board_projects: string[] }>("/api/settings/missing-folder", { method: "POST", body });
  },
  fsProjects() {
    return request<{ enabled: boolean; projects: FsProject[] }>("/api/settings/filesystem-projects");
  },
  // The ADR 0095 managed-projects registry. Never write it back through the fs-projects
  // POST above: that REPLACES `filesystem.projects`, so posting a registry-derived list
  // would silently materialize the projection and sever the registry link. The only
  // console edit is one project's access, through setProjectWrite below.
  managedProjects() {
    return request<ManagedProjects>("/api/projects");
  },
  // Switch one managed project between read-only and read-write (projectBoard-plugin#783).
  // PATCH edits only the `write` key in place — on the registry entry and on an explicit
  // fence entry that already mirrors it — so, unlike the fs-projects POST, it does not
  // materialize the registry. Setting the mode it already has is a 200 that writes nothing.
  // The optional declared path distinguishes rows sharing a display name.
  setProjectWrite(name: string, write: boolean, path?: string) {
    return request<{ ok: boolean; name: string; path: string; write: boolean }>(
      `/api/projects/${encodeURIComponent(name)}${path !== undefined ? `?path=${encodeURIComponent(path)}` : ""}`,
      { method: "PATCH", body: { write } },
    );
  },
  // `replace: true` because this editor genuinely IS a replace-list editor — the form
  // holds every root and removing a row is how you delete one. The server refuses an
  // unacknowledged removal (409) precisely so that callers which DIDN'T mean to replace
  // — a script posting one folder to "add" it — can't strip the fence silently (#2556).
  setFsProjects(projects: FsProject[]) {
    return request<{ ok: boolean; projects: FsProject[]; removed?: FsProject[] }>(
      "/api/settings/filesystem-projects",
      {
        method: "POST",
        body: { projects, replace: true },
      },
    );
  },
};
