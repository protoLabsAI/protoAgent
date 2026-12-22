// The Code pane's Preview view (docs/design/engineer-workspace.md §4.3/§4.4): the current
// project's dev server, shown through the agent_browser plugin's EXISTING stream client (its
// panel page in `?embed=preview` mode, hosted by the same PluginView frame + token handshake
// every plugin view uses) — no second viewer. The plugin's preview session follows the pane's
// project: binding a different project stops the old dev server.
//
// States: not started (Empty + "Start dev server" — pressing it is the operator's OK, posted
// with the command and package.json revision the card showed), loading (Spinner + last log
// line, Skeleton over the frame; the address is "not confirmed" until the server prints it),
// running (address · Reload · size · Pick, and a device frame), failed (error Alert with the
// last 6 log lines, "Ask Engineer to fix" and "Retry").
import { DropdownSelect } from "@protolabsai/ui/forms";
import { InlineFrameCard } from "@protolabsai/ui/ai";
import { Alert, Spinner } from "@protolabsai/ui/data";
import { Menu, MenuItem, MenuLabel, MenuSeparator } from "@protolabsai/ui/menu";
import { Tooltip, useToast } from "@protolabsai/ui/overlays";
import { Button, Empty } from "@protolabsai/ui/primitives";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, MessageSquarePlus, MonitorPlay, MonitorSmartphone, MousePointerClick, Play, RotateCw } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";

import { onChatReady } from "../app/chatSlashPalette";
import { navigate } from "../app/palette/nav";
import { PluginView } from "../app/PluginView";
import { prefillChatDraft } from "../chat/slashDispatch";
import { api, ApiError, type PreviewCommand, type PreviewServer, type PreviewState } from "../lib/api";
import { useIsMobile } from "../lib/useIsMobile";
import { useUI } from "../state/uiStore";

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
const SIZES: { value: string; label: string; short: string }[] = [
  { value: "fit", label: "Fit", short: "Fit" },
  { value: "laptop", label: "Laptop 1440", short: "Laptop" },
  { value: "tablet", label: "Tablet 820", short: "Tablet" },
  { value: "phone", label: "Phone 390", short: "Phone" },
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

export default function PreviewTab({ project }: { project: string }) {
  const qc = useQueryClient();
  const isMobile = useIsMobile();
  const [rootRef, rootSize] = useElementSize<HTMLDivElement>();
  const layout: PreviewLayout = isMobile ? "phone" : previewLayout(rootSize.width);

  // Follow the pane: bind the plugin's preview session to this project (a different project
  // ends the old session and stops its dev server), then poll the session.
  const [bindError, setBindError] = useState<unknown>(null);
  useEffect(() => {
    let live = true;
    api.previewBindProject(project).then(
      (state) => { if (live) qc.setQueryData(previewStateKey(project), state); },
      (error) => { if (live) setBindError(error); },
    );
    return () => { live = false; };
  }, [project, qc]);

  const stateQ = useQuery({
    queryKey: previewStateKey(project),
    queryFn: () => api.previewState(),
    retry: false,
    refetchInterval: (q) => (q.state.error ? false : phaseOf(q.state.data, project) === "running" ? 5_000 : 1_500),
  });
  const state = stateQ.data;
  const server = state?.server ?? null;
  // A failed run whose script changed since (Retry found a new command, or a 409): the session
  // still reports that exited server, so remember it here and show the Start card instead.
  const [needsStart, setNeedsStart] = useState<number | null>(null);
  let phase: Phase = bindError || stateQ.error ? "unavailable" : phaseOf(state, project);
  if (phase === "failed" && needsStart != null && server?.pid === needsStart) phase = "idle";

  // A confirmed URL is shown in the shared browser session once per server run.
  const opened = useRef<string | null>(null);
  useEffect(() => {
    if (phase !== "running" || !server) return;
    const run = `${server.pid ?? ""}|${server.url}`;
    if (opened.current === run) return;
    opened.current = run;
    api.previewNav("open", server.url).catch(() => { opened.current = null; });
  }, [phase, server]);

  let body;
  if (phase === "unavailable") {
    const error = bindError ?? stateQ.error;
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
    body = <NotStarted project={project} />;
  } else if (phase === "failed") {
    body = <Failed project={project} server={server!} onNeedsStart={() => setNeedsStart(server?.pid ?? null)} />;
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

function NotStarted({ project }: { project: string }) {
  const qc = useQueryClient();
  const cmdQ = useQuery({
    queryKey: commandKey(project),
    queryFn: () => api.previewCommand(),
    retry: false,
    refetchOnMount: "always",
    staleTime: 0,
  });
  const [starting, setStarting] = useState(false);
  const [changed, setChanged] = useState(false);
  const [startError, setStartError] = useState<string | null>(null);

  async function start(cmd: PreviewCommand) {
    setStarting(true);
    setStartError(null);
    try {
      const next = await api.previewStart({ command: cmd.command, package_json_revision: cmd.package_json_revision });
      qc.setQueryData(previewStateKey(project), next);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        // The script changed since the card was shown: show the card again, with the new command.
        setChanged(true);
        await qc.invalidateQueries({ queryKey: commandKey(project) });
      } else {
        setStartError(errorText(error));
      }
    } finally {
      setStarting(false);
    }
  }

  if (cmdQ.isPending) {
    return (
      <div className="preview-tab__status" role="status">
        <Spinner size={16} />
        <span>Reading {project}’s package.json…</span>
      </div>
    );
  }
  if (cmdQ.error || !cmdQ.data) {
    return (
      <Empty icon={<MonitorPlay size={22} />} title={project} description={errorText(cmdQ.error)} />
    );
  }
  const cmd = cmdQ.data;
  return (
    <div className="preview-tab__start" data-testid="preview-not-started">
      <Empty
        icon={<MonitorPlay size={22} />}
        title={project}
        description={
          <>
            <span className="preview-tab__command-line">
              Runs <code data-testid="preview-command">{cmd.command}</code> from package.json
            </span>
            <span className="preview-tab__consent">Pressing Start is your OK to run the project.</span>
          </>
        }
        action={
          <Button variant="primary" size="sm" loading={starting} disabled={cmdQ.isFetching}
            onClick={() => void start(cmd)}>
            <Play size={14} aria-hidden />
            Start dev server
          </Button>
        }
      />
      {changed && !startError ? (
        <Alert status="info" title="The dev command changed">Check the command above before you start.</Alert>
      ) : null}
      {startError ? <Alert status="error" title="Couldn’t start the dev server">{startError}</Alert> : null}
    </div>
  );
}

// ── Failed (§4.4) ────────────────────────────────────────────────────────────────────────

function Failed({ project, server, onNeedsStart }: {
  project: string;
  server: PreviewServer;
  onNeedsStart: () => void;
}) {
  const qc = useQueryClient();
  const toast = useToast();
  const lines = (server.log ?? []).slice(-6);
  const [retrying, setRetrying] = useState(false);

  function askToFix() {
    const fence = "`".repeat(Math.max(3, ...lines.map((l) => (l.match(/`+/g) ?? []).reduce((n, r) => Math.max(n, r.length + 1), 0))));
    const draft = `The ${project} dev server (\`${server.command}\`) stopped${server.exit_code != null ? ` with exit code ${server.exit_code}` : ""}. Last output:\n${fence}\n${lines.join("\n")}\n${fence}\n\nPlease fix it.\n\n`;
    const failed = () => toast({ tone: "error", title: "Could not open chat", message: "The server log is still in Preview." });
    const compose = () => onChatReady(() => { if (!prefillChatDraft(draft)) failed(); }, navigate, failed);
    if (useUI.getState().surfaceModal?.viewId === "code") {
      useUI.getState().closeSurfaceModal();
      requestAnimationFrame(compose);
    } else compose();
  }

  async function retry() {
    // Retry re-runs the command the operator already approved. If the script changed since,
    // the server refuses (409) and the not-started card comes back with the new command.
    setRetrying(true);
    try {
      const cmd = await api.previewCommand();
      if (cmd.command !== server.command) {
        await qc.invalidateQueries({ queryKey: commandKey(project) });
        onNeedsStart();
        return;
      }
      const next = await api.previewStart({ command: cmd.command, package_json_revision: cmd.package_json_revision });
      qc.setQueryData(previewStateKey(project), next);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        await qc.invalidateQueries({ queryKey: commandKey(project) });
        onNeedsStart();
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
  const [picking, setPicking] = useState(false);
  const [announce, setAnnounce] = useState("");
  const [stageRef, stage] = useElementSize<HTMLDivElement>();
  const device = state.device || "fit";
  const label = sizeLabel(device, state);
  const lastLine = (server.log ?? []).filter((l) => l.trim()).slice(-1)[0] ?? "";

  // Pick, size and Reload exist only while the server runs (§2): leaving "running" ends Pick.
  useEffect(() => { if (!running) setPicking(false); }, [running]);

  function togglePick() {
    const next = !picking;
    setPicking(next);
    setAnnounce(next ? "Pick on. Click an element, Esc to stop." : "Pick off.");
  }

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
    ...SIZES.map((s) => ({ value: s.value, label: s.label })),
    ...(SIZES.some((s) => s.value === device) || device === "fit" ? [] : [{ value: device, label }]),
    { value: CUSTOM, label: "Custom…", disabled: true },
  ];
  const phone = layout === "phone";
  const compact = layout === "compact";

  const preset = device === "fit" ? null : state.presets?.[device];
  const HEAD = 34; // the InlineFrameCard header
  const fit = preset ? frameFit(stage.width, stage.height - HEAD, preset.width, preset.height) : null;
  const title = preset ? scaleLabel(label, fit?.scale ?? 0) : running ? server.url : "Starting…";

  return (
    <div className="preview-tab__running" data-testid={running ? "preview-running" : "preview-loading"}>
      {running ? (
        <div className="preview-tab__bar" role="toolbar" aria-label="Preview">
          {!compact ? (
            <input className="pl-input preview-tab__address" readOnly value={server.url} aria-label="Address"
              data-testid="preview-address" />
          ) : null}
          <Tooltip label={compact || phone ? "Reload" : ""}>
            <Button size="sm" icon={compact || phone} variant="ghost" aria-label="Reload"
              onClick={() => void api.previewNav("reload").catch(() => undefined)}>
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
            <Button size="sm" variant={picking ? "primary" : "ghost"} onClick={togglePick} data-testid="preview-pick">
              <MousePointerClick size={14} aria-hidden />
              {picking ? "Done" : "Pick"}
            </Button>
          ) : (
            <Tooltip label={compact ? "Pick" : ""}>
              <Button size="sm" icon={compact} variant={picking ? "primary" : "ghost"} aria-pressed={picking}
                aria-label={compact ? "Pick" : undefined} onClick={togglePick} data-testid="preview-pick">
                <MousePointerClick size={14} aria-hidden />
                {compact ? null : "Pick"}
              </Button>
            </Tooltip>
          )}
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
      <div className="preview-tab__live" aria-live="polite">{announce}</div>
      <div ref={stageRef} className={`preview-tab__stage${preset ? " preview-tab__stage--device" : ""}`}>
        <div className="preview-tab__frame" style={fit && fit.width ? { width: fit.width } : undefined}>
          <InlineFrameCard
            title={title}
            icon={<MonitorPlay size={14} />}
            state={running ? "live" : "building"}
            height={fit && fit.height ? fit.height : stage.height > HEAD ? stage.height - HEAD : undefined}
          >
            {running ? <PluginView key={`${server.pid}`} view={STREAM_VIEW} embedded /> : null}
          </InlineFrameCard>
        </div>
      </div>
    </div>
  );
}
