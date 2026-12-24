// The Code pane's Preview view (docs/design/engineer-workspace.md §4.3/§4.4): the current
// project's dev server, shown through the agent_browser plugin's EXISTING stream client (its
// panel page in `?embed=preview` mode, hosted by the same PluginView frame + token handshake
// every plugin view uses) — no second viewer. The plugin's preview session follows the pane's
// project: binding a different project stops the old dev server.
//
// States: not started (Empty + "Start dev server" — or "Serve this folder" for a plain HTML
// folder with no dev script — pressing it is the operator's OK, posted with the command and
// package.json revision the card showed; with neither, "Ask Engineer" and no Start), loading (Spinner + last log
// line, Skeleton over the frame; the address is "not confirmed" until the server prints it),
// running (address · Reload · size · Pick, and a device frame), failed (error Alert with the
// last 6 log lines, "Ask Engineer to fix" and "Retry"). Retry echoes the package.json revision
// the operator APPROVED for that run (reported by the session), so a script edited since is a
// 409 and the Start card — with "What runs" open and the change marked — comes back.
import { DropdownSelect } from "@protolabsai/ui/forms";
import { InlineFrameCard } from "@protolabsai/ui/ai";
import { Alert, Spinner } from "@protolabsai/ui/data";
import { Menu, MenuItem, MenuLabel, MenuSeparator } from "@protolabsai/ui/menu";
import { Tooltip, useToast } from "@protolabsai/ui/overlays";
import { Badge, Button, Empty } from "@protolabsai/ui/primitives";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Columns3, MessageSquarePlus, MonitorPlay, MonitorSmartphone, MousePointerClick, Play, RotateCw } from "lucide-react";
import { useEffect, useId, useLayoutEffect, useRef, useState, useSyncExternalStore, type MouseEvent } from "react";

import { onChatReady } from "../app/chatSlashPalette";
import { navigate } from "../app/palette/nav";
import { PluginView } from "../app/PluginView";
import { chatStore } from "../chat/chat-store";
import { prefillChatDraft } from "../chat/slashDispatch";
import { turnPick, type PickLocator } from "../chat/turnPicks";
import { turnProjects } from "../chat/turnUndo";
import { useVariationSet, VARIATION_FLIPPED } from "../chat/variations";
import { api, ApiError, type PreviewCommand, type PreviewServer, type PreviewState } from "../lib/api";
import { useIsMobile } from "../lib/useIsMobile";
import { useUI } from "../state/uiStore";
import { PreviewCompare, useComparisonFrames } from "./PreviewCompare";
import { usePreviewPicks } from "./PreviewPicks";
import {
  announceLocked, LOCKED_TEXT, openTextEdit, PreviewTextEditPanel, TextEditUndo, TextEditUndoAlert, useTextEdit,
  useTextEditAnnouncement, useTextEditOpen,
} from "./PreviewTextEdit";
import { markRetryRefused, useCodeViewer } from "./store";

/** The plugin page the frame hosts: the Browser panel's stream client without its toolbar. */
export const PREVIEW_STREAM_PATH = "/plugins/agent_browser/panel?embed=preview";
const STREAM_VIEW = { id: "preview", label: "Preview", path: PREVIEW_STREAM_PATH };

export const previewStateKey = (project: string) => ["code-pane-preview", project] as const;
const commandKey = (project: string) => ["code-pane-preview-command", project] as const;

/** The pane width decides the bar (§3): full, ~700px beside chat (compact), 360px (phone). */
export type PreviewLayout = "full" | "compact" | "phone";
export function previewLayout(width: number): PreviewLayout {
  if (width > 0 && width < 480) return "phone";
  if (width > 0 && width < 820) return "compact";
  return "full";
}

/** The size menu, in the spec's order. `Custom…` has no backend yet, so it shows disabled. */
const SIZES = [
  { value: "fit", label: "Fit" },
  { value: "laptop", label: "Laptop 1440" },
  { value: "tablet", label: "Tablet 820" },
  { value: "phone", label: "Phone 390" },
];
const CUSTOM = "custom";

function sizeLabel(device: string, state: PreviewState | undefined): string {
  const known = SIZES.find((s) => s.value === device);
  if (known) return known.label;
  const p = state?.presets?.[device];
  return p ? `${device.charAt(0).toUpperCase()}${device.slice(1)} ${p.width}` : device;
}

/** Fit a `w`×`h` device into the available box, never upscaling. `scale` 0 = not measured. */
export function frameFit(availW: number, availH: number, w: number, h: number) {
  if (availW <= 0 || w <= 0 || h <= 0) return { width: 0, height: 0, scale: 0 };
  const scale = Math.min(1, availW / w, availH > 0 ? availH / h : Infinity);
  return { width: Math.round(w * scale), height: Math.round(h * scale), scale };
}

/** "Phone 390 · shown at 62%" — the frame's scale in text, not just visually (§6). */
export function scaleLabel(label: string, scale: number): string {
  return scale > 0 ? `${label} · shown at ${Math.round(scale * 100)}%` : label;
}

type Phase = "binding" | "unavailable" | "idle" | "loading" | "running" | "failed";

function phaseOf(state: PreviewState | undefined, project: string): Phase {
  if (!state || state.project !== project) return "binding";
  const srv = state.server;
  if (!srv) return "idle";
  if (srv.exit_code != null) return "failed";
  return srv.running && srv.url_confirmed ? "running" : "loading";
}

/** A server run's identity: its start time (stable across mounts, reloads and polls). */
function runId(server: PreviewServer): string {
  return String(server.started_at ?? server.pid ?? "");
}

// ── Showing the dev server in the shared browser session: once per server RUN ───────────
// Tracked outside the component, so switching File → Preview, going full width or any other
// remount never navigates the page again (which would drop the app's route and state). The
// route also leaves a page that is already on the dev server's origin alone.

type OpenState = { status: "pending" | "ok" | "error"; error?: string };
const opens = new Map<string, OpenState>();
const openListeners = new Set<() => void>();
const OPENS_KEPT = 20;

function setOpen(key: string, value: OpenState) {
  opens.delete(key);
  opens.set(key, value);
  while (opens.size > OPENS_KEPT) opens.delete(opens.keys().next().value as string);
  for (const fn of openListeners) fn();
}

function openRunOnce(key: string, url: string, again = false) {
  const cur = opens.get(key);
  if (cur && !(again && cur.status === "error")) return;
  setOpen(key, { status: "pending" });
  api.previewNav("open", url, { unlessOnOrigin: true }).then(
    // The route answers 200 with {ok: false, error} when the page can't open.
    (r) => setOpen(key, r?.ok ? { status: "ok" } : { status: "error", error: r?.error || "The browser couldn’t open the dev server." }),
    (error) => setOpen(key, { status: "error", error: errorText(error) }),
  );
}

function useOpenState(key: string | null): OpenState | undefined {
  return useSyncExternalStore(
    (fn) => { openListeners.add(fn); return () => { openListeners.delete(fn); }; },
    () => (key ? opens.get(key) : undefined),
  );
}

/** Test seam: forget which runs were shown. */
export function resetPreviewOpens() {
  opens.clear();
}

function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  return error instanceof Error ? error.message : String(error);
}

function useElementSize<T extends HTMLElement>() {
  const ref = useRef<T>(null);
  const [size, setSize] = useState({ width: 0, height: 0 });
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const read = () => setSize({ width: el.clientWidth, height: el.clientHeight });
    read();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(read);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, size] as const;
}

function retryDelay(failures: number) {
  return Math.min(1_000 * 2 ** (failures - 1), 30_000);
}

// The backend has ONE session. A bind can stop a server, so ignoring its late reply
// isn't enough: serialize the requests even when CodePane remounts us for a new project.
let bindQueue = Promise.resolve();

function usePreviewSession(project: string) {
  const qc = useQueryClient();
  const [bound, setBound] = useState<string | null>(null);
  const [bindError, setBindError] = useState<unknown>(null);
  const failures = useRef(0);
  const stateQ = useQuery({
    queryKey: previewStateKey(project),
    enabled: bound === project,
    queryFn: async ({ signal }) => {
      try {
        const state = await api.previewState();
        if (!signal.aborted) failures.current = 0;
        return state;
      } catch (error) {
        if (!signal.aborted) failures.current++;
        throw error;
      }
    },
    // A transport can reject consecutive polls with the same Error object.
    notifyOnChangeProps: ["data", "error", "errorUpdateCount"],
    staleTime: 1_500,
    retry: false,
    refetchInterval: (q) => q.state.error ? retryDelay(failures.current)
      : phaseOf(q.state.data, project) === "running" ? 5_000 : 1_500,
  });

  // A new mount must bind even if this project's cache still holds a confirmed URL.
  // A restart (or another client) can also change the binding under a live poll.
  const needsBind = bound !== project || stateQ.data?.project !== project;
  useEffect(() => {
    if (!needsBind) return;
    let live = true;
    let timer: ReturnType<typeof setTimeout>;
    setBound(null);
    setBindError(null);
    failures.current = 0;
    async function bind() {
      if (!live) return;
      const controller = new AbortController();
      let deadline: ReturnType<typeof setTimeout> | undefined;
      try {
        // Also release the shared queue when a transport ignores cancellation.
        const state = await Promise.race([
          api.previewBindProject(project, controller.signal),
          new Promise<never>((_, reject) => {
            deadline = setTimeout(() => {
              controller.abort();
              reject(new Error("Opening Preview timed out. Retrying…"));
            }, 15_000);
          }),
        ]);
        if (!live) return;
        if (state.project !== project) throw new Error("Preview changed projects. Retrying…");
        failures.current = 0;
        qc.setQueryData(previewStateKey(project), state);
        setBindError(null);
        setBound(project);
      } catch (error) {
        if (!live) return;
        setBindError(error);
        timer = setTimeout(enqueue, retryDelay(++failures.current));
      } finally {
        clearTimeout(deadline);
      }
    }
    function enqueue() {
      bindQueue = bindQueue.then(bind);
    }
    enqueue();
    return () => { live = false; clearTimeout(timer); };
  }, [needsBind, project, qc]);

  if (needsBind) return { data: undefined, error: bindError };
  // Keep the mounted stream through one missed poll. React Query still sees
  // the failure and applies the short retry interval.
  const missing = stateQ.error instanceof ApiError && stateQ.error.status === 404;
  const transient = !missing && failures.current === 1 && phaseOf(stateQ.data, project) === "running";
  return { data: stateQ.data, error: transient ? null : stateQ.error };
}

export default function PreviewTab({ project }: { project: string }) {
  const isMobile = useIsMobile();
  const [rootRef, rootSize] = useElementSize<HTMLDivElement>();
  const layout: PreviewLayout = isMobile ? "phone" : previewLayout(rootSize.width);
  const { data: state, error } = usePreviewSession(project);
  const server = state?.server ?? null;
  // After a 409 the session still reports the exited server, including on remount.
  const refusedRun = useCodeViewer((s) => s.refusedRetries.get(project));
  let phase: Phase = error ? "unavailable" : phaseOf(state, project);
  const refused = phase === "failed" && server != null && refusedRun === runId(server);
  if (refused) phase = "idle";

  // A confirmed URL is shown in the shared browser session once per server run.
  const openKey = phase === "running" && server ? `${project}|${runId(server)}|${server.url}` : null;
  useEffect(() => {
    if (openKey && server) openRunOnce(openKey, server.url);
  }, [openKey, server]);
  const open = useOpenState(openKey);
  const openError = phase === "running" && open?.status === "error";
  if (openError) phase = "failed";

  let body;
  if (phase === "unavailable") {
    const missing = error instanceof ApiError && error.status === 404;
    body = (
      <Empty
        icon={<MonitorPlay size={22} />}
        title={missing ? "Preview needs the Browser plugin" : "Preview isn’t available"}
        description={missing ? "Turn on the agent_browser plugin to preview this project." : errorText(error)}
      />
    );
  } else if (phase === "binding") {
    body = (
      <div className="preview-tab__status" role="status">
        <Spinner size={16} />
        <span>Opening {project}…</span>
      </div>
    );
  } else if (phase === "idle") {
    // After a refused Retry, compare against what the operator approved for that run.
    const approved = refused && server?.package_json_revision ? server.scripts ?? {} : null;
    body = <NotStarted key={refused ? "refused" : "fresh"} project={project} approved={approved} refused={refused} />;
  } else if (openError) {
    body = <OpenFailed project={project} server={server!} error={open?.error ?? ""}
      onRetry={() => openKey && openRunOnce(openKey, server!.url, true)} />;
  } else if (phase === "failed") {
    body = <Failed key={runId(server!)} project={project} server={server!} />;
  } else {
    body = <Running project={project} state={state!} phase={phase} layout={layout} />;
  }

  return (
    <div ref={rootRef} className={`code-pane__body preview-tab preview-tab--${layout}`} data-testid="preview-tab"
      data-phase={phase} data-layout={layout}>
      {body}
    </div>
  );
}

// ── Not started (§4.3) ───────────────────────────────────────────────────────────────────

/** The command's framework for a plain HTML folder the plugin serves itself (no dev script). */
const STATIC_FRAMEWORK = "static";

/** The `/preview/command` 404 code for a project with nothing to run: no usable dev script
 *  and no index.html at its root. */
const NO_COMMAND_CODE = "no_preview_command";

/** Open the chat with `draft` in the composer (closing the Code modal first, if Preview is
 *  showing in it); `failed` runs when the chat can't take the draft. */
function draftToEngineer(draft: string, failed: () => void) {
  const compose = () => onChatReady(() => { if (!prefillChatDraft(draft)) failed(); }, navigate, failed);
  if (useUI.getState().surfaceModal?.viewId === "code") {
    useUI.getState().closeSurfaceModal();
    requestAnimationFrame(compose);
  } else compose();
}

/** The scripts `<pm> run dev` runs, in the order it runs them. */
const LIFECYCLE = ["predev", "dev", "postdev"] as const;

function NotStarted({ project, approved, refused }: {
  project: string;
  /** The scripts the operator approved for the last run (null = no approval to compare). */
  approved: Record<string, string> | null;
  /** Retry was refused (409): package.json changed since that approval. */
  refused: boolean;
}) {
  const qc = useQueryClient();
  const toast = useToast();
  const cmdQ = useQuery({
    queryKey: commandKey(project),
    queryFn: () => api.previewCommand(),
    retry: false,
    refetchOnMount: "always",
    staleTime: 0,
  });
  const [starting, setStarting] = useState(false);
  const [changed, setChanged] = useState(refused);
  const [baseline, setBaseline] = useState<Record<string, string> | null>(approved);
  const [startError, setStartError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState(false);

  async function start(cmd: PreviewCommand) {
    setStarting(true);
    setStartError(null);
    try {
      const next = await api.previewStart({ command: cmd.command, package_json_revision: cmd.package_json_revision });
      qc.setQueryData(previewStateKey(project), next);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        // The script changed since the card was shown: show the card again, with the new
        // command, and mark what changed against what this card showed.
        setChanged(true);
        if (!baseline) setBaseline(cmd.scripts ?? {});
        await qc.invalidateQueries({ queryKey: commandKey(project) });
      } else {
        setStartError(errorText(error));
      }
    } finally {
      setStarting(false);
    }
  }

  const fresh = cmdQ.data?.scripts ?? {};
  const changedNames = baseline
    ? LIFECYCLE.filter((n) => (baseline[n] ?? null) !== (fresh[n] ?? null))
    : [];
  const changeCount = changedNames.length;
  // Something changed since the last approval: open "What runs" so the operator sees it.
  useEffect(() => { if (changed || changeCount > 0) setExpanded(true); }, [changed, changeCount]);

  if (cmdQ.isPending) {
    return (
      <div className="preview-tab__status" role="status">
        <Spinner size={16} />
        <span>Reading {project}’s package.json…</span>
      </div>
    );
  }
  if (cmdQ.error instanceof ApiError && cmdQ.error.code === NO_COMMAND_CODE) {
    // Nothing to run: no usable dev script and no index.html. No Start button — ask the
    // Engineer to add one instead.
    const reason = errorText(cmdQ.error);
    const ask = () => draftToEngineer(
      `Preview can't start ${project}: it has no dev script or index.html (${reason}). `
        + "Please add a Vite or Next.js dev script, or an index.html at the project root.\n\n",
      () => toast({ tone: "error", title: "Could not open chat", message: "Preview still shows the project." }),
    );
    return (
      <div className="preview-tab__start" data-testid="preview-no-command">
        <Empty
          icon={<MonitorPlay size={22} />}
          title={`Preview ${project}`}
          description={<span className="preview-tab__command-line">No dev script or index.html in {project}</span>}
          action={
            <Button size="sm" onClick={ask}>
              <MessageSquarePlus size={14} aria-hidden />
              Ask Engineer
            </Button>
          }
        />
      </div>
    );
  }
  if (cmdQ.error || !cmdQ.data) {
    return (
      <Empty icon={<MonitorPlay size={22} />} title={project} description={errorText(cmdQ.error)} />
    );
  }
  const cmd = cmdQ.data;
  // A plain HTML folder (no usable dev script): the plugin serves the files itself, locally.
  const isStatic = cmd.framework === STATIC_FRAMEWORK;
  const rows = LIFECYCLE.filter((n) => n in fresh || (baseline != null && n in baseline));
  return (
    <div className="preview-tab__start" data-testid="preview-not-started">
      <Empty
        icon={<MonitorPlay size={22} />}
        title={isStatic ? `Preview ${project}` : project}
        description={
          <>
            {isStatic ? (
              <span className="preview-tab__command-line" data-testid="preview-static">
                Serves {project} as plain files, on this computer only
              </span>
            ) : (
              <span className="preview-tab__command-line">
                Runs <code data-testid="preview-command">{cmd.command}</code> from package.json
              </span>
            )}
            <span className="preview-tab__consent">
              {isStatic ? "Pressing Serve this folder is your OK." : "Pressing Start is your OK to run the project."}
            </span>
          </>
        }
        action={
          <Button variant="primary" size="sm" loading={starting} disabled={cmdQ.isFetching}
            onClick={() => void start(cmd)}>
            <Play size={14} aria-hidden />
            {isStatic ? "Serve this folder" : "Start dev server"}
          </Button>
        }
      />
      {isStatic ? (
        <details className="preview-tab__runs" data-testid="preview-what-runs" open={expanded}
          onToggle={(e) => setExpanded(e.currentTarget.open)}>
          <summary>What runs</summary>
          <p className="preview-tab__consent" data-testid="preview-static-runs">
            Built-in static server · {project}/ · loopback only
          </p>
        </details>
      ) : rows.length ? (
        <details className="preview-tab__runs" data-testid="preview-what-runs" open={expanded}
          onToggle={(e) => setExpanded(e.currentTarget.open)}>
          <summary>What runs</summary>
          <dl className="preview-tab__scripts">
            {rows.map((name) => {
              const isChanged = changedNames.includes(name);
              const text = fresh[name];
              return (
                <div key={name} className="preview-tab__script" data-testid={`preview-script-${name}`}
                  data-changed={isChanged || undefined}>
                  <dt>
                    {name}
                    {isChanged ? <Badge status="warning">{text == null ? "removed" : baseline && name in baseline ? "changed" : "new"}</Badge> : null}
                  </dt>
                  <dd>{text == null ? <span className="preview-tab__consent">Not run any more</span> : <code>{text}</code>}</dd>
                </div>
              );
            })}
          </dl>
        </details>
      ) : null}
      {changed && !startError ? (
        <Alert status="info" title="package.json changed since your last OK">
          {changeCount
            ? `Changed: ${changedNames.join(", ")}. Check What runs before you start.`
            : "Check What runs before you start."}
        </Alert>
      ) : null}
      {startError ? (
        <Alert status="error" title={isStatic ? "Couldn’t serve this folder" : "Couldn’t start the dev server"}>{startError}</Alert>
      ) : null}
    </div>
  );
}

// ── Failed (§4.4) ────────────────────────────────────────────────────────────────────────

function Failed({ project, server }: { project: string; server: PreviewServer }) {
  const qc = useQueryClient();
  const toast = useToast();
  const lines = (server.log ?? []).slice(-6);
  const [retrying, setRetrying] = useState(false);

  function askToFix() {
    const fence = "`".repeat(Math.max(3, ...lines.map((l) => (l.match(/`+/g) ?? []).reduce((n, r) => Math.max(n, r.length + 1), 0))));
    const draft = `The ${project} dev server (\`${server.command}\`) stopped${server.exit_code != null ? ` with exit code ${server.exit_code}` : ""}. Last output:\n${fence}\n${lines.join("\n")}\n${fence}\n\nPlease fix it.\n\n`;
    draftToEngineer(draft, () => toast({ tone: "error", title: "Could not open chat", message: "The server log is still in Preview." }));
  }

  async function retry() {
    // Retry re-runs exactly what the operator approved for this run: the command and the
    // package.json revision the session reports for it (also after a page reload, and when
    // the agent's approval card started it). Any edit since — predev included — makes the
    // server refuse (409) and the Start card comes back showing the new scripts. No recorded
    // revision ("") is always refused.
    setRetrying(true);
    try {
      const next = await api.previewStart({
        command: server.command,
        package_json_revision: server.package_json_revision ?? "",
      });
      qc.setQueryData(previewStateKey(project), next);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        // A poll may already have reported a newer run, even one with its own refusal.
        const current = qc.getQueryData<PreviewState>(previewStateKey(project));
        if (current?.project !== project || !current.server || runId(current.server) !== runId(server)) return;
        markRetryRefused(project, runId(server));
        await qc.invalidateQueries({ queryKey: commandKey(project) });
      } else {
        toast({ tone: "error", title: "Couldn’t restart the dev server", message: errorText(error) });
      }
    } finally {
      setRetrying(false);
    }
  }

  return (
    <div className="preview-tab__failed" data-testid="preview-failed">
      <Alert status="error" title="The dev server stopped">
        <pre className="preview-tab__log" tabIndex={0} aria-label="Last lines of the server log"
          data-testid="preview-log">{lines.join("\n")}</pre>
        <div className="preview-tab__actions">
          <Button size="sm" onClick={askToFix}>
            <MessageSquarePlus size={14} aria-hidden />
            Ask Engineer to fix
          </Button>
          <Button size="sm" variant="ghost" loading={retrying} onClick={() => void retry()}>
            <RotateCw size={14} aria-hidden />
            Retry
          </Button>
        </div>
      </Alert>
    </div>
  );
}

/** The server runs but the shared browser couldn't show it (`/nav` answered `ok: false`). */
function OpenFailed({ project, server, error, onRetry }: {
  project: string;
  server: PreviewServer;
  error: string;
  onRetry: () => void;
}) {
  return (
    <div className="preview-tab__failed" data-testid="preview-open-failed">
      <Alert status="error" title={`Couldn’t show ${project} in the preview`}>
        <pre className="preview-tab__log" tabIndex={0} aria-label="Browser error"
          data-testid="preview-open-error">{error}</pre>
        <span className="preview-tab__consent">The dev server is running at {server.url}.</span>
        <div className="preview-tab__actions">
          <Button size="sm" variant="ghost" onClick={onRetry}>
            <RotateCw size={14} aria-hidden />
            Retry
          </Button>
        </div>
      </Alert>
    </div>
  );
}

// ── Loading + running (§4.4) ─────────────────────────────────────────────────────────────

function Running({ project, state, phase, layout }: {
  project: string;
  state: PreviewState;
  phase: "loading" | "running";
  layout: PreviewLayout;
}) {
  const qc = useQueryClient();
  const server = state.server!;
  const running = phase === "running";
  // An open text edit survives a tab switch, and editing needs Pick on: come back picking.
  const [picking, setPicking] = useState(() => useTextEdit.getState().edit?.project === project);
  const editing = useTextEditOpen(project);
  const editAnnounce = useTextEditAnnouncement();
  const editCursor = useTextEdit((s) => (s.edit?.project === project ? s.edit.cursor : undefined));
  const lockedId = useId();
  const [announce, setAnnounce] = useState("");
  const [stageRef, stage] = useElementSize<HTMLDivElement>();
  const device = state.device || "fit";
  const label = sizeLabel(device, state);
  const lastLine = (server.log ?? []).filter((l) => l.trim()).slice(-1)[0] ?? "";

  // Pick, size and Reload exist only while the server runs (§2): leaving "running" ends Pick.
  useEffect(() => { if (!running) setPicking(false); }, [running]);

  function setPick(next: boolean) {
    setPicking(next);
    setAnnounce(next ? "Pick on. Click an element, Esc to stop." : "Pick off.");
  }

  const pickButton = useRef<HTMLButtonElement | null>(null);
  /** While a text edit is open, the controls that would close or hide it stay focusable but
   *  do nothing except say why (§4.9): Pick off, Compare and Back to message. */
  const lockProps = editing ? { "aria-disabled": true, "aria-describedby": lockedId } as const : {};
  function togglePickMode(event: MouseEvent<HTMLButtonElement>) {
    pickButton.current = event.currentTarget;
    if (editing && picking) {
      announceLocked();
      return;
    }
    if (!picking) setComparing(false); // picking needs the live page, not the grid
    setPick(!picking);
  }

  /** Esc during an area drag cancels the area and keeps Pick on (§4.10). */
  const cancelArea = useRef<() => boolean>(() => false);
  useEffect(() => {
    if (!picking) return;
    function onKeyDown(event: KeyboardEvent) {
      if (event.key !== "Escape") return;
      // Esc belongs to the open text editor (it cancels the edit there); elsewhere Pick off
      // is locked while an edit is open.
      if (useTextEdit.getState().edit?.project === project) return;
      event.preventDefault();
      event.stopPropagation();
      if (cancelArea.current()) return;
      if (stageRef.current?.contains(document.activeElement)) pickButton.current?.focus();
      setPick(false);
    }
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [picking, project]);

  async function setDevice(value: string) {
    if (value === CUSTOM || value === device) return;
    qc.setQueryData<PreviewState>(previewStateKey(project), (s) => (s ? { ...s, device: value } : s));
    try {
      qc.setQueryData(previewStateKey(project), await api.previewDevice(value));
    } catch {
      void qc.invalidateQueries({ queryKey: previewStateKey(project) });
    }
  }

  const sizeOptions: { value: string; label: string; disabled?: boolean }[] = [
    ...SIZES,
    ...(SIZES.some((s) => s.value === device) || device === "fit" ? [] : [{ value: device, label }]),
    { value: CUSTOM, label: "Custom…", disabled: true },
  ];
  const phone = layout === "phone";
  const compact = layout === "compact";
  // The pane width only shapes the bar. Touch wording follows the pointer (a real
  // phone or a coarse pointer), and Back to message only shows when chat is hidden.
  const isMobile = useIsMobile();
  const fullSize = useUI((s) => s.surfaceModal?.viewId === "code");
  const chatHidden = isMobile || fullSize;
  const run = `${project}|${runId(server)}`;
  const picks = usePreviewPicks(project, run, running && picking, isMobile, editing,
    (cursor, from, runIndex) => void openTextEdit(project, run, cursor, from, runIndex));
  cancelArea.current = picks.cancelArea;
  // A resized pane or a new device size reflows the page: badges wait for a fresh measurement.
  const movedRef = useRef(picks.moved);
  movedRef.current = picks.moved;
  useEffect(() => { movedRef.current(); }, [stage.width, stage.height, device]);
  // Compare (§4.8, decision 4): the chat's current set as a grid of frames, at full width
  // only. Below full width the set is flipped one at a time from the chat's variations row.
  const sessionId = useSyncExternalStore(chatStore.subscribe, () => chatStore.getSnapshot().currentSessionId);
  const variations = useVariationSet(sessionId);

  // A variation flip rewrites the page's files: badges wait for a fresh measurement too.
  // When the flipped turn wrote this Preview's project, the Preview also scrolls the element
  // that turn was about (the first pick its message was sent with, paired by the turn's task
  // id: turnPicks.ts) into view (§4.8). No such pick, or one from another project's Preview:
  // only re-measure. Draft picks never count.
  const revealRef = useRef(picks.reveal);
  revealRef.current = picks.reveal;
  const flipTargetRef = useRef<(turn: string) => PickLocator | null>(() => null);
  flipTargetRef.current = (turn) => {
    if (!variations || variations.turn !== turn || !turnProjects(variations.row).includes(project)) return null;
    const target = turnPick(variations.sessionId, variations.row.task);
    return target && (!target.project || target.project === project) ? target : null;
  };
  useEffect(() => {
    const onFlip = (event: Event) => {
      const turn = (event as CustomEvent<{ turn?: string }>).detail?.turn ?? "";
      revealRef.current(flipTargetRef.current(turn));
    };
    window.addEventListener(VARIATION_FLIPPED, onFlip);
    return () => window.removeEventListener(VARIATION_FLIPPED, onFlip);
  }, []);
  const [comparing, setComparing] = useState(false);
  const frames = useComparisonFrames(
    running && layout === "full" && variations && turnProjects(variations.row).includes(project) ? variations : null,
  );
  const showCompare = frames !== null && comparing;

  function backToMessage() {
    if (editing) {
      announceLocked();
      return;
    }
    setPick(false);
    if (useUI.getState().surfaceModal?.viewId === "code") useUI.getState().closeSurfaceModal();
    requestAnimationFrame(() => onChatReady(() => prefillChatDraft(""), navigate));
  }

  const preset = device === "fit" ? null : state.presets?.[device];
  const HEAD = 34; // the InlineFrameCard header
  const fit = preset ? frameFit(stage.width, stage.height - HEAD, preset.width, preset.height) : null;
  // The address appears exactly once at every width (§4.4): in the bar at full width, in the
  // size menu at ~700px, and in this frame header only at 360px.
  const scaled = preset ? scaleLabel(label, fit?.scale ?? 0) : label;
  const title = running && phone ? (preset ? `${server.url} · ${scaled}` : server.url)
    : preset || running ? scaled : "Starting…";

  /** Ask Engineer on a refused text edit: the element joins the existing draft's picks once,
   *  every other pick and the message text stay, and the message box gets focus (Chat opens
   *  on phones). Nothing is sent. */
  function askEngineer(cursor: Parameters<typeof picks.addPick>[0]) {
    picks.addPick(cursor, () => {
      useTextEdit.setState({ edit: null });
      if (useUI.getState().surfaceModal?.viewId === "code") useUI.getState().closeSurfaceModal();
      requestAnimationFrame(() => onChatReady(() => prefillChatDraft(""), navigate));
    });
  }

  return (
    <div className="preview-tab__running" data-testid={running ? "preview-running" : "preview-loading"}>
      {running ? (
        <div className="preview-tab__bar" role="toolbar" aria-label="Preview">
          {layout === "full" ? (
            <input className="pl-input preview-tab__address" readOnly value={server.url} aria-label="Address"
              data-testid="preview-address" />
          ) : null}
          <Tooltip label={compact || phone ? "Reload" : ""}>
            <Button size="sm" icon={compact || phone} variant="ghost" aria-label="Reload"
              onClick={() => { picks.moved(); void api.previewNav("reload").catch(() => undefined); }}>
              <RotateCw size={14} aria-hidden />
              {compact || phone ? null : "Reload"}
            </Button>
          </Tooltip>
          {phone ? null : compact ? (
            <Tooltip label={`Device size: ${label}`}>
              <Menu
                align="end"
                trigger={
                  <Button size="sm" icon variant="ghost" aria-label={`Device size: ${label}`} data-testid="preview-size">
                    <MonitorSmartphone size={14} aria-hidden />
                  </Button>
                }
              >
                <MenuLabel><span className="preview-tab__menu-address" data-testid="preview-address">{server.url}</span></MenuLabel>
                <MenuSeparator />
                {sizeOptions.map((o) => (
                  <MenuItem key={o.value} disabled={o.disabled} onSelect={() => void setDevice(o.value)}
                    icon={o.value === device ? <Check size={14} /> : <span />}>
                    {o.label}
                  </MenuItem>
                ))}
              </Menu>
            </Tooltip>
          ) : (
            <DropdownSelect aria-label="Device size" value={device} options={sizeOptions} align="end"
              onValueChange={(v) => void setDevice(v)} />
          )}
          {phone ? (
            // On phones Pick renames to Done instead of being a pressed toggle (§6).
            <Button size="sm" variant={picking ? "primary" : "ghost"} onClick={togglePickMode} data-testid="preview-pick" {...(picking ? lockProps : {})}>
              <MousePointerClick size={14} aria-hidden />
              {picking ? "Done" : "Pick"}
            </Button>
          ) : (
            <Tooltip label={compact ? "Pick" : ""}>
              <Button size="sm" icon={compact} variant={picking ? "primary" : "ghost"} aria-pressed={picking}
                aria-label={compact ? "Pick" : undefined} onClick={togglePickMode} data-testid="preview-pick" {...(picking ? lockProps : {})}>
                <MousePointerClick size={14} aria-hidden />
                {compact ? null : "Pick"}
              </Button>
            </Tooltip>
          )}
          {frames ? (
            <Button size="sm" variant="ghost" aria-pressed={comparing}
              data-testid="preview-compare-toggle" {...lockProps}
              onClick={() => {
                if (editing) {
                  announceLocked();
                  return;
                }
                if (!comparing && picking) setPick(false);
                setComparing(!comparing);
              }}>
              <Columns3 size={14} aria-hidden />
              Compare
            </Button>
          ) : null}
          <TextEditUndo project={project} />
        </div>
      ) : (
        <div className="preview-tab__status" role="status" data-testid="preview-loading-status">
          <Spinner size={16} />
          <span className="preview-tab__last-line">{lastLine || `Starting ${server.command}…`}</span>
        </div>
      )}
      {!running ? (
        <p className="preview-tab__unconfirmed" data-testid="preview-unconfirmed">
          Address not confirmed yet: {server.url}
        </p>
      ) : null}
      <TextEditUndoAlert project={project} />
      <div className="preview-tab__live" aria-live="polite">{announce}</div>
      {/* The text editor's status region; a repeated message still changes (a trailing nbsp). */}
      <div className="preview-tab__live" aria-live="polite" data-testid="preview-text-edit-live">
        {editAnnounce.text ? `${editAnnounce.text}${editAnnounce.seq % 2 ? "\u00a0" : ""}` : ""}
      </div>
      <span id={lockedId} hidden>{LOCKED_TEXT}</span>
      <div className="preview-tab__live" aria-live="polite" data-testid="preview-picks-live">{picks.live}</div>
      <div aria-live="polite" className={picks.notice ? "preview-picks__notice" : "preview-tab__live"}>{picks.notice}</div>
      {showCompare && variations ? <PreviewCompare set={variations} frames={frames} /> : null}
      <div ref={stageRef} hidden={showCompare} className={`preview-tab__stage${preset ? " preview-tab__stage--device" : ""}`}>
        <div ref={picks.frame} className="preview-tab__frame" style={fit && fit.width ? { width: fit.width } : undefined}>
          <InlineFrameCard
            title={title}
            icon={<MonitorPlay size={14} />}
            state={running ? "live" : "building"}
            height={fit && fit.height ? fit.height : stage.height > HEAD ? stage.height - HEAD : undefined}
          >
            {running ? (
              <>
                <div className="preview-picks__stream" inert={picking}>
                  <PluginView key={`${server.pid}`} view={STREAM_VIEW} embedded
                    onEscape={() => { if (picking && !editing) setPick(false); }} />
                </div>
                {picks.overlay}
                <PreviewTextEditPanel project={project} run={run} onAskEngineer={askEngineer} onScroll={picks.scrollBy}
                  box={editCursor ? picks.boxOf(editCursor) : undefined} />
              </>
            ) : null}
          </InlineFrameCard>
        </div>
      </div>
      {picks.hint}
      {chatHidden && (picking || picks.count > 0) ? (
        <div className="preview-picks__back">
          <span>{picks.count} {picks.count === 1 ? "pick" : "picks"}</span>
          <Button variant="primary" size="sm" onClick={backToMessage} {...lockProps}>Back to message</Button>
        </div>
      ) : null}
    </div>
  );
}
