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
};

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
