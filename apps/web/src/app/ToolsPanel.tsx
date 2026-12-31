import "./tools.css";

import { Input, Switch } from "@protolabsai/ui/forms";
import { useMutation, useQuery, useQueryClient, useSuspenseQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import { AlertTriangle, FolderTree, TerminalSquare } from "lucide-react";

import { Accordion, AccordionItem, PanelHeader } from "@protolabsai/ui/navigation";
import { ConfirmDialog, Dialog, useToast } from "@protolabsai/ui/overlays";
import { Badge, Button } from "@protolabsai/ui/primitives";
import { api } from "../lib/api";
import { errMsg } from "../lib/format";
import { queryKeys, toolsQuery } from "../lib/queries";
import { readKey, writeKey } from "../lib/storage";
import type { FsProject, ManagedProject } from "../lib/types";
import { PathPicker } from "../settings/PathPicker";
import { QuickSetting } from "../settings/QuickSetting";
import { useUI } from "../state/uiStore";
import { StagePanel } from "./ErrorBoundary";
import { PythonRuntimeCard } from "./PythonRuntimeCard";

// Runtime → Tools: the live tool inventory the lead agent + subagents can call.
// Core tools group by subsystem; plugin tools group by the PLUGIN that brought them
// (backend stamps the category); MCP tools by server. Order: core subsystems first
// (CORE_ORDER), then plugin groups (alpha), then MCP — so the baseline reads top-down
// and everything an extension adds sits below it. Searchable; a search expands matches.
// Every row carries an on/off switch editing the tools.disabled denylist — a toggled-off
// tool stays listed (the backend catalogs dropped tools too) so it can be re-enabled.

// Core subsystem order. Plugin/MCP group names are dynamic, so they're NOT listed here —
// they sort after core by source rank (below).
const CORE_ORDER = [
  "General", "Filesystem", "Skills", "Web & research", "Memory", "Scheduler",
  "Inbox", "Tasks", "Goals", "Delegation", "Workflows", "Discovery",
];
// core baseline first, then plugin-contributed, then MCP.
const SOURCE_RANK: Record<string, number> = { core: 0, plugin: 1, mcp: 2 };

function ToolsBody() {
  const { data } = useSuspenseQuery(toolsQuery());
  const [q, setQ] = useState("");
  const queryClient = useQueryClient();
  const toast = useToast();

  // Deep-link from a chat tool card's "Manage" (#1803): the target tool name arrives as a
  // one-shot in the UI store. Prefill the search with it — that both filters to the tool and
  // auto-expands its group (the AccordionItem's defaultOpen keys off a non-empty query) — then
  // highlight the row and consume the one-shot so a later manual search isn't hijacked.
  const toolsTarget = useUI((s) => s.toolsTarget);
  const setToolsTarget = useUI((s) => s.setToolsTarget);
  const [highlight, setHighlight] = useState<string | null>(null);
  useEffect(() => {
    if (!toolsTarget) return;
    setQ(toolsTarget);
    setHighlight(toolsTarget);
    setToolsTarget(null);
  }, [toolsTarget, setToolsTarget]);
  // The highlight is a momentary "here it is" cue, not a persistent selection — drop it after
  // it's drawn the eye (the prefilled search stays, so the row remains in view).
  useEffect(() => {
    if (!highlight) return;
    const t = setTimeout(() => setHighlight(null), 2600);
    return () => clearTimeout(t);
  }, [highlight]);
  // Scroll the just-highlighted row into view once it mounts (the search remounts the sections).
  const scrollToTarget = (el: HTMLDivElement | null) => {
    if (el) el.scrollIntoView({ block: "center", behavior: "smooth" });
  };

  // Per-row on/off = editing the tools.disabled denylist — the same config the YAML /
  // central-settings route writes, enforced over the FULL assembled set (#1612), so a
  // switch here and `tools.disabled: [run_command]` are literally the same thing.
  const toggle = useMutation({
    mutationFn: ({ next }: { name: string; enabled: boolean; next: string[] }) =>
      api.saveSettings({ "tools.disabled": next }, "agent"),
    // Optimistic flip so the switch tracks the click; the settled refetch below is
    // authoritative (the save hot-rebuilds the graph and its bound/disabled catalog).
    onMutate: async ({ name, enabled, next }) => {
      const key = toolsQuery().queryKey;
      await queryClient.cancelQueries({ queryKey: key });
      const prev = queryClient.getQueryData(key);
      queryClient.setQueryData(key, (old: typeof data | undefined) =>
        old && {
          ...old,
          tools: old.tools.map((t) => (t.name === name ? { ...t, enabled } : t)),
          // A subagent-only row was never in `count` (the lead's wired tools).
          count: old.tools.some((t) => t.name === name && t.subagent_only) ? old.count : old.count + (enabled ? 1 : -1),
          disabled: next,
        });
      return { key, prev };
    },
    // On failure, roll the optimistic flip back to the snapshot NOW — the settled
    // refetch is authoritative but can itself fail (often for the same reason the
    // save did), which would strand the never-persisted state in the cache; onToggle
    // computes the next payload from that cache, so a stale flip would compound.
    onSuccess: (r, _vars, ctx) => {
      if (r.ok) return;
      if (ctx?.prev !== undefined) queryClient.setQueryData(ctx.key, ctx.prev);
      toast({ tone: "error", title: "Toggle failed", message: r.messages.join(" · ") });
    },
    onError: (e, _vars, ctx) => {
      if (ctx?.prev !== undefined) queryClient.setQueryData(ctx.key, ctx.prev);
      toast({ tone: "error", title: "Toggle failed", message: errMsg(e) });
    },
    onSettled: (_r, _e, _vars, ctx) => {
      void queryClient.invalidateQueries({ queryKey: ctx?.key ?? queryKeys.tools });
      // tools.disabled's current value also renders in the settings schema (central home).
      void queryClient.invalidateQueries({ queryKey: queryKeys.settings });
    },
  });

  // Turning execute_code on is the one switch here that lets the agent run code it wrote
  // itself. Say so once, in plain words, before it takes effect (per browser — a reminder,
  // not a lock; the setting itself is the control).
  const [confirmRunCode, setConfirmRunCode] = useState(false);
  const requestToggle = (name: string, enabled: boolean) => {
    if (shouldConfirmRunCode(name, enabled)) {
      setConfirmRunCode(true);
      return;
    }
    onToggle(name, enabled);
  };

  const onToggle = (name: string, enabled: boolean) => {
    // Edit the RAW denylist the backend echoes (freshest cache copy, so rapid toggles
    // compound instead of clobbering) — never recompute it from the visible rows, or a
    // stale entry (a disabled tool from a since-removed plugin) would be silently lost.
    const cur = queryClient.getQueryData(toolsQuery().queryKey)?.disabled ?? data.disabled;
    const next = cur.filter((n) => n !== name);
    if (!enabled) next.push(name);
    toggle.mutate({ name, enabled, next });
  };

  const query = q.trim().toLowerCase();
  const tools = query
    ? data.tools.filter((t) =>
        `${t.name} ${t.description} ${t.source} ${t.category ?? ""}`.toLowerCase().includes(query))
    : data.tools;

  // Group by category. Each group is homogeneous in source (a core subsystem, one
  // plugin's tools, or MCP), so the group's source = its first tool's.
  const groups = new Map<string, typeof tools>();
  for (const t of tools) {
    const cat = t.category || "General";
    (groups.get(cat) ?? groups.set(cat, []).get(cat)!).push(t);
  }
  const groupSource = (cat: string) => groups.get(cat)![0]?.source ?? "core";
  // Order by source rank (core → plugin → MCP); within core by CORE_ORDER (then alpha
  // for any unlisted core group), within plugin/MCP alphabetically.
  const ordered = [...groups.keys()].sort((a, b) => {
    const sa = SOURCE_RANK[groupSource(a)] ?? 1, sb = SOURCE_RANK[groupSource(b)] ?? 1;
    if (sa !== sb) return sa - sb;
    if (groupSource(a) === "core") {
      const ia = CORE_ORDER.indexOf(a), ib = CORE_ORDER.indexOf(b);
      const ra = ia === -1 ? 99 : ia, rb = ib === -1 ? 99 : ib;
      if (ra !== rb) return ra - rb;
    }
    return a.localeCompare(b);
  });

  // The header counts the switches the list shows: every row is either on or off, so the
  // two numbers always add up to the rows below (a subagent-only row is on, just not the
  // lead's — its row says so).
  const off = data.tools.filter((t) => !t.enabled).length;
  const on = data.tools.length - off;
  return (
    <>
      <PanelHeader title="Tools" kicker={`What the agent can do · ${on} on · ${off} off`} />
      <div className="stage-body">
        {/* Managed Python runtime (ADR 0094) — only renders on a frozen desktop build with
            a gap to close (unprovisioned / stale baseline / install in flight), so source
            runs never see it. Beside the execute_code toggle because that's the capability
            it unblocks. */}
        <PythonRuntimeCard />
        {/* The shell/fs execution policy + Work folders used to float here, above the search,
            governing tools most of the list isn't. They now live INSIDE the Filesystem group
            (below), contextual to the tools they gate — the search is the first control. */}
        <Input
          className="playbook-search"
          type="search"
          placeholder="Search tools…"
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
        {ordered.length ? (
          <Accordion className="tools-groups">
            {ordered.map((cat, i) => {
              const items = groups.get(cat)!;
              const offCount = items.filter((t) => !t.enabled).length;
              return (
                <AccordionItem
                  // Re-key on the query so a search remounts the sections with the
                  // "expand every match" defaultOpen (defaultOpen only applies on mount).
                  key={`${cat}::${query}`}
                  defaultOpen={Boolean(query) || i === 0}
                  title={
                    <span className="tools-group-head">
                      {cat}
                      <Badge status="neutral">{items.length}</Badge>
                      {/* The group is homogeneous in source, so the source belongs on the
                          GROUP, not repeated on every row. Core is the baseline (no chip);
                          plugin/MCP groups get a chip naming where the tools came from. */}
                      {groupSource(cat) !== "core" ? (
                        <Badge status="neutral">{sourceLabel(groupSource(cat), cat)}</Badge>
                      ) : null}
                      {offCount ? <Badge status="warning">{offCount} off</Badge> : null}
                    </span>
                  }
                >
                  <div className="tools-list">
                    {/* Contextual group settings (ADR 0048): the shell/fs EXECUTION policy (enable ·
                        run · approval · /bypass · auto-approve list) and the Work-folders fence live WITH the tools they
                        gate — chips on the group that open a dialog (like a plugin's Configure), not
                        global chrome above the search. Same /api/settings + fs-projects save paths. */}
                    {cat === "Filesystem" ? (
                      <div className="tools-group-actions">
                        <QuickSetting
                          keys={[
                            "filesystem.enabled",
                            "filesystem.allow_run",
                            "filesystem.run_requires_approval",
                            "filesystem.bypass_allowed",
                            "filesystem.run_auto_approve",
                            "filesystem.write_requires_approval",
                            "filesystem.delete_requires_approval",
                            // The code pane toolset (ADR 0112 amendment) — show_code + the
                            // console's project editor and diff viewer, off by default.
                            "filesystem.code_pane",
                          ]}
                          title="Shell & filesystem tools"
                          label="Shell & filesystem tools"
                          icon={<TerminalSquare size={15} />}
                        />
                        <WorkFoldersButton />
                      </div>
                    ) : null}
                    {items.map((t) => (
                      <div
                        className={`tools-row${t.enabled ? "" : " tools-row--off"}${t.name === highlight ? " tools-row--target" : ""}`}
                        key={t.name}
                        ref={t.name === highlight ? scrollToTarget : undefined}
                      >
                        {/* What the tool does leads, in body text; its code name sits under it,
                            small and muted (still monospace — it's what search and chat show). */}
                        <div className="tools-row-main">
                          {t.description ? <span className="tools-desc">{t.description}</span> : null}
                          <code className="tools-name">{t.name}</code>
                          {t.subagent_only ? <span className="tools-note">Only helper agents can use this</span> : null}
                        </div>
                        <Switch
                          checked={t.enabled}
                          onCheckedChange={(v) => requestToggle(t.name, v)}
                          aria-label={`Toggle ${t.name}`}
                        />
                      </div>
                    ))}
                  </div>
                </AccordionItem>
              );
            })}
          </Accordion>
        ) : null}
        {tools.length === 0 ? <p className="muted">No tools match.</p> : null}
      </div>
      <ConfirmDialog
        open={confirmRunCode}
        title="Let the agent run code?"
        confirmLabel="Turn on"
        onClose={() => setConfirmRunCode(false)}
        onConfirm={() => {
          acknowledgeRunCode();
          setConfirmRunCode(false);
          onToggle(RUN_CODE_TOOL, true);
        }}
      >
        <p>
          With this on, the agent can write Python scripts and run them on this computer. The scripts run as you: they
          can read and change your files and use the network, and nothing asks you first.
        </p>
        <p>The allowed-sites list in Settings doesn’t apply to them. Leave this off if the agent reads web pages or files you don’t trust.</p>
      </ConfirmDialog>
    </>
  );
}

// The chip on a plugin / MCP group. The backend stamps the group's category with the plugin's
// display name or the MCP server's name, falling back to a bare "Plugin" / "MCP" when it
// can't tell which one — say "a plugin" then, never "From Plugin".
function sourceLabel(source: string, category: string): string {
  if (source === "mcp") return category === "MCP" ? "From an MCP server" : `From ${category}`;
  return category === "Plugin" ? "From a plugin" : `From ${category}`;
}

const RUN_CODE_TOOL = "execute_code";
const RUN_CODE_ACK_KEY = "protoagent.runCodeAcknowledged";

// A per-browser "you've been told" flag. Storage can be unavailable (private window, blocked
// site data): then the reminder simply shows again, which is the safe way to fail.
export function runCodeAcknowledged(): boolean {
  return readKey("local", RUN_CODE_ACK_KEY) === "1";
}

/** Whether flipping `name` to `enabled` should stop for the run-code reminder first: only
 *  turning execute_code ON, and only until this browser has been told once. */
export function shouldConfirmRunCode(name: string, enabled: boolean): boolean {
  return name === RUN_CODE_TOOL && enabled && !runCodeAcknowledged();
}

export function acknowledgeRunCode(): void {
  writeKey("local", RUN_CODE_ACK_KEY, "1"); // a failed write just means it is shown again
}

export function ToolsPanel() {
  return (
    <StagePanel label="tools">
      <ToolsBody />
    </StagePanel>
  );
}

// Work folders as a dialog (ADR 0048) — a labeled chip on the Filesystem group opens the fenced
// fs-roots editor in a dialog, contextual to the tools it governs (the shell/fs policy chip beside
// it does the same for the scalar toggles). Not global chrome above the search anymore.
function WorkFoldersButton() {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button variant="ghost" size="sm" type="button" onClick={() => setOpen(true)}>
        <FolderTree size={15} /> Work folders
      </Button>
      {open ? (
        <Dialog open padding="roomy" onClose={() => setOpen(false)} title="Work folders" width={520}>
          <ManagedProjectsList />
          <FsProjectsEditor />
        </Dialog>
      ) : null}
    </>
  );
}

// Mirrors the backend's `_falsey` (graph/config_load.py). The registry's `fs` / `write` values
// can arrive as strings from JSON, an env overlay or a hand-edit — `"false"` is a truthy
// string in JS exactly as it is in Python. A bare `p.fs === false` here would label a
// project read-write in the console while the backend correctly kept it OUT of the fence:
// the same report-vs-enforce divergence this panel exists to expose, one layer up.
// Keep in step with _FALSE_STRINGS on the Python side.
// ONE predicate: absent already answers "no" (both `fs` and `write` default to yes when
// the key is missing), so a separate optedOut() wrapper was pure delegation.
const FALSE_STRINGS = new Set(["false", "no", "off", "0", ""]);
const isNo = (v: unknown): boolean => {
  if (v === undefined || v === null) return false; // absent = not a "no"
  if (typeof v === "string") return FALSE_STRINGS.has(v.trim().toLowerCase());
  return !v;
};

// The ADR 0095 managed-projects registry. Registration is still a YAML edit; the one thing
// editable here is each project's read-only / read-write access (ManagedProjectRow,
// projectBoard-plugin#783). Renders nothing at all when nothing is registered, so the 99% who
// haven't opted in see no new chrome.
//
// It sits above the Work-folders editor because that's the pairing that matters: an explicit
// `filesystem.projects` WINS over the registry (what makes ADR 0095 non-regressing), so a
// fully-populated registry can be sitting there driving nothing. Declared-but-not-enforced is
// exactly the drift 0095 exists to kill, so the one thing this must never do is show a tidy
// list of projects that aren't in effect without saying so.
export function ManagedProjectsList() {
  const query = useQuery({ queryKey: ["managed-projects"], queryFn: () => api.managedProjects() });
  const data = query.data;
  if (!data || data.projects.length === 0) return null;

  const shadowed = data.fence_source === "explicit";
  const unbound = data.fence_source === "unbound";
  // Duplicate names are dropped by the backend projection (first wins), so a second
  // row with the same name is real config the operator should see — keyed by index
  // so React doesn't collapse the two into one.
  const rowKey = (p: (typeof data.projects)[number], i: number) => `${p.name}-${i}`;

  return (
    <div className="fs-projects">
      <p className="fleet-section-label">Managed projects</p>
      <p className="setup-hint">
        Projects from your config file. Switch each between read-only and read-write.
      </p>
      {shadowed ? (
        <p className="fs-projects-warning" role="alert">
          <AlertTriangle size={14} />
          <span>
            The Work folders below are set explicitly, which overrides the registry — these
            projects are registered but are <strong>not</strong> fencing anything. Clear the
            folders below to let the registry drive the fence.
          </span>
        </p>
      ) : null}
      {unbound ? (
        <p className="fs-projects-warning" role="alert">
          <AlertTriangle size={14} />
          <span>
            {/* Two ways to be unbound, and they need different advice: every entry opted
                out (deliberate — just say what it means), or every folder is gone (a
                mistake — say how to fix it). */}
            {data.projects.every((p) => isNo(p.fs)) ? (
              <>
                The agent can't open any files. No project allows file access. To allow it,
                turn file access on for a project in your config file.
              </>
            ) : (
              // These paths live in the config file, not in an editor below — so the fix
              // points there (the Work folders editor's own warning says "the paths below").
              <>
                The agent can't open any files. None of these projects' folders exist. Restore
                them, or fix the paths in your config file.
              </>
            )}
          </span>
        </p>
      ) : null}
      {data.projects.map((p, i) => (
        <ManagedProjectRow key={rowKey(p, i)} project={p} index={i} shadowed={shadowed} />
      ))}
    </div>
  );
}

type ProjectAccess = "no fs" | "read-only" | "no delete" | "read-write";
const projectAccess = (p: ManagedProject): ProjectAccess => {
  if (isNo(p.fs)) return "no fs";
  if (isNo(p.write)) return "read-only";
  return p.no_delete ? "no delete" : "read-write";
};

// One registry row, with the switch that moves the project between read-only and read-write
// (projectBoard-plugin#783). Each row owns its mutation so "Saving…" and a failure belong to
// that row alone. PATCH /api/projects/{name} edits only `write` in place — never route this
// through the fs-projects POST below, which would materialize the registry into explicit Work
// folders and sever the link. No optimistic flip: the switch reads the server's `write`, and
// the mutation stays pending until the refetch lands, so it never shows a state that isn't saved.
function ManagedProjectRow({ project: p, index, shadowed }: { project: ManagedProject; index: number; shadowed: boolean }) {
  const qc = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const access = projectAccess(p);
  const writable = !isNo(p.write);
  const errorId = `mp-err-${index}`;
  const setWrite = useMutation({
    mutationFn: (write: boolean) => api.setProjectWrite(p.name, write, p.path),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["managed-projects"] }),
  });

  return (
    <>
      <div className="fs-projects-row">
        <span>
          {p.name}
          {p.github ? ` · ${p.github}` : ""}
        </span>
        {access === "no fs" ? (
          // No fence entry to switch — an empty cell keeps the badges in one column.
          <span className="fs-projects-write" />
        ) : (
          <label className="fs-projects-write">
            <Switch
              checked={writable}
              disabled={shadowed || setWrite.isPending}
              aria-label={`Allow writes in ${p.name}`}
              aria-busy={setWrite.isPending ? "true" : undefined}
              aria-describedby={setWrite.isError ? errorId : undefined}
              title={shadowed ? "Explicit Work folders override the registry" : undefined}
              // Raising access asks first; lowering it is the safe direction and runs at once.
              onCheckedChange={(v: boolean) => (v ? setConfirming(true) : setWrite.mutate(false))}
            />
            <span aria-hidden>{setWrite.isPending ? "Saving…" : "write"}</span>
          </label>
        )}
        <Badge status={p.exists === false ? "error" : p.fenced ? "success" : "neutral"}>
          {p.exists === false ? "missing" : access}
        </Badge>
      </div>
      {setWrite.isError ? (
        <p className="fs-projects-error" role="alert" id={errorId}>
          Couldn't change access: {errMsg(setWrite.error)}
        </p>
      ) : null}
      <ConfirmDialog
        open={confirming}
        title={`Let coders edit files in ${p.name}?`}
        confirmLabel="Allow writes"
        onClose={() => setConfirming(false)}
        onConfirm={() => {
          setConfirming(false);
          setWrite.mutate(true);
        }}
      >
        <p>
          The agent and its coding delegates will be able to create, change{p.no_delete ? "" : " and delete"} files
          in this folder. You can switch it back to read-only here at any time.
        </p>
      </ConfirmDialog>
    </>
  );
}

// Work-folder editor for the fenced fs roots (`filesystem.projects`, ADR 0007) — the fenced
// roots list (the shell/fs policy chip covers the scalar toggles). Replace-list semantics, same
// as the MCP servers editor. Saving with any folder present also enables fs tools.
export function FsProjectsEditor() {
  const toast = useToast();
  const qc = useQueryClient();
  const query = useQuery({ queryKey: ["fs-projects"], queryFn: () => api.fsProjects() });
  const [rows, setRows] = useState<FsProject[] | null>(null);
  useEffect(() => {
    if (query.data && rows === null) setRows(query.data.projects);
  }, [query.data, rows]);

  const save = useMutation({
    mutationFn: (projects: FsProject[]) => api.setFsProjects(projects),
    onSuccess: (res) => {
      setRows(res.projects);
      void query.refetch();
      // Saving here is the very thing that flips the registry's fence_source: adding
      // explicit folders SHADOWS the registry, clearing them hands the fence back. The
      // Managed projects list sits directly above in this dialog, so without this it
      // would keep showing the pre-save shadowing state — stale about the action the
      // operator just took.
      void qc.invalidateQueries({ queryKey: ["managed-projects"] });
      toast({ tone: "success", title: "Folders saved", message: "The agent can open files in these folders." });
    },
    onError: (e: Error) => toast({ tone: "error", title: "Couldn't save folders", message: errMsg(e) }),
  });

  if (query.isLoading || rows === null) return null;
  // Compare on the EDITABLE fields only — the server also returns `exists`, which a
  // refetch would fold into query.data but never into the row the editor round-trips,
  // leaving Save falsely armed right after a successful save.
  const editable = (list: FsProject[]) => JSON.stringify(list.map((r) => [r.path, r.write, r.name ?? ""]));
  const savedRows = query.data?.projects ?? [];
  const dirty = editable(rows) !== editable(savedRows);
  // A folder that vanished after it was saved (renamed / unmounted / external drive) is
  // dropped when the tools are built; if that was the last one the agent loses the whole
  // filesystem toolset. The API can't refuse it after the fact, so say it here.
  const missing = savedRows.filter((r) => r.exists === false);
  const allMissing = savedRows.length > 0 && missing.length === savedRows.length;

  return (
    <div className="fs-projects">
      <p className="fleet-section-label">Work folders</p>
      <p className="setup-hint">
        The folders the filesystem tools may read{" "}
        (and, per-folder, write). The agent can't reach anything outside this list.
      </p>
      {missing.length ? (
        <p className="fs-projects-warning" role="alert">
          <AlertTriangle size={14} />
          <span>
            {allMissing
              ? "The agent can't open any files. None of these folders exist. Restore them, or fix or remove the paths below."
              : `${missing.length} folder${missing.length > 1 ? "s are" : " is"} missing and skipped — the agent can't reach ${missing.length > 1 ? "them" : "it"}.`}
          </span>
        </p>
      ) : null}
      {rows.map((row, i) => (
        <div key={i} className="fs-projects-row">
          <PathPicker
            value={row.path}
            ariaLabel="Folder path"
            invalid={savedRows[i]?.exists === false && savedRows[i]?.path === row.path}
            onChange={(v) => setRows(rows.map((r, j) => (j === i ? { ...r, path: v } : r)))}
          />
          <label className="fs-projects-write">
            <Switch
              checked={row.write}
              onCheckedChange={(v: boolean) => setRows(rows.map((r, j) => (j === i ? { ...r, write: v } : r)))}
            />
            <span>write</span>
          </label>
          <Button variant="ghost" onClick={() => setRows(rows.filter((_, j) => j !== i))} aria-label="Remove folder">
            ✕
          </Button>
        </div>
      ))}
      <div className="fs-projects-actions">
        <Button onClick={() => setRows([...rows, { path: "", write: false }])}>Add folder</Button>
        <Button
          variant="primary"
          disabled={!dirty || save.isPending || rows.some((r) => !r.path.trim())}
          onClick={() => save.mutate(rows)}
        >
          {save.isPending ? "Saving…" : "Save folders"}
        </Button>
      </div>
    </div>
  );
}
