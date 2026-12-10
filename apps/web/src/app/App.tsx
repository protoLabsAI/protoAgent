import {
  Activity,
  MessageSquare,
  PanelBottom,
  PanelLeft,
  PanelRight,
  Plus,
  Save,
  Settings2,
  Undo2,
  Trash2,
  Wrench,
} from "lucide-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import type { MouseEvent as ReactMouseEvent, ReactNode } from "react";
import { FleetTurnWatch } from "./FleetTurnWatch";
import { UpdateNotice } from "./UpdateNotice";
import { BackgroundWatch } from "./BackgroundWatch";
import { DownloadWatch } from "./DownloadWatch";
import { ScheduledWatch } from "./ScheduledWatch";
import { NoticeClickWatch } from "./NoticeClickWatch";
import { ChatResumeWatch } from "./ChatResumeWatch";
import { ArtifactOpenWatch } from "./ArtifactOpenWatch";
import { ChatAttendance } from "./ChatAttendance";
import { PluginChangeWatch } from "./PluginChangeWatch";
import { ServerTurnWatch } from "./ServerTurnWatch";
import { BackgroundJobs } from "./BackgroundJobs";
import { useDecisions } from "../decisions/useDecisions";
import { ProtoLabsIcon } from "./ProtoLabsIcon";
import { bootGatePhase, bootGateReady, memberDown, BOOT_STUCK_MS, BOOT_FAILED_MS } from "./bootGate";
import { markBoot, logBootTimings } from "../lib/bootTiming";
import { cacheAgentName } from "../lib/agentNameCache";
import { dedupeRailById } from "./rail";
import { AuthGate } from "./AuthGate";
import { authRequired, subscribeAuth } from "../lib/auth";
import { pluginViewIcon } from "../lib/pluginIcon";
import { isNavigablePluginView } from "../lib/pluginViews";
import { parseViewDeepLink, resolveViewDeepLink, stripViewDeepLink } from "../lib/viewDeepLink";
import { RunInspector } from "../runs/RunInspector";
import { applyRunDeepLink } from "../runs/deepLink";
import { armNavigateCatchUp } from "../lib/pluginNavigateCatchUp";
import { TenantGuard } from "./TenantGuard";
import { SessionHistoryHydrator } from "./SessionHistoryHydrator";
import { Splash, BootGate } from "@protolabsai/ui/splash";
import { Button } from "@protolabsai/ui/primitives";

import { ActivityWidget } from "../activity/ActivityWidget";
import { ConfirmDialog, Tooltip } from "@protolabsai/ui/overlays";
import { StorageUpkeep } from "./StorageUpkeep";
import { StorageWarning } from "./StorageWarning";
import { AgentDownBanner } from "./AgentDownBanner";
import { HomeOriginNotice } from "./HomeOriginNotice";
import { SignedOutBanner } from "./SignedOutBanner";
import { MissingFolderBanners } from "./MissingFolderBanner";
import {
  SetupGapBanner,
  gapIdentity,
  setupStepWatchActive,
  setupStepWatchDone,
  splitRuntimeWarnings,
  useSetupGapDismissals,
} from "./SetupGapBanner";
import { ChatSlot, chatSlotProvider } from "./ChatSlot";
import { chatStore, useAnyChatStreaming } from "../chat/chat-store";
import { KnowledgeStore } from "../knowledge/KnowledgeStore";
import { MemorySurface } from "../memory/MemorySurface";
import { CodeChangeWatch } from "../codeviewer/CodeChangeWatch";
import { CodeSurface } from "../codeviewer/CodeSurface";
import {
  codePaneEnabledFrom,
  hostEditorConfiguredFrom,
  setCodePaneEnabled,
  setHostEditorConfigured,
} from "../codeviewer/enabled";
import { CODE_SURFACE_ID } from "../codeviewer/open";
import { SettingsOverlay } from "../settings/SettingsOverlay";
import { PluginRailManage } from "../plugins/PluginRailManage";
import { AppDrawer } from "./AppDrawer";
import { HamburgerMenu } from "./HamburgerMenu";
import { FleetSwitcher } from "./FleetSwitcher";
import {
  useUI,
  type RightPanel,
  type Surface,
} from "../state/uiStore";
import {
  api,
  apiUrl,
  authToken,
  is401,
  isAgentNotRunning,
  isAgentUnreachable,
  currentSlug,
  agentHref,
  activateSlugAgent,
} from "../lib/api";
import { PluginView, consoleTheme } from "./PluginView";
import { UtilityWidget } from "./UtilityWidget";
import { AppShell, Header, UtilityBar } from "@protolabsai/ui/app-shell";
import { CommandPalette } from "@protolabsai/ui/command-palette";
import type { PaletteView } from "@protolabsai/ui/command-palette";
import { Alert } from "@protolabsai/ui/data";
import { useIsMobile } from "../lib/useIsMobile";
import { useTabletOverlay } from "../lib/useTabletOverlay";
import { useKeyboardInset } from "../lib/useKeyboardInset";
import { MobileShell } from "./MobileShell";
import "./mobile-shell.css";
import { useActiveTheme } from "../lib/useActiveTheme";
import { registeredSurfaces } from "../ext"; // build-time fork seam (ADR 0038 D3); also self-loads fork surfaces
import { ContextMenuRenderer, openContextMenu } from "../contextMenu";
import { DocumentViewer } from "../docviewer";
import { useGlobalKeybindings, useKbIntents } from "../keybindings";
import { PanelHeader } from "@protolabsai/ui/navigation";
import { brandName } from "../lib/brand";
import { eventIsReplay, onConnectionChange, onServerEvent, onTopic } from "../lib/events";
import { useToast } from "@protolabsai/ui/overlays";
import { StatusPill } from "./StatusPill";
import { WorkView } from "../work/WorkView";
import { useWorkItems, type WorkItems } from "../work/useWorkItems";
import { withSharedDecisions, workGroups } from "../work/workGroups";
// Load the seven built-in Work sections for their registration side-effect (#4955 §5), so
// the Work surface mounts with every section live — none falls back to the unregistered Empty.
import "../work/sections";
import { invalidateAllAfterSetup } from "../setup/finish";
import { SetupWizard } from "../setup/SetupWizard";
import { fleetQuery, hostRuntimeStatusQuery, installedPluginsQuery, pluginUpdatesQuery, refreshGoalsOnEvent, runtimeStatusQuery } from "../lib/queries";
import { buildViews } from "../lib/viewRegistry";
import { applyNavIntent, openView, useForwardedPaletteNotices, usePaletteRegistry } from "./usePaletteRegistry";
import type { NavIntent } from "./usePaletteRegistry";
import { pluginCommandSources } from "./pluginPaletteCommands";
import "./chatTabPalette"; // core's live ⌘K rows: one per open chat tab (side effect)
import { PaletteChat } from "./PaletteChat";
import { CORE_SURFACES } from "./coreSurfaces";
import { SurfaceHost, type SurfaceMeta } from "../shell/SurfaceHost";
import { listen } from "../lib/desktop";
import type { RuntimeStatus } from "../lib/types";
import { readKey, writeKey } from "../lib/storage";

// Consolidated nav (heavy grouping): four rail surfaces, each grouped one
// fanning out to sub-views via an in-surface segmented control.
// Core surfaces are the fixed literals; plugin views (ADR 0026) add dynamic
// surfaces keyed `plugin:<pluginId>:<viewId>`. The `(string & {})` keeps literal
// autocomplete while allowing those runtime keys.

// Studio = the workflow authoring/inspection surface. Per ADR 0020 execution is
// a chat gesture (run subagents/workflows via /<name>), not a surface — so the
// old "Run" tab is gone and Studio is just Workflows.
// Agent = the agent's own makeup: its identity (name + SOUL.md), tools, MCP
// servers, subagents, skills, and middleware. (Runtime status + telemetry moved
// to Settings → Overview.)
// Plugins = installed (local), discover (market), and install-from-git (download).
// Knowledge = the store + its settings (memory/knowledge config).
// Activity = the "triggers / events" surface (ADR 0009): what happened (thread),
// inbound (inbox), and timed (schedule — cron is a trigger, not a work-type).
// The agent's persistent working memory, grouped in the right sidebar:
// its notebook, its task board, and its goals.

/** The same rows Work's Needs you group shows, via the shared selector (work-consolidation
 *  §5): only items with a resolving action count here, and shared causes count once. The group is
 *  never chat-filtered — so the mobile menu badge can't drift from the Work list. */
export function needsYouCount(sources: WorkItems): number {
  return workGroups(sources).find((group) => group.id === "needs-you")!.count;
}

function useLocalStorageState(key: string, fallback: string) {
  const [value, setValue] = useState(() => {
    try {
      return readKey("local", key) || fallback;
    } catch {
      return fallback;
    }
  });

  useEffect(() => {
    try {
      writeKey("local", key, value);
    } catch {
      // localStorage can be unavailable in hardened browser contexts.
    }
  }, [key, value]);

  return [value, setValue] as const;
}

/**
 * Keep the normal console tree unmounted until the runtime answers its boot probe.
 *
 * The desktop sidecar legitimately takes a few seconds to bind its port.  Mounting the
 * full console behind a visual-only BootGate started every panel query and the SSE client
 * during that window, which produced a wall of expected connection failures in WebKit.
 * This coordinator is deliberately tiny: only the runtime probe may touch the backend
 * until it is reachable (or the operator explicitly chooses Continue anyway).
 */
export function App() {
  // First React render of the console (bd-aawcj) — the point where the static boot splash in
  // index.html hands off to the live tree. Idempotent, so re-renders don't move the mark.
  markBoot("first-render");
  const runtimeQ = useQuery({
    ...runtimeStatusQuery(),
    // Keep the probe alive across a slow cold start: the retry budget (bd-psfx) plus the
    // refetchInterval below keep it polling instead of going idle after one failure. bootFailed is
    // NO LONGER tied to this count — it's gated on the BOOT_FAILED_MS (120s) elapsed-time timer
    // below, mirroring bootStuck (45s). So a probe that errors early during a slow start still shows
    // the gentle "taking longer than usual" path, and "isn't responding" is a genuine timeout.
    retry: (failureCount, error) => !is401(error) && failureCount < 60,
    retryDelay: 1000,
    // Poll until the graph loads — and while a setup step the operator started from a banner is
    // still running server-side (a CLI download, a Chrome install), so its progress and outcome
    // replace the banner without a reload (SetupGapBanner.tsx `setupStepWatchActive`).
    refetchInterval: (q) => (q.state.data?.graph_loaded && !setupStepWatchActive() ? false : 2500),
  });
  const runtime = runtimeQ.data ?? null;
  // …and stop that poll once a status fetched AFTER the click shows the step's gap resolved.
  const setupStepWatch = useUI((s) => s.setupStepWatch);
  const clearSetupStepWatch = useUI((s) => s.clearSetupStepWatch);
  useEffect(() => {
    if (!setupStepWatch) return;
    const { setupGaps: gapsNow, gapsKnown: knownNow } = splitRuntimeWarnings(runtime);
    if (setupStepWatchDone(setupStepWatch, gapsNow, knownNow, runtimeQ.dataUpdatedAt)) clearSetupStepWatch();
  }, [setupStepWatch, runtime, runtimeQ.dataUpdatedAt, clearSetupStepWatch]);
  const [bootOverride, setBootOverride] = useState(false);
  const [bootTimedOut, setBootTimedOut] = useState(false);
  const setupPending = Boolean(runtime) && runtime?.setup_complete === false;
  const engineReady = Boolean(runtime?.graph_loaded);
  const signedOut = Boolean(runtime?.graph_auth_error) && !runtime?.graph_loaded;
  // "Explore without a model" (#4566): setup finished with no model, so the graph stays
  // uncompiled (graph_loaded false, no auth error) by design — open the console anyway
  // rather than wait out the boot loader. Flips off the moment a model is saved and the
  // next poll reports model_configured true (the graph then compiles → engineReady).
  const exploreMode = Boolean(runtime?.setup_complete) && runtime?.model_configured === false;
  const bootReady = bootGateReady({ bootOverride, setupPending, engineReady, signedOut, exploreMode });
  // "failed" is time-based, like "stuck": a query error alone isn't enough — the BOOT_FAILED_MS
  // elapsed-time timer must also have fired. Before 120s an errored probe stays on loading/stuck
  // while refetchInterval keeps polling, so a slow-to-bind sidecar never flashes "isn't responding".
  const bootFailed = !runtime && runtimeQ.isError && bootTimedOut;
  const focusedSlug = currentSlug();
  // The hub's fleet roster says whether the focused member is a REMOTE: only then does a proxy
  // 502 mean "unreachable" — a booting LOCAL peer answers the same 502 until it binds (see
  // memberDown). Hub-scoped, shares the switcher's cache; only polled while a member is booting.
  const fleetQ = useQuery({ ...fleetQuery(), enabled: focusedSlug !== "host" && !runtime });
  const focusedIsRemote = (fleetQ.data?.agents ?? []).some(
    (a) => !a.host && a.id === focusedSlug && Boolean(a.remote),
  );
  const member = memberDown({
    notRunning: isAgentNotRunning(runtimeQ.failureReason),
    proxy502: isAgentUnreachable(runtimeQ.failureReason),
    isRemote: focusedIsRemote,
    failureCount: runtimeQ.failureCount,
  });
  const agentDown = focusedSlug !== "host" && !runtime && member.down;
  const memberAuthFailed = focusedSlug !== "host" && !runtime && is401(runtimeQ.failureReason);
  const agentUnreachable = member.unreachable;
  const authNeeded = useSyncExternalStore(subscribeAuth, authRequired);
  const bootName = brandName(runtime?.identity?.name);
  const [bootStuck, setBootStuck] = useState(false);

  useEffect(() => {
    if (bootReady) return;
    const t = window.setTimeout(() => setBootStuck(true), BOOT_STUCK_MS);
    return () => window.clearTimeout(t);
  }, [bootReady]);

  // Parallel to bootStuck, one budget longer: only past BOOT_FAILED_MS does a lingering probe error
  // become the "isn't responding" gate. Cleared the moment the shell is ready so it never fires (or
  // updates state) after mount.
  useEffect(() => {
    if (bootReady) return;
    const t = window.setTimeout(() => setBootTimedOut(true), BOOT_FAILED_MS);
    return () => window.clearTimeout(t);
  }, [bootReady]);

  // Boot finished (the real console mounts): close out the boot timing and log the segment
  // durations once at debug level, so a slow switch in the desktop webview can be measured.
  useEffect(() => {
    if (!bootReady) return;
    markBoot("ready");
    logBootTimings();
  }, [bootReady]);

  // Seed the boot splash's name cache (bd-aawcj) for THIS slug once the focused agent's identity
  // resolves — so a direct open / reload / bookmark of this console names the agent on next load,
  // even without going through the fleet switcher. Keyed by slug, refreshed after a rename.
  useEffect(() => {
    const name = runtime?.identity?.name;
    if (name) cacheAgentName(focusedSlug, brandName(name));
  }, [runtime, focusedSlug]);

  const gatePhase = bootGatePhase({ memberAuthFailed, agentDown, unreachable: agentUnreachable, bootFailed, bootStuck });

  return (
    <>
      <Splash
        logo={<ProtoLabsIcon variant="outline" size={88} decorative gradientStroke tone="accent" />}
        word="protoLabs.studio"
        holdMs={2500}
        once="protoagent.introSeen"
        viewTransition
      />
      {/* Desktop updater ownership must mount before the sidecar boot gate: a tray click
          while the engine is warming is a shell event and must never be lost or start
          backend-dependent workspace queries. Secondary windows self-disable. */}
      <UpdateNotice />
      {!bootReady && !authNeeded && (
        <div role="status" aria-live="polite">
          <BootGate
            logo={<ProtoLabsIcon variant="outline" size={56} decorative gradientStroke tone="accent" />}
            title={
              gatePhase === "memberAuth"
                ? `Can’t authenticate to “${focusedSlug}”`
                : gatePhase === "unreachable"
                  ? `Agent “${focusedSlug}” is unreachable`
                  : gatePhase === "notRunning"
                    ? `Agent “${focusedSlug}” isn’t running`
                    : gatePhase === "failed"
                      ? `${bootName} isn’t responding`
                      : `Starting ${bootName}…`
            }
            detail={
              gatePhase === "memberAuth"
                ? "This remote member rejected the hub’s stored token (it’s wrong, missing, or was rotated). Return to the host console and update its token in Settings ▸ Agents."
                : gatePhase === "unreachable"
                  ? "This remote member didn’t answer. Return to the host console to keep working, or check its URL and token in Settings ▸ Agents."
                  : gatePhase === "notRunning"
                    ? "This fleet agent didn’t start. Return to the host console to keep working, or try starting it again."
                    : gatePhase === "failed"
                      ? "The engine didn’t come up in time. It may still be warming up — give it another moment, then retry."
                      : gatePhase === "stuck"
                        ? "This is taking longer than usual. The engine may still be compiling, or it may need attention in Settings."
                        : "Warming up the engine — first launch (and finishing setup) can take up to a minute. Later launches are quick."
            }
            action={
              gatePhase === "memberAuth" ? (
                <Button
                  variant="primary"
                  size="sm"
                  onClick={() => {
                    window.location.href = agentHref("host");
                  }}
                >
                  Return to host
                </Button>
              ) : gatePhase === "unreachable" || gatePhase === "notRunning" ? (
                <div style={{ display: "flex", gap: 8 }}>
                  <Button
                    variant="primary"
                    size="sm"
                    onClick={() => {
                      window.location.href = agentHref("host");
                    }}
                  >
                    Return to host
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => {
                      void (async () => {
                        await activateSlugAgent();
                        void runtimeQ.refetch();
                      })();
                    }}
                  >
                    {gatePhase === "unreachable" ? "Try again" : "Try to start it"}
                  </Button>
                </div>
              ) : gatePhase === "failed" ? (
                <Button variant="primary" size="sm" onClick={() => void runtimeQ.refetch()}>
                  Retry
                </Button>
              ) : gatePhase === "stuck" ? (
                <Button variant="primary" size="sm" onClick={() => setBootOverride(true)}>
                  Continue anyway
                </Button>
              ) : null
            }
          />
        </div>
      )}
      <AuthGate />
      {bootReady ? <WorkspaceApp runtime={runtime} /> : null}
    </>
  );
}

function WorkspaceApp({ runtime }: { runtime: RuntimeStatus | null }) {
  // Navigation/layout state lives in the persisted UI store (ADR 0035 D5) — a refresh
  // restores the active surface, sub-tabs, and right-panel width/collapse.
  const surface = useUI((s) => s.surface);
  const setSurface = useUI((s) => s.setSurface);
  // Background-streaming indicator for the Chat rail (narrow selector → only
  // re-renders when the boolean flips, not per token).
  const chatStreaming = useAnyChatStreaming();
  const setFleetStartNew = useUI((s) => s.setFleetStartNew);
  const rightPanel = useUI((s) => s.rightPanel);
  const setRightPanel = useUI((s) => s.setRightPanel);
  const rightCollapsed = useUI((s) => s.rightCollapsed);
  // The large-modal surface (#4955 §3.1): Expand opens a rail view here, Dock to rail sends
  // it back. Desktop-only — the phone mounts no Expand control, so this never opens there.
  const surfaceModal = useUI((s) => s.surfaceModal);
  const setRightCollapsed = useUI((s) => s.setRightCollapsed);
  const leftCollapsed = useUI((s) => s.leftCollapsed);
  const setLeftCollapsed = useUI((s) => s.setLeftCollapsed);
  const rightWidth = useUI((s) => s.rightWidth);
  const setRightWidth = useUI((s) => s.setRightWidth);
  const bottomPanel = useUI((s) => s.bottomPanel);
  const setBottomPanel = useUI((s) => s.setBottomPanel);
  const bottomHeight = useUI((s) => s.bottomHeight);
  const setBottomHeight = useUI((s) => s.setBottomHeight);
  const bottomCollapsed = useUI((s) => s.bottomCollapsed);
  const setBottomCollapsed = useUI((s) => s.setBottomCollapsed);
  const railOrder = useUI((s) => s.railOrder);
  const reconcilePluginViews = useUI((s) => s.reconcilePluginViews);
  const reconcileCoreSurfaces = useUI((s) => s.reconcileCoreSurfaces);
  const isMobile = useIsMobile();
  useKeyboardInset(); // publish `--kb-inset` so the shell lifts clear of the on-screen keyboard
  useActiveTheme(); // apply the focused agent's saved theme on boot + repaint on switch (ADR 0042)
  const mobileActive = useUI((s) => s.mobileActive);
  const setMobileActive = useUI((s) => s.setMobileActive);
  // The code pane is an opt-in toolset (ADR 0112 amendment, `filesystem.code_pane`, default
  // off): its surface exists only while the connected agent reports it on. Synced into the
  // pane's module store for its non-React callers (live stream hooks, openCode, file links);
  // a settings save re-polls the status, so a toggle lights it up / takes it down in place.
  const codePane = codePaneEnabledFrom(runtime);
  useLayoutEffect(() => setCodePaneEnabled(codePane), [codePane]);
  const hostEditor = hostEditorConfiguredFrom(runtime);
  useLayoutEffect(() => setHostEditorConfigured(hostEditor), [hostEditor]);
  const coreSurfaces = useMemo(
    () => (codePane ? CORE_SURFACES : CORE_SURFACES.filter((s) => s.id !== CODE_SURFACE_ID)),
    [codePane],
  );
  const quickBar = useUI((s) => s.quickBar);
  const setRailOrder = useUI((s) => s.setRailOrder);
  const [live, setLive] = useState(false);
  // Shared custom confirm for destructive actions (notes/tasks delete).
  const [confirmState, setConfirmState] = useState<
    null | { title: string; message?: string; confirmLabel?: string; onConfirm: () => void }
  >(null);
  // Global settings overlay (the Global home) — store-driven so BOTH the header drawer
  // and command-palette deep-links (Fleet/Telemetry/Commons) can open it. The header
  // hamburger's app drawer itself is local (only App triggers it).
  const globalSettingsOpen = useUI((s) => s.globalSettingsOpen);
  const globalSettingsSection = useUI((s) => s.globalSettingsSection);
  const openGlobalSettings = useUI((s) => s.openGlobalSettings);
  const closeGlobalSettings = useUI((s) => s.closeGlobalSettings);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const decisions = useDecisions();
  const [sessionSheetRequested, setSessionSheetRequested] = useState(false);
  // Notification opens take priority on this render; clear the request before paint
  // so closing Decisions cannot reopen Sessions. The two sheets never render together.
  const sessionSheetOpen = sessionSheetRequested && !decisions.panelOpen && !surfaceModal;
  useLayoutEffect(() => {
    if (decisions.panelOpen || surfaceModal) setSessionSheetRequested(false);
    // Decisions live in Work at every width: the utility bar no longer mounts the legacy
    // Decisions dialog, so a notification's openPanel() lands on Work's Needs you section.
    if (decisions.panelOpen) {
      decisions.closePanel();
      useUI.getState().openSurfaceModal("work", { section: "decisions" });
    }
  }, [decisions.panelOpen, decisions.closePanel, surfaceModal]);
  const setSessionSheetOpen = (open: boolean) => {
    if (open) decisions.closePanel();
    setSessionSheetRequested(open);
  };
  const announcedDecisions = useRef(new Set<string>());
  const [decisionAnnouncements, setDecisionAnnouncements] = useState<{ id: string; text: string }[]>([]);
  useEffect(() => {
    const fresh = decisions.decisions.filter((decision) => !announcedDecisions.current.has(decision.id));
    if (!fresh.length) return;
    for (const decision of fresh) announcedDecisions.current.add(decision.id);
    setDecisionAnnouncements(fresh.map((decision) => ({
      id: decision.id, text: `${decision.agent || "An agent"} needs a decision.`,
    })));
  }, [decisions.decisions]);
  const [projectPath, setProjectPath] = useLocalStorageState("protoagent.projectPath", "");
  const queryClient = useQueryClient();

  // The shell strip renders two things from runtime status: operational `warnings[]` strings
  // (#706 co-located instances etc.) as plain warning alerts, and plugin setup gaps from
  // `setup_gaps[]` (graph/plugins/setup_gaps.py, #3395) as actionable, dismissible banners. The
  // server also projects every gap into `warnings[]` as a plain `Label: message` line, so the
  // split drops those — otherwise a gap renders as a dead plain alert (or twice).
  const { plainWarnings, setupGaps, gapsKnown } = splitRuntimeWarnings(runtime);
  const stringWarnings = plainWarnings.filter((w) => !runtime?.missing_folders?.length || w !== runtime.missing_folders_warning);
  const missingFolderBanners = <MissingFolderBanners key={currentSlug()} scope={currentSlug()} folders={runtime?.missing_folders ?? []} />;
  // Session-scoped, signature-keyed dismissal (client-only; never mutates server config), kept
  // PER AGENT — `runtime` is the focused agent's status, and a fleet switch reloads this same tab.
  // It resets when the server genuinely clears a gap (a known list), never while the list is
  // unknown. One source of truth feeds both the desktop strip and the mobile banner stack below.
  const { visibleGaps: visibleSetupGaps, dismiss: dismissSetupGap } = useSetupGapDismissals(setupGaps, {
    scope: currentSlug(),
    authoritative: gapsKnown,
  });

  // Installed inventory + freshness — feed the rail context-menu plugin actions
  // (#1521 / #1522) so a plugin icon's menu can show its version and offer Update /
  // Uninstall. Lightweight + cached (the freshness poll is TTL-cached server-side);
  // both degrade gracefully (retry:false), so a missing/erroring API just hides the
  // extra menu items rather than blocking the menu.
  const installedPluginsQ = useQuery(installedPluginsQuery());
  const pluginUpdatesQ = useQuery(pluginUpdatesQuery());

  // Tenant uid is the HUB's, never the focused agent's (which changes on every fleet
  // swap and would wrongly wipe the chat view). Host-pinned, stable, low-churn.
  const hostUidQ = useQuery({
    ...hostRuntimeStatusQuery(),
    retry: (failureCount, error) => !is401(error) && failureCount < 30,
    retryDelay: 1000,
  });

  // Plugin-contributed rail surfaces (ADR 0026): each enabled plugin's declared
  // views become a dynamic rail icon (keyed plugin:<id>:<viewId>) whose panel is
  // an iframe of the page the plugin serves. PR1 thin vertical — PR2 generalizes
  // the rail into a full registry.
  // A plugin view declares its placement: "rail" (default — a left-rail surface) or
  // "right" (a right-sidebar panel, alongside Notes/Tasks/Goals/Schedule — ADR 0026).
  // Plugin-view deep link (`?plugin=<id>&view=<view>&vp=<query>`, lib/viewDeepLink.ts): read
  // ONCE from the boot URL (a pure parse, so StrictMode's double initializer is harmless);
  // applied by the effect below once the runtime's views resolve. The forwarded query is kept
  // per view key and rides on the view object, so every PluginView mount appends it.
  const [bootDeepLink] = useState(() =>
    typeof window === "undefined" ? null : parseViewDeepLink(window.location.search),
  );
  const deepLinkDone = useRef(false);
  const [deepLinkQuery, setDeepLinkQuery] = useState<Record<string, string>>({});
  const allDeclaredViews = (runtime?.plugins ?? [])
    .filter((p) => p.enabled && p.views?.length)
    .flatMap((p) =>
      (p.views ?? []).map((v) => ({
        ...v,
        key: `plugin:${p.id}:${v.id}`,
        deepLinkQuery: deepLinkQuery[`plugin:${p.id}:${v.id}`],
        // Carry the owning plugin's load state so PluginView can phrase a real error
        // (enabled-but-not-loaded ⇒ missing env / bad deps / mount race; `error` is the
        // loader's exact diagnostic) instead of a blank "no details" panel.
        pluginLoaded: p.loaded,
        pluginError: p.error,
      })),
    );
  // A view claiming the chat SLOT (ADR 0045) replaces the built-in chat panel — it
  // renders under the core "chat" rail id, so it's excluded from the dynamic rail
  // list below. First enabled claimant wins (deterministic: plugin load order).
  const chatSlotView = allDeclaredViews.find((v) => v.slot === "chat");
  // A view with `utility` is a bottom-left utility-bar widget (a pill → dialog), NOT a rail
  // surface — so it's excluded from the rail list, like the chat-slot claimant.
  const utilityWidgetViews = allDeclaredViews.filter((v) => v.utility);
  // The navigable surfaces — through the SHARED predicate, because the launcher and the
  // palette-command adapter have to answer this question identically (#3294 review).
  const allPluginViews = allDeclaredViews.filter(isNavigablePluginView);
  // Enabled plugin ids — gates ext surfaces that declare requiresPlugin (e.g. Studio → workflows).
  const enabledPluginIds = new Set((runtime?.plugins ?? []).filter((p) => p.enabled).map((p) => p.id));

  // Plugin-driven console navigation (ADR 0044) — any plugin can ask to open one of its
  // own views via the reserved `ui.navigate` host intent `{plugin, view}` (emitted by
  // `registry.navigate(view)`). Core honors it GENERICALLY: resolve `plugin:<plugin>:<view>`
  // (blank view → that plugin's first view) and focus it only if the surface exists. No
  // per-plugin code — this is the single extensibility point for "the AI navigates the UI".
  const pluginViewsRef = useRef(allPluginViews);
  pluginViewsRef.current = allPluginViews;
  useEffect(
    () =>
      onServerEvent("ui.navigate", (d) => {
        const pid = String(d?.plugin || "");
        if (!pid) return;
        const own = pluginViewsRef.current.filter((v) => v.key.startsWith(`plugin:${pid}:`));
        const target = d?.view ? own.find((v) => v.key === `plugin:${pid}:${d.view}`) : own[0];
        // Route through openView, not setSurface: it resolves the owning dock AND sets
        // `mobileActive`, so "the AI navigates the UI" works on a phone too.
        if (!target) return;
        // Already open: openView only focuses it, and the iframe stays mounted. NOT open
        // (another surface holds its dock): the navigate mounts a fresh page, so arm the
        // catch-up that hands it what the plugin published just before navigating (#4283).
        armNavigateCatchUp(target.key);
        openView(target.key);
      }),
    [],
  );

  const pluginRail = allPluginViews.filter((v) => (v.placement ?? "rail") !== "right" && v.placement !== "bottom");
  const pluginRightPanels = allPluginViews.filter((v) => v.placement === "right");
  const pluginBottom = allPluginViews.filter((v) => v.placement === "bottom");
  const activePluginView = pluginRail.find((v) => v.key === surface) ?? null;

  // Stale-surface fallback: if we're on a plugin view that no longer exists (its
  // plugin was disabled/removed, or a config reload dropped it) — once runtime is
  // loaded so we don't bounce during boot — fall back to chat instead of a blank
  // stage. (ADR 0026.)
  useEffect(() => {
    if (runtime && typeof surface === "string" && surface.startsWith("plugin:") && !activePluginView) {
      setSurface("chat");
    }
    // Same fallback for the mobile stack: a pushed plugin view whose plugin vanished would
    // otherwise strand the shell on a blank pushed layer with only Back to escape.
    if (runtime && mobileActive.startsWith("plugin:") && !allPluginViews.some((v) => v.key === mobileActive)) {
      setMobileActive("chat");
    }
    // …and for the code pane once its toolset is off (ADR 0112 amendment): a phone left on the
    // pushed Code surface drops back to chat rather than a blank layer.
    if (runtime && !codePane && mobileActive === CODE_SURFACE_ID) setMobileActive("chat");
  }, [runtime, surface, activePluginView, mobileActive, allPluginViews, setMobileActive, codePane]);
  // White-label the window/tab title to the configured identity (default
  // protoAgent), so a fork's title follows its name without a rebuild.
  // brandName() display-cases a bare lower-case slug (e.g. `gina` → `Gina`).
  useEffect(() => {
    document.title = brandName(runtime?.identity?.name);
  }, [runtime]);
  // Adopt the server's default project as the fs working dir if none is set (it
  // seeds the setup wizard's allowed-dirs) once runtime resolves.
  useEffect(() => {
    if (!projectPath.trim() && runtime?.project.path) setProjectPath(runtime.project.path);
  }, [runtime, projectPath, setProjectPath]);


  // Goals now own their data via TanStack Query inside <GoalsPanel> (ADR 0013) —
  // no App-level fetch/poll here.

  // Open the server→client event stream (ADR 0003) and track its connection
  // state for the "live" indicator. Surfaces subscribe to named events.
  useEffect(() => onConnectionChange(setLive), []);

  // Activity unread now lives on the ActivityWidget (the utility-bar widget tracks its own
  // `activity.message` count, clearing it when its dialog opens) — no rail badge to drive.

  // Goal completions surface as a toast (goal.achieved / goal.failed on the bus, ADR 0039) so a
  // plain operator notices a terminal goal without writing a plugin hook.
  const toast = useToast();

  // Transient chat/composer errors (attach/image/queue/cancel/rewind) surface as a
  // toast, not an inline strip — the console toast convention. Global, so an error from
  // a chat docked on the right/bottom shows too (the old strip only rendered on the left);
  // an empty string is a no-op (the strip's clear-on-success is moot once toasts auto-dismiss).
  // Apply a boot-URL plugin-view deep link (see bootDeepLink above) once the runtime has
  // resolved — unknown ≠ empty, so never judge the link against a still-loading view list.
  // Routes through openView (desktop dock AND the mobile shell's `mobileActive`), then strips
  // the link keys from the address bar so a reload or Back doesn't re-apply it. A link that
  // names nothing navigable leaves the normal console and says why — never a blank pane.
  useEffect(() => {
    if (!bootDeepLink || deepLinkDone.current || !runtime) return;
    // A known target must first be reconciled onto a dock (the railOrder effect below runs
    // after runtime resolves): opening it earlier routes a right/bottom view to the LEFT dock,
    // where the stale-surface fallback then bounces it to chat. Wait for the next render.
    const pending = "error" in bootDeepLink ? null : resolveViewDeepLink(bootDeepLink, allPluginViews);
    if (
      pending &&
      ![...railOrder.left, ...railOrder.right, ...railOrder.bottom, ...(railOrder.hidden ?? [])].includes(pending.key)
    )
      return;
    deepLinkDone.current = true;
    try {
      const { pathname, search, hash } = window.location;
      window.history.replaceState(window.history.state, "", pathname + stripViewDeepLink(search) + hash);
    } catch {
      /* no history API (embedded webview) — the link just stays in the bar */
    }
    if ("error" in bootDeepLink) {
      toast({ tone: "warning", title: "Couldn't open that link", message: bootDeepLink.error });
      return;
    }
    const target = resolveViewDeepLink(bootDeepLink, allPluginViews);
    if (!target) {
      const what = bootDeepLink.view ? `the “${bootDeepLink.view}” view of “${bootDeepLink.plugin}”` : `“${bootDeepLink.plugin}”`;
      toast({
        tone: "warning",
        title: "Couldn't open that link",
        message: `This agent has no ${what} view. The plugin may be off, removed, or installed on a different agent.`,
      });
      return;
    }
    if (bootDeepLink.query) setDeepLinkQuery((q) => ({ ...q, [target.key]: bootDeepLink.query }));
    openView(target.key);
  }, [bootDeepLink, runtime, allPluginViews, railOrder, toast]);

  // Run deep link (`?run=<id>`, #4726): open the run inspector on it at boot and strip the
  // key, the same once-and-forget as the plugin-view link above. Needs no runtime: the drawer
  // fetches the run itself and says so when there is none.
  useEffect(() => {
    applyRunDeepLink();
  }, []);

  const onChatError = useCallback(
    (msg: string) => {
      if (msg) toast({ tone: "error", message: msg });
    },
    [toast],
  );

  useEffect(() => {
    // Toasts are for what is happening NOW. An event replayed to a console that was closed
    // (`eventIsReplay`) is old news: Work already lists it, so it gets no toast.
    const live = (show: (d: Record<string, unknown>) => void) => (d: Record<string, unknown>) => {
      if (!eventIsReplay()) show(d);
    };
    const offDone = onServerEvent("goal.achieved", live((d) =>
      toast({ tone: "success", title: "Goal achieved", message: String(d.condition || "the goal") })));
    const offFail = onServerEvent("goal.failed", live((d) =>
      toast({
        tone: "error",
        title: "Goal failed",
        message: `${String(d.condition || "the goal")}${d.reason ? ` — ${String(d.reason)}` : ""}`,
      })));
    // Watch transitions (ADR 0067) surface the same way — watch.met / watch.expired on the bus.
    const offMet = onServerEvent("watch.met", live((d) =>
      toast({ tone: "success", title: "Watch met", message: String(d.condition || "the watch") })));
    const offExpired = onServerEvent("watch.expired", live((d) =>
      toast({
        tone: "error",
        title: "Watch expired",
        message: `${String(d.condition || "the watch")}${d.reason ? ` — ${String(d.reason)}` : ""}`,
      })));
    return () => { offDone(); offFail(); offMet(); offExpired(); };
  }, [toast]);

  // Keep the goals cache LIVE app-wide, not just while a goal surface is mounted. The Work
  // card and the Goals panel subscribe only while open, so a goal set (from `/goal new` in
  // chat, say) while they were closed left a stale cache: opening Work then painted
  // "No active goals" over a goal that was driving, until the refetch landed.
  // `refreshGoalsOnEvent` refetches the LIST even with no observer mounted (detail drawers
  // only while open).
  useEffect(() => {
    const refresh = () => refreshGoalsOnEvent(queryClient);
    const offs = ["goal.changed", "goal.iteration", "goal.achieved", "goal.failed"].map((t) =>
      onServerEvent(t, refresh),
    );
    return () => offs.forEach((off) => off());
  }, [queryClient]);

  // Resize + collapse are now the DS AppShell's (controlled via rightWidth/onRightWidthChange +
  // rightCollapsed/onCollapse) — the hand-rolled mouse/keyboard handlers are gone.

  // (The topbar health light was removed — its status/health derivation went with it.
  // Runtime health still surfaces via the warnings strip + the boot gate; full detail
  // lives in Settings ▸ Runtime. SSE connection state is still tracked via `setLive`.)

  // Desktop (macOS) runs with an overlay/invisible title bar — no chrome, the
  // native traffic lights float over the content. Detect that build so the
  // topbar can inset for the lights + act as the window's drag region. (Tauri
  // injects __PROTOAGENT_API_BASE__; the macOS guard avoids insetting on other
  // platforms where the window keeps a normal title bar.)
  const isTauriMac =
    typeof window !== "undefined" &&
    (window.location.protocol === "tauri:" ||
      window.location.hostname === "tauri.localhost" ||
      Boolean((window as unknown as { __PROTOAGENT_API_BASE__?: string }).__PROTOAGENT_API_BASE__)) &&
    /Mac/i.test(navigator.userAgent);

  // ADR 0035 S3 — surface metadata + one renderer, so any surface mounts in either rail.
  // The core surface list lives in coreSurfaces.tsx, shared with the desktop launcher so
  // both build their command lists from one source. Chat is excluded from rail placement
  // here: it mounts unconditionally in its dock's area (streaming continuity) and is
  // movable across all three docks (left/right/bottom) like any other surface.
  // Surfaces for a rail side, in the user's order (railOrder, ADR 0036). Core AND plugin views are
  // first-class railOrder members — reconciled below — so all are reorderable/movable, including
  // Chat. Metadata resolves from core or the live plugin-view set; a freshly-appeared plugin not
  // yet reconciled is appended so it still shows.
  type RailItem = { id: string; label: string; icon: ReactNode };
  const coreMeta = new globalThis.Map<string, RailItem>(coreSurfaces.map((s) => [s.id, s] as const));
  const pluginMeta = new globalThis.Map<string, RailItem>(
    allPluginViews.map((v) => [v.key, { id: v.key, label: v.label, icon: pluginViewIcon(v.icon) }] as const),
  );
  const metaFor = (id: string): RailItem | undefined => coreMeta.get(id) ?? pluginMeta.get(id);
  function railSurfaces(side: "left" | "right" | "bottom"): RailItem[] {
    // `placed` includes the `hidden` bucket so the safety-net below never re-appends a
    // view the operator hid (hidden = enabled-but-not-shown, ADR 0035/0036).
    const placed = new Set([...railOrder.left, ...railOrder.right, ...railOrder.bottom, ...(railOrder.hidden ?? [])]);
    const ordered = (railOrder[side] ?? []).map(metaFor).filter((s): s is RailItem => Boolean(s));
    // Safety net: a plugin view that appeared before reconcile ran — append it for this side.
    const extra = (side === "left" ? pluginRail : side === "right" ? pluginRightPanels : pluginBottom)
      .filter((v) => !placed.has(v.key))
      .map((v): RailItem => ({ id: v.key, label: v.label, icon: pluginViewIcon(v.icon) }));
    // Fork-contributed surfaces (ADR 0038 D3 — the src/ext seam), appended for their rail side.
    // A surface that requiresPlugin is hidden unless that plugin is enabled (lean core).
    const ext = registeredSurfaces()
      .filter((s) => (s.placement ?? "left") === side)
      .filter((s) => !s.requiresPlugin || enabledPluginIds.has(s.requiresPlugin))
      // id "chat" claims the chat SLOT (ADR 0045) — it replaces the core chat surface
      // rather than adding a second rail item.
      .filter((s) => s.id !== "chat")
      .map((s): RailItem => ({ id: s.id, label: s.label, icon: s.icon }));
    // `ext` is appended without a placement check, so a fork surface whose id collides with one
    // already in `ordered`/`extra` would render a second time — a duplicate rail key that desyncs
    // the DS sortable rail's index→id mapping. Dedup by id (first occurrence wins). (#1755)
    return dedupeRailById([...ordered, ...extra, ...ext]);
  }

  // Right-click the EMPTY rail background (not an icon) → the "Hidden views" restore menu
  // (ADR 0035/0036). The DS AppShell's `onRailBackgroundContextMenu` (@protolabsai/ui@0.53.0)
  // fires on empty rail space with the resolved side — no more DOM/classname delegation.
  // Icon right-clicks go to `onRailContextMenu` (the `rail-surface` menu) instead.
  const onRailBackgroundContextMenu = (side: "left" | "right" | "bottom", e: ReactMouseEvent) => {
    const hidden = (railOrder.hidden ?? []).map((id) => ({ id, label: metaFor(id)?.label ?? id }));
    openContextMenu("rail-background", e, { side, hidden });
  };

  // ── Command palette (⌘⇧K, ADR 0057) ───────────────────────────────────────────
  // Every resolvable View becomes a "go to" command (via openView → setSurface);
  // deep-link actions, plugin-declared `commands:` and inline plugin views ride
  // alongside. The registry re-resolves as plugin views appear/disappear.
  // The WHOLE facade, not just `.views`: the palette resolves each surface by id through
  // `viewFor` (ADR 0056), so this is the first real consumer of the resolver half.
  const paletteFacade = buildViews({
    core: coreSurfaces,
    plugins: allPluginViews.map((v) => ({ key: v.key, label: v.label, icon: pluginViewIcon(v.icon) })),
    ext: registeredSurfaces()
      .filter((s) => s.id !== "chat") // the chat slot isn't a separate surface
      .filter((s) => !s.requiresPlugin || enabledPluginIds.has(s.requiresPlugin))
      .map((s) => ({ id: s.id, label: s.label, icon: s.icon })),
  });
  // Plugin views opted into inline palette morphing (manifest `views[].palette`):
  // ⌘⇧K → the view's command expands its iframe in the palette body, themed + authed
  // via the same handshake PluginView uses. `"inline"` reuses the rail page; an object
  // `{ path }` ships a DISTINCT page for the palette (e.g. a tighter quick editor) vs
  // the full rail panel — so a plugin can serve separate panel and palette views.
  const inlinePaletteViews = allPluginViews
    .filter((v) => v.palette === "inline" || (typeof v.palette === "object" && v.palette !== null))
    .map((v) => ({
      id: v.key,
      title: v.label,
      url: apiUrl(typeof v.palette === "object" && v.palette?.path ? v.palette.path : v.path),
      icon: pluginViewIcon(v.icon),
      theme: consoleTheme(),
      token: authToken(),
      sandbox: "allow-scripts allow-forms allow-same-origin allow-popups allow-popups-to-escape-sandbox allow-pointer-lock allow-downloads",
    }));
  // Inline chat with the focused agent (ADR 0057) — ⌘⇧K → a quick chat that streams via
  // api.streamChat (ephemeral context per open). Memoized so the transport (+ its
  // session) is stable across renders; re-created only when the agent name changes.
  const chatAgentName = brandName(runtime?.identity?.name);
  const paletteChat = useMemo(
    () => ({
      name: chatAgentName,
      icon: <MessageSquare size={16} />,
      view: {
        id: "chat",
        title: chatAgentName,
        width: 620,
        render: () => <PaletteChat agentName={chatAgentName} />,
      } as PaletteView,
    }),
    [chatAgentName],
  );
  // Does THIS window have the built-in chat? The palette needs it for the chat's slash-command
  // rows, which dispatch into the built-in surface's live React closure and so mean nothing
  // when a fork surface or a `slot:"chat"` plugin iframe owns the slot. Resolved from the same
  // table `ChatSlot` renders with, and — unlike "is a chat slot mounted right now?" — it does
  // not flip when the operator collapses the dock chat lives on.
  const builtInChat = chatSlotProvider(enabledPluginIds, chatSlotView) === "builtin";
  // Plugin-DECLARED palette commands (ADR 0057 §3) — the manifest `commands:` block each
  // enabled plugin ships on runtime status, compiled into `run(ctx)` by the trusted adapter
  // (`pluginPaletteCommands.ts`). Same derivation the launcher window uses, so both palettes
  // list the same rows.
  const pluginPaletteCommands = pluginCommandSources(runtime?.plugins, pluginViewIcon);
  const paletteRegistry = usePaletteRegistry(paletteFacade, inlinePaletteViews, paletteChat, {
    builtInChat,
    sources: pluginPaletteCommands,
    notify: toast,
  });
  // Palette open-state lives in the keybinding intents store now: ⌘⇧K is a regular,
  // rebindable keybinding (ADR 0063) that toggles it — no DS-internal hotkey hook.
  const paletteOpen = useKbIntents((s) => s.paletteOpen);
  const setPaletteOpen = useKbIntents((s) => s.setPaletteOpen);

  // Capture before the palette/sheet steals focus. A palette row disappears when
  // selected, so its sheet returns to the control that opened the palette instead.
  useEffect(() => {
    if (!isMobile) return;
    let paletteOpener: HTMLElement | null = null;
    let sheetOpener: HTMLElement | null = null;
    let restoreFrame = 0;
    const activeElement = () => document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const unsubscribePalette = useKbIntents.subscribe((next, prev) => {
      if (next.paletteOpen && !prev.paletteOpen) paletteOpener = activeElement();
    });
    const unsubscribeSurface = useUI.subscribe((next, prev) => {
      if (next.surfaceModal && !prev.surfaceModal) {
        cancelAnimationFrame(restoreFrame);
        sheetOpener = useKbIntents.getState().paletteOpen ? paletteOpener : activeElement();
      } else if (!next.surfaceModal && prev.surfaceModal) {
        const opener = sheetOpener;
        restoreFrame = requestAnimationFrame(() => {
          if (opener?.isConnected) opener.focus();
        });
      }
    });
    return () => {
      unsubscribePalette();
      unsubscribeSurface();
      cancelAnimationFrame(restoreFrame);
    };
  }, [isMobile]);
  // The single global keydown host — resolves combos against the registry (scope + overrides).
  useGlobalKeybindings();
  // Desktop launcher handoff (ADR 0057): the frameless ⌥Space launcher window can't
  // mutate this window's store, so its navigation commands forward a serializable
  // NavIntent over a Tauri event; the main window replays it here (the Rust shell has
  // already brought this window to the front via `focus_main`).
  useEffect(() => {
    let off = () => {};
    void listen<NavIntent>("palette:navigate", (intent) => applyNavIntent(intent)).then((fn) => {
      off = fn;
    });
    return () => off();
  }, []);
  // …and the same handoff for what a launcher row's `tool`/`emit` call came BACK with. The
  // launcher hides itself the moment a row fires, so a toast raised there would land in a
  // hidden webview; it forwards the outcome here instead (and has already raised this window
  // via `focus_main`).
  useForwardedPaletteNotices(toast);

  // The chat currently on screen — the Work view scopes its "This chat" filter and the
  // per-session directive ledger to it (null when no chat is selected / the console is signed
  // out, which the view reads as "no chat in view").
  const workSessionId = useSyncExternalStore(
    chatStore.subscribe,
    () => chatStore.getSnapshot().currentSessionId,
    () => null,
  );

  const workSources = useWorkItems({ sessionId: workSessionId ?? undefined, thisChatOnly: false });
  const attentionCount = needsYouCount(withSharedDecisions(workSources, decisions));

  // `frame` tells a framed surface whether it's rendering inside the right-rail dock or the
  // large shell modal — the rail host passes the default, the modal mount passes "modal". Only
  // the Work view reads it today (its rail/modal layout + default filters, #4955 §2.1/§5).
  function renderSurface(id: string, frame: "rail" | "modal" = "rail"): ReactNode {
    switch (id) {
      // The Work hub (#4955) is one right-rail surface: an Overview plus a section per work
      // source (Goals, Watches, Tasks, Schedules, Background agents, Decisions, Directives),
      // each self-registered into the view — the activity feed lives on the Feed pill's own
      // dialog, not here (S4c). Expand / Dock to rail come free from the SurfaceHost frame
      // this renders inside.
      case "work":
        return <WorkView frame={frame} sessionId={workSessionId ?? undefined} />;
      // Knowledge is the searchable Store; its Memory settings folded into
      // Settings ▸ Workspace ▸ Memory (ADR 0048 S-C).
      case "knowledge":
        return <KnowledgeStore />;
      // Memory inspector (ADR 0069 D7) — the delivery-layer audit surface: session
      // digests, hot memory, per-turn injection record.
      case "memory":
        return <MemorySurface />;
      // The code pane (ADR 0112) — read-only file + diff viewer; the heavy part is lazy.
      case "code":
        return codePane ? <CodeSurface /> : null;
      // Settings is no longer a rail surface (2026-06 consolidation) — it's a utility-bar
      // pill opening the settings dialog (SettingsOverlay). Notes is the first-party `notes`
      // plugin (ADR 0034 S4) — rendered via the default
      // plugin-view case below, not a native surface.
      default: {
        // Fork-contributed surface (src/ext seam, ADR 0038 D3) — rendered in-process.
        // Skip a requiresPlugin surface when its plugin is off (e.g. a stale saved order).
        const ext = registeredSurfaces().find((s) => s.id === id);
        if (ext && (!ext.requiresPlugin || enabledPluginIds.has(ext.requiresPlugin))) return ext.render();
        const v = allPluginViews.find((x) => x.key === id);
        return v ? <PluginView key={v.key} view={v} /> : null;
      }
    }
  }

  // Background event delivery (#1640): a plugin view whose iframe subscribed with
  // `background: true` stays MOUNTED (hidden) when another surface is active, so the
  // bridge keeps relaying bus events to it (a live map / dashboard keeps its model warm;
  // everyone else keeps the unmount + notification-dot default). Session-scoped: the set
  // only ever contains views the operator opened this session (the page can't ask before
  // its iframe exists), and it empties on reload.
  const pluginBackground = useUI((s) => s.pluginBackground);
  const backgroundViews = allPluginViews.filter((v) => pluginBackground[v.key]);
  const bgViewsFor = (side: "left" | "right" | "bottom") =>
    backgroundViews.filter((v) => railOrder[side].includes(v.key));
  // On mobile every dock's surfaces render in the one mobile pane — keep any DOCKED
  // background view mounted there (never one parked in the hidden bucket).
  const bgViewsDocked = backgroundViews.filter(
    (v) =>
      railOrder.left.includes(v.key) ||
      railOrder.right.includes(v.key) ||
      railOrder.bottom.includes(v.key),
  );

  // The plugin view `id` names when it renders as a plugin view — the same precedence as
  // renderSurface's default case (a fork surface with that id wins, so it is not a plugin view).
  function pluginViewFor(id: string): (typeof allPluginViews)[number] | undefined {
    if (registeredSurfaces().some((s) => s.id === id)) return undefined;
    return allPluginViews.find((v) => v.key === id);
  }

  // Render a dock's active surface, keeping that dock's background-delivery views
  // mounted-but-hidden. Every plugin view the dock shows — the active one AND the background
  // ones — renders inside ONE keyed slot list (a display swap, the ChatSlot #613 pattern), so
  // neither switching surfaces nor a page's `background: true` subscribe ever moves a mounted
  // PluginView in the tree. Before #4802 the active view rendered bare (renderSurface) and
  // jumped into a slot once it subscribed with background — React destroyed and recreated the
  // iframe, so the page reloaded mid-init (twice the module imports, a WebGL viewer built
  // twice). `claimed` holds the keys an earlier dock already mounted this render: a view key
  // gets ONE mounted copy across all docks, and a second dock asking for it shows a pointer.
  function renderDock(activeId: string, bgViews: typeof allPluginViews, claimed: Set<string>): ReactNode {
    const active = pluginViewFor(activeId);
    const slots = active && !bgViews.some((v) => v.key === active.key) ? [...bgViews, active] : bgViews;
    const mine = slots.filter((v) => !claimed.has(v.key));
    const activeElsewhere = active !== undefined && !mine.some((v) => v.key === active.key);
    for (const v of mine) claimed.add(v.key);
    if (activeElsewhere && import.meta.env.DEV) {
      console.warn(`[console] plugin view ${active.key} is already mounted in another dock; not mounting a second copy`);
    }
    return (
      <>
        {mine.map((v) => (
          <div
            key={v.key}
            className="plugin-bg-slot"
            style={{ display: activeId === v.key ? "contents" : "none" }}
          >
            <PluginView view={v} />
          </div>
        ))}
        {activeElsewhere ? (
          <div className="plugin-view-state" role="status" data-testid="plugin-view-elsewhere">
            <span>“{active.label}” is open in another panel.</span>
          </div>
        ) : activeId !== "chat" && !active ? (
          renderSurface(activeId)
        ) : null}
      </>
    );
  }

  // ── Chat-first mobile shell (ADR 0035 D6 as amended) ──
  // `mobileActive` doubles as the navigation stack: "chat" = the root, anything else = a
  // surface pushed over it. One level deep by design — a phone doesn't need a rail of
  // co-equal surfaces, it needs chat plus somewhere to go and back.
  const mobileAtRoot = mobileActive === "chat";
  const onMobileBack = useCallback(() => setMobileActive("chat"), [setMobileActive]);
  // Docked background plugin views live in the ROOT layer alongside chat: they're iframes
  // that must never unmount, and one of them can be the active surface (shown by display
  // toggle, no pushed layer) — which is why MobileShell inerts on `pushed`, not on back.
  const mobileIsBgView = bgViewsDocked.some((v) => v.key === mobileActive);
  const mobileRoot = (
    <>
      <ChatSlot
        onError={onChatError}
        active={mobileAtRoot}
        pluginView={chatSlotView}
        enabledPluginIds={enabledPluginIds}
      />
      {bgViewsDocked.map((v) => (
        <div
          key={v.key}
          className="plugin-bg-slot"
          style={{ display: mobileActive === v.key ? "contents" : "none" }}
        >
          <PluginView view={v} />
        </div>
      ))}
    </>
  );
  const mobilePushed = mobileAtRoot || mobileIsBgView ? null : renderSurface(mobileActive);
  const mobileTitle = mobileAtRoot
    ? ""
    : ([...railSurfaces("left"), ...railSurfaces("right"), ...railSurfaces("bottom")].find(
        (s) => s.id === mobileActive,
      )?.label ?? mobileActive);

  // Keep plugin views as first-class railOrder members (ADR 0036) — append new ones, prune gone.
  // Keyed on a stable signature so the effect only fires when the view set actually changes.
  // GATED on the runtime status having RESOLVED: on boot `runtime` is null → zero views →
  // reconcile would prune every persisted `plugin:` entry as "uninstalled", and the loaded set
  // would then re-append them at their MANIFEST placement — wiping the operator's drag-and-drop
  // rail layout on every reload. Unknown ≠ empty: never reconcile against an unresolved list.
  const pluginViewsLoaded = runtime !== null;
  const pluginViewSig = allPluginViews.map((v) => `${v.key}:${v.placement ?? "rail"}`).join(",");
  useEffect(() => {
    if (!pluginViewsLoaded) return;
    reconcilePluginViews([
      ...pluginRail.map((v) => ({ id: v.key, side: "left" as const })),
      ...pluginRightPanels.map((v) => ({ id: v.key, side: "right" as const })),
      ...pluginBottom.map((v) => ({ id: v.key, side: "bottom" as const })),
    ]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pluginViewSig, pluginViewsLoaded, reconcilePluginViews]);

  // Self-heal a persisted railOrder that's missing a CORE surface (e.g. Knowledge lost from a
  // layout saved before it existed / after an IA pass) — railSurfaces() never re-adds a missing
  // core surface, only plugin views. Runs once on mount; idempotent (no-op when the layout is
  // whole), so it can't churn or fight the operator's drag-and-drop order. Unlike plugin views
  // this is NOT gated on runtime — the core set is static, so there's no "unresolved" race.
  useEffect(() => {
    reconcileCoreSurfaces(CORE_SURFACES.map((s) => s.id));
  }, [reconcileCoreSurfaces]);

  // Active surface per rail, clamped to a member of that side (a moved surface never leaves a
  // stale active). Chat is no longer pinned — it lives on whichever rail holds it.
  const leftMembers = railSurfaces("left").map((s) => s.id);
  const rightMembers = railSurfaces("right").map((s) => s.id);
  const leftActive = leftMembers.includes(surface) ? surface : (leftMembers[0] ?? "chat");
  const rightActive = rightMembers.includes(rightPanel) ? rightPanel : (rightMembers[0] ?? "tasks");
  // Bottom dock active surface (mirror left/right) — clamp to a member of the bottom dock.
  const bottomMembers = railSurfaces("bottom").map((s) => s.id);
  const bottomActive = bottomMembers.includes(bottomPanel) ? bottomPanel : (bottomMembers[0] ?? "");
  // One mounted copy per plugin view key across the three docks (#4802) — filled by renderDock
  // in render order (left, right, bottom), fresh every render.
  const dockClaims = new Set<string>();
  // While a view is expanded into the shell modal (desktop only), the modal owns its
  // single mount — so no dock may also mount that view, as its active surface OR as a
  // background slot, or a plugin view's iframe is mounted twice, breaking #4802's one-copy
  // invariant. Palette commands can expand a view from any dock without changing its active
  // surface — hence the exclusions below. Closing the modal clears `surfaceModal`, so the
  // dock mounts the view again. The phone sheet follows the same single-mount rule.
  const expandedViewId = surfaceModal?.viewId;
  // Chat mounts unconditionally on whichever dock holds it (streaming continuity, #613) —
  // left, right, OR the bottom dock. Its slot stays mounted while another surface swaps in
  // on the same dock, so an in-flight stream survives a surface switch on any rail.
  const chatRail: "left" | "right" | "bottom" =
    railOrder.right.includes("chat")
      ? "right"
      : railOrder.bottom.includes("chat")
        ? "bottom"
        : "left";
  // Tablet portrait (#4336 S5): the right column floats over chat instead of splitting the
  // stage with it — see lib/useTabletOverlay.ts.
  const { active: tabletOverlay, dismiss: dismissTabletOverlay } = useTabletOverlay({
    isMobile,
    chatOnLeft: chatRail === "left",
  });
  // Background-stream pulse on the chat rail icon (#613 dot, ADR 0039): show it while a turn
  // streams and chat ISN'T the visible surface on its dock — collapse-aware, any rail. (The
  // old check keyed off the left-only `surface`, so it never pulsed for chat on right/bottom.)
  const chatVisible =
    chatRail === "left"
      ? leftActive === "chat" && !leftCollapsed
      : chatRail === "right"
        ? rightActive === "chat" && !rightCollapsed
        : bottomActive === "chat" && !bottomCollapsed;
  const chatDot = chatStreaming && !chatVisible;

  // Notification dots (ADR 0039): a bus event under `<pluginId>.*` lights that plugin's rail
  // icon until its surface is opened. Subscribe once; refs avoid resubscribing each render.
  const pluginDots = useUI((s) => s.pluginDots);
  const setPluginDot = useUI((s) => s.setPluginDot);
  const pluginKeysRef = useRef<string[]>([]);
  pluginKeysRef.current = allPluginViews.map((v) => v.key);
  // Which plugin surfaces are actually ON SCREEN — so we never dot what the user is looking at, and
  // we clear a dot only when its surface becomes visible. A COLLAPSED right panel is NOT visible
  // even though `rightActive` still names the last-selected panel (and it's persisted), so it must
  // be excluded — otherwise that panel could never light a dot.
  const visibleKeys: string[] = [leftActive, mobileActive];
  if (!rightCollapsed) visibleKeys.push(rightActive);
  if (!bottomCollapsed && bottomActive) visibleKeys.push(bottomActive);
  const activeKeysRef = useRef<Set<string>>(new Set());
  activeKeysRef.current = new Set(visibleKeys);
  useEffect(
    () =>
      onTopic("#", (_data, topic) => {
        const pid = topic.split(".")[0];
        if (!pid) return;
        for (const key of pluginKeysRef.current) {
          // key === `plugin:<pid>:<viewId>`; dot it unless its surface is already on screen.
          if (key.startsWith(`plugin:${pid}:`) && !activeKeysRef.current.has(key)) {
            setPluginDot(key, true);
          }
        }
      }),
    [setPluginDot],
  );
  // Clear a plugin surface's dot once it's actually visible on screen.
  useEffect(() => {
    for (const key of visibleKeys) {
      if (key && key.startsWith("plugin:")) setPluginDot(key, false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [leftActive, rightActive, bottomActive, mobileActive, rightCollapsed, bottomCollapsed, setPluginDot]);

  return (
    <>
    {/* Command palette (⌘⇧K, ADR 0057) — portals over the shell; the same component
        backs the desktop quick-command (step 4). */}
    <CommandPalette open={paletteOpen} onOpenChange={setPaletteOpen} registry={paletteRegistry} />
    <div className={`app-shell${isTauriMac ? " is-tauri-mac" : ""}`}>
      <div
        role="status"
        aria-live="polite"
        aria-atomic="true"
        data-testid="decision-announcement"
        style={{ position: "absolute", width: 1, height: 1, overflow: "hidden", clipPath: "inset(50%)" }}
      >
        {decisionAnnouncements.map(({ id, text }) => <span key={id}>{text} </span>)}
      </div>

      {/* Cross-agent awareness: toast + native-notify when ANOTHER agent's turn
          finishes (per-window SSE can't see it — this watches the other slugs'
          persisted in-flight turns and polls their durable tasks via the hub). */}
      <FleetTurnWatch />
      {/* Background subagents (ADR 0050): when a detached job finishes, push its result
          live into the spawning chat (a system message + toast) if it's still open —
          instead of waiting for the next message to surface it. */}
      <BackgroundWatch />
      <DownloadWatch />
      {/* Scheduled tasks (#2990): when a fire completes, deliver its result back to the
          chat that created the schedule as a ScheduledReportCard (or a compact chip on
          recurring re-fires) if that chat is open — instead of it hiding in Activity. */}
      <ScheduledWatch />
      {/* A clicked push notification (ADR 0135 W2) opens what it is about: a decision's
          answer form, not whatever screen the console was left on. */}
      <NoticeClickWatch />
      {/* Browser storage upkeep (ADR 0114 D5/D6): keep localStorage under budget by
          clearing old agents' saved chats, and say so when it does. */}
      <StorageUpkeep />
      {/* wait/scheduled resumes (ADR 0053, bd-k02): a server-fired resume turn lands in
          the chat thread; surface it live in the open tab instead of on next interaction. */}
      <ChatResumeWatch />
      {/* Session attendance (#3110): hold an SSE presence stream open for the on-screen chat so
          a background-resume delivered into it can park for HITL (an operator is watching) instead
          of auto-answering. Released on session switch / unmount → the session reads unattended. */}
      <ChatAttendance />
      <ArtifactOpenWatch />
      {/* Server-initiated turns (#1767): background push-resume / scheduled / watch fires
          hold the connection open for the whole turn but never stream to the browser —
          drive the chat typing indicator off turn.started/turn.finished so the app doesn't
          look hung during its longest turns. */}
      <ServerTurnWatch />
      {/* Agent-initiated plugin changes (ADR 0096 D8): the devkit's build loop and the
          autoupdate sweep publish plugin.changed/plugin.updated — refetch the plugin
          queries so a rail view the agent just enabled appears without a manual refresh. */}
      <PluginChangeWatch />
      {/* Code pane live updates (ADR 0112): `fs.changed` — a coding delegate's or the agent's
          own edit inside a registered project — re-fetches the pane's diff + open file, and
          moves a following pane to a delegate's edit. No Refresh click needed. */}
      <CodeChangeWatch />
      {/* Tenant guard: if a DIFFERENT backend now owns this origin (the HUB re-keyed —
          a fork booted on the old port), drop the previous tenant's persisted chat view.
          Keyed on the HUB's uid, NOT the focused agent's — switching fleet agents keeps
          the same hub, so it must not clear chat on a normal swap. */}
      <TenantGuard uid={hostUidQ.data?.instance_uid} />
      {/* ADR 0104/#2888: after tenant identity is verified, recover recent
          server-known chats missing from this browser. Non-empty local copies
          remain authoritative; failures are intentionally invisible. */}
      <SessionHistoryHydrator tenantUid={hostUidQ.data?.instance_uid} />
      {/* macOS desktop: the topbar IS the window's drag region (its brand insets
          right of the native traffic lights — see `.is-tauri-mac .topbar`).
          Interactive children (the status dot) stay clickable; harmless on web. */}
      {/* White-label top bar — DS Header (protoContent #159). name follows the configured
          identity (Settings ▸ Identity), org is identity.org (falls back to protoLabs.studio),
          logo is the brand mark, status is the glanceable health light. BASE_URL is "/app/" in
          dev and "./" in the desktop build (assets sit at the root). dragRegion = the Tauri
          window drag region. */}
      {/* Mobile runs a different SHELL, not a different layout of the same one — chat is the
          root view and surfaces push over it (ADR 0035 D6 as amended). The DS AppShell can't
          express that: its mobile branch is a hard early return, and escaping it by dropping
          `mobileItems`/`quickBarIds` falls through to the desktop tree. So below 768px we own
          the shell; the DS one still drives every desktop viewport unchanged. */}
      {isMobile ? (
        <MobileShell
          needsYouCount={attentionCount}
          root={mobileRoot}
          pushed={mobilePushed}
          title={mobileTitle}
          showBack={!mobileAtRoot}
          onBack={onMobileBack}
          onOpenDrawer={() => setDrawerOpen(true)}
          onOpenWork={() => useUI.getState().openSurfaceModal("work")}
          sheetOpen={!!surfaceModal || decisions.panelOpen || drawerOpen || globalSettingsOpen}
          sessionSheetOpen={sessionSheetOpen}
          onSessionSheetChange={setSessionSheetOpen}
          banners={
            <>
              {missingFolderBanners}
              {stringWarnings.map((w) => (
                <Alert status="warning" className="shell-warning-banner" key={w}>
                  {w}
                </Alert>
              ))}
              {visibleSetupGaps.map((gap) => (
                <SetupGapBanner key={gapIdentity(gap)} gap={gap} onDismiss={() => dismissSetupGap(gap)} />
              ))}
              <StorageWarning />
              <AgentDownBanner />
              <HomeOriginNotice />
              <SignedOutBanner runtime={runtime} />
            </>
          }
        />
      ) : (
      <>
      <div className="app-topbar">
      <Header
        dragRegion
        logo={<ProtoLabsIcon variant="outline" tone="accent" size={22} decorative />}
        name={
          <FleetSwitcher
            fallbackName={brandName(runtime?.identity?.name)}
            onNewAgent={() => {
              // Fleet lives in the Global settings overlay now (header drawer). Open it on
              // the Fleet section + ask the panel to pop the new-agent picker on mount.
              setFleetStartNew(true);
              openGlobalSettings("fleet");
            }}
            // "Fleet settings" → the fleet management dialog (no new-agent picker).
            onManageFleet={() => openGlobalSettings("fleet")}
          />
        }
        org={runtime?.identity?.org || "protoLabs.studio"}
      />
      {/* Top-right hamburger → the app drawer (Global settings, Telemetry, links; mobile nav). */}
      <div className="app-topbar-menu">
        <HamburgerMenu onOpen={() => setDrawerOpen(true)} />
      </div>
      </div>

      {/* Operational warnings from the runtime status (#706 co-located instances etc.) —
          a slim alert strip under the topbar. Server-driven: appears/clears with the poll.
          DS Alert owns the visuals; the class is placement + the e2e hook. */}
      {missingFolderBanners}
      {stringWarnings.map((w) => (
        <Alert status="warning" className="shell-warning-banner" key={w}>
          {w}
        </Alert>
      ))}

      {/* Structured plugin setup gaps (setup_gaps.py) — same strip, but actionable +
          dismissible: an allowlisted action opens its plugin-config dialog, and a
          session-scoped dismiss hides the unchanged gap without touching server config. */}
      {visibleSetupGaps.map((gap) => (
        <SetupGapBanner key={gapIdentity(gap)} gap={gap} onDismiss={() => dismissSetupGap(gap)} />
      ))}

      {/* Focused fleet member stopped mid-session (the boot gate only catches boot-time
          down; a runtime stop otherwise surfaces only as plugin views 409-ing). Slim
          strip with a hub-routed Start; renders nothing on the host or a running agent. */}
      <StorageWarning />
      <AgentDownBanner />
      {/* A paired phone whose home origin stopped answering: its other addresses (ADR 0121 D1). */}
      <HomeOriginNotice />

      {/* Deliberate OAuth signed-out state (#2513) — visible status + the reconnect
          control in view, instead of reading as a failed boot. */}
      <SignedOutBanner runtime={runtime} />

      {/* The dual-rail shell is now the DS AppShell (ADR 0035 + #144): rails (drag-to-reorder +
          cross-rail via dnd-kit), resizable right column, mobile shell, and the utility bar — all
          controlled. We own the surface registry + persistence (railOrder/widths/active in the UI
          store); the shell renders our content + emits callbacks. Chat mounts UNCONDITIONALLY
          (streaming continuity #613) inside the column content, on whichever rail holds it. */}
      <AppShell
        className={tabletOverlay ? "app-shell-main app-shell-main--tablet-overlay" : "app-shell-main"}
        leftItems={railSurfaces("left").map((s) => ({
          ...s,
          dot: s.id === "chat" ? chatDot : pluginDots[s.id] || undefined,
        }))}
        rightItems={railSurfaces("right").map((s) => ({
          ...s,
          dot: s.id === "chat" ? chatDot : pluginDots[s.id] || undefined,
        }))}
        bottomItems={railSurfaces("bottom").map((s) => ({
          ...s,
          dot: s.id === "chat" ? chatDot : pluginDots[s.id] || undefined,
        }))}
        activeLeft={leftCollapsed ? "" : leftActive}
        activeRight={rightCollapsed ? "" : rightActive}
        activeBottom={bottomCollapsed ? "" : bottomActive}
        onSelect={(side, id) => {
          // Click the already-open view's icon → toggle the panel closed; otherwise open the
          // panel on the clicked view (re-opening it if it was collapsed).
          if (side === "left") {
            if (!leftCollapsed && leftActive === id) setLeftCollapsed(true);
            else { setSurface(id); setLeftCollapsed(false); }
          } else if (side === "right") {
            if (!rightCollapsed && rightActive === id) setRightCollapsed(true);
            else { setRightPanel(id); setRightCollapsed(false); }
          } else {
            if (!bottomCollapsed && bottomActive === id) setBottomCollapsed(true);
            else { setBottomPanel(id); setBottomCollapsed(false); }
          }
        }}
        onRailBackgroundContextMenu={onRailBackgroundContextMenu}
        onRailContextMenu={(side, e, id) => {
          // A plugin view's rail id is `plugin:<pluginId>:<viewId>` — resolve the owning
          // plugin's id + display name so the menu can offer "Configure…" (ADR 0036/0059).
          const pluginId = id.startsWith("plugin:") ? id.split(":")[1] : undefined;
          const rec = pluginId ? runtime?.plugins?.find((p) => p.id === pluginId) : undefined;
          const pluginName = pluginId ? (rec?.name ?? pluginId) : undefined;
          // Version + lifecycle affordances (#1521 / #1522): removable = tracked in the
          // writable plugins dir (git-installed / local copy; in-tree built-ins aren't in
          // this list and are refused server-side); updatable = the freshness poll says
          // this plugin is behind its ref. Both feed the Update / Uninstall menu gating.
          const removable = pluginId ? (installedPluginsQ.data?.plugins ?? []).some((pl) => pl.id === pluginId) : false;
          const updatable = pluginId
            ? Boolean((pluginUpdatesQ.data?.plugins ?? []).find((u) => u.id === pluginId)?.behind)
            : false;
          openContextMenu("rail-surface", e, {
            id,
            side,
            pluginId,
            pluginName,
            pluginVersion: rec?.version,
            pluginBuiltin: rec?.builtin,
            pluginRemovable: removable,
            pluginUpdatable: updatable,
          });
        }}
        onRailReorder={(next) => {
          // Chat can dock anywhere now — left, right, or the bottom dock. Its slot mounts
          // unconditionally on whichever dock holds it (bottomContent mirrors the side rails),
          // so streaming survives a surface switch on any rail. No bounce-back guard needed.
          setRailOrder(next);
        }}
        rightWidth={rightWidth}
        onRightWidthChange={setRightWidth}
        rightCollapsed={rightCollapsed}
        onCollapse={setRightCollapsed}
        leftCollapsed={leftCollapsed}
        onLeftCollapse={setLeftCollapsed}
        bottomHeight={bottomHeight}
        onBottomHeightChange={setBottomHeight}
        bottomCollapsed={bottomCollapsed}
        onBottomCollapse={setBottomCollapsed}
        // Let the left column narrow to 200 before it snaps/collapses (the DS default is
        // 280, which left a 140–280 dead zone where a narrowed left snapped back up).
        minLeftWidth={200}
        // Mobile bottom bar = the quick-bar (first 5 of quickBarIds). The DS shell's own
        // "More" button is hidden (app-drawer.css) — the unified mobile "more" is the
        // header hamburger's AppDrawer (surfaces + global settings + links). We still pass
        // the full surface set so the bar resolves its quick icons (and the DS sheet would
        // degrade gracefully if ever shown).
        mobileItems={[...railSurfaces("left"), ...railSurfaces("right"), ...railSurfaces("bottom")]
          .map((s) => ({ ...s, dot: pluginDots[s.id] || undefined }))}
        mobileActiveId={mobileActive}
        onMobileSelect={setMobileActive}
        quickBarIds={quickBar}
        leftContent={
          <>
            {/* Tablet portrait (#4336 S5): while the right panel floats over chat, a scrim
                covers chat — it reads as "behind" and a tap on it closes the panel without
                also landing on whatever was underneath. */}
            {tabletOverlay && !rightCollapsed ? (
              <div
                className="tablet-scrim"
                data-testid="tablet-scrim"
                aria-hidden="true"
                onClick={dismissTabletOverlay}
              />
            ) : null}
            {chatRail === "left" || isMobile ? (
              <ChatSlot
                onError={onChatError}
                active={(isMobile ? mobileActive : leftActive) === "chat"}
                pluginView={chatSlotView}
                enabledPluginIds={enabledPluginIds}
              />
            ) : null}
            {renderDock(
              (isMobile ? mobileActive : leftActive) === expandedViewId ? "" : isMobile ? mobileActive : leftActive,
              (isMobile ? bgViewsDocked : bgViewsFor("left")).filter((v) => v.key !== expandedViewId),
              dockClaims,
            )}
          </>
        }
        rightContent={
          <>
            {chatRail === "right" ? (
              <ChatSlot
                onError={onChatError}
                active={rightActive === "chat"}
                pluginView={chatSlotView}
                enabledPluginIds={enabledPluginIds}
              />
            ) : null}
            {/* On mobile the right dock's surfaces render in the mobile pane instead —
                pass no bg views here so a background iframe is never mounted twice.
                (The DS AppShell renders only leftContent below its mobile breakpoint, so
                this host never mounts on the phone — no Expand control there, Q16/§3.1.) */}
            {/* Every right-dock view gets a rail header with Expand (#4955 §3.1): the
                SurfaceHost frames renderDock's own render — unchanged below it, so #4802's
                keyed-slot / background-delivery mounting is preserved. The host is mounted
                UNCONDITIONALLY so renderDock keeps ONE React tree position whatever the
                active view — switching Chat ⇄ any other view never remounts its background
                plugin iframes. Chat is pinned and always-mounted (ChatSlot above) and has no
                modal to expand into, so it passes no `view`: the host then frames the dock
                render with no header. While a view is expanded, the shell modal owns its single
                mount, so it's withheld from the dock render (see `expandedViewId`). */}
            <SurfaceHost
              frame="rail"
              view={
                rightActive === "chat"
                  ? undefined
                  : { id: rightActive, title: metaFor(rightActive)?.label ?? rightActive }
              }
            >
              {renderDock(
                // The expanded view renders ONLY in the shell modal — pass "" so the dock mounts
                // no active content for it (renderSurface("") is null), keeping the mount single.
                expandedViewId === rightActive ? "" : rightActive,
                // …and drop it from this dock's background slots too, so a background-delivery
                // iframe for the expanded view can't be the second copy.
                isMobile ? [] : bgViewsFor("right").filter((v) => v.key !== expandedViewId),
                dockClaims,
              )}
            </SurfaceHost>
          </>
        }
        bottomContent={
          <>
            {/* Chat on the bottom dock mounts the same way it does on a side rail: the slot
                is always present (hidden when not active) so a switch to another bottom
                surface — or back — never tears down an in-flight stream (#613). */}
            {chatRail === "bottom" ? (
              <ChatSlot
                onError={onChatError}
                active={bottomActive === "chat"}
                pluginView={chatSlotView}
                enabledPluginIds={enabledPluginIds}
              />
            ) : null}
            {renderDock(
              expandedViewId === bottomActive ? "" : bottomActive,
              isMobile ? [] : bgViewsFor("bottom").filter((v) => v.key !== expandedViewId),
              dockClaims,
            )}
          </>
        }
        utilityBar={
          <UtilityBar
            // Bottom-left = widgets, bottom-right = layout (2026-06 IA pass). Docs +
            // GitHub moved into the header drawer.
            start={
              <>
                {/* Settings (far left, 2026-06 consolidation) — opens the one settings dialog
                    (SettingsOverlay). A plain pill, not a UtilityWidget, so the drawer +
                    palette deep-links can open it too via the store flag (openGlobalSettings). */}
                <Tooltip label="Settings — model, plugins, knowledge & more">
                  <Button
                    icon
                    size="xs"
                    variant="ghost"
                    type="button"
                    aria-label="Settings"
                    data-testid="settings-widget"
                    onClick={() => openGlobalSettings()}
                  >
                    <Settings2 size={14} />
                  </Button>
                </Tooltip>
                {/* No palette pill here (2026-11-28): the command palette is being redesigned,
                    so the desktop bar stops offering it and ⌘⇧K (palette.toggle) is the way in.
                    PaletteButton.tsx stays on disk, unmounted, for the redesign to reuse.
                    No Decisions pill either (2026-11-28): Work's Needs you lane already lists
                    pending decisions, so the bar doesn't offer a second entry point.
                    DecisionsWidget.tsx stays on disk, unmounted. */}
                {/* Widgets (bottom-left): background subagents (ADR 0050 Phase 3) and the
                    unified feed (#3029) — one pill merging the former inbox + read-only
                    Activity feeds. Background jobs open their Work section; the feed opens
                    its own dialog (Work has no Activity section since S4c). */}
                <BackgroundJobs />
                <ActivityWidget />
                {/* Plugin-contributed utility widgets (`views[].utility`): a pill that opens
                    the plugin's iframe in a dialog, with hover info. Reuses PluginView. */}
                {utilityWidgetViews.map((v) => {
                  const pluginId = v.key.split(":")[1];
                  const pluginName = runtime?.plugins?.find((p) => p.id === pluginId)?.name ?? pluginId;
                  return (
                  <UtilityWidget
                    key={v.key}
                    testId={`util-widget-${v.id}`}
                    icon={pluginViewIcon(v.icon, 14)}
                    label={v.label}
                    info={typeof v.utility === "object" && v.utility?.info ? v.utility.info : `Open ${v.label}`}
                    dialogTitle={v.label}
                    dialogWidth="min(900px, 96vw)"
                    onContextMenu={(e) => openContextMenu("util-widget", e, { pluginId, pluginName })}
                  >
                    <div className="plugin-widget-dialog">
                      <PluginView view={v} />
                    </div>
                  </UtilityWidget>
                  );
                })}
              </>
            }
            end={
              <>
                <Tooltip
                  label={
                    bottomActive
                      ? bottomCollapsed
                        ? "Show bottom panel"
                        : "Hide bottom panel"
                      : "No bottom panel — move a surface to the bottom dock"
                  }
                >
                  <Button
                    icon
                    size="xs"
                    variant="ghost"
                    type="button"
                    onClick={() => setBottomCollapsed(!bottomCollapsed)}
                    disabled={!bottomActive}
                    aria-pressed={!bottomCollapsed}
                    aria-label="Toggle bottom panel"
                    data-testid="toggle-bottom"
                  >
                    <PanelBottom size={14} />
                  </Button>
                </Tooltip>
                <Tooltip
                  label={
                    leftMembers.length === 0
                      ? "No panels in the left rail"
                      : leftCollapsed
                        ? "Show left panel"
                        : "Hide left panel"
                  }
                >
                  <Button
                    icon
                    size="xs"
                    variant="ghost"
                    type="button"
                    onClick={() => setLeftCollapsed(!leftCollapsed)}
                    disabled={leftMembers.length === 0}
                    aria-pressed={!leftCollapsed}
                    aria-label="Toggle left panel"
                    data-testid="toggle-left"
                  >
                    <PanelLeft size={14} />
                  </Button>
                </Tooltip>
                <Tooltip
                  label={
                    rightMembers.length === 0
                      ? "No panels in the right rail"
                      : rightCollapsed
                        ? "Show side panel"
                        : "Hide side panel"
                  }
                >
                  <Button
                    icon
                    size="xs"
                    variant="ghost"
                    type="button"
                    onClick={() => setRightCollapsed(!rightCollapsed)}
                    disabled={rightMembers.length === 0}
                    aria-pressed={!rightCollapsed}
                    aria-label="Toggle side panel"
                    data-testid="toggle-right"
                  >
                    <PanelRight size={14} />
                  </Button>
                </Tooltip>
              </>
            }
          />
        }
      />
      </>
      )}

      <SetupWizard
        open={runtime?.setup_complete === false}
        projectPath={projectPath}
        onProjectPathChange={setProjectPath}
        onFinished={() => invalidateAllAfterSetup(queryClient)}
      />

      <ConfirmDialog
        open={confirmState !== null}
        title={confirmState?.title ?? ""}
        confirmLabel={confirmState?.confirmLabel ?? "Delete"}
        destructive
        onConfirm={() => {
          confirmState?.onConfirm();
          setConfirmState(null);
        }}
        onClose={() => setConfirmState(null)}
      >
        {confirmState?.message}
      </ConfirmDialog>
    </div>
    {/* App-wide right-click menu (ADR 0036) — one renderer; menus come from the registry.
        Rendered OUTSIDE the .app-shell grid: the DS Menu stays mounted to hold its ref, so
        its (closed) anchor would otherwise be a stray 4th grid row and break the layout. */}
    <ContextMenuRenderer />
    {/* Full-screen document reader (ADR 0062) — one root host; opened from anywhere via
        openDocument() (chat background-report card, Activity feed, future views). */}
    <DocumentViewer />
    {/* The run inspector drawer (#4726) — one root host, opened via openRunInspector(). */}
    <RunInspector />
    {/* The large-modal surface host (#4955 §3.1) — one shell-level mount, open while
        `surfaceModal` is set. It frames the SAME view the rail would, resolved through the
        same renderSurface / plugin-view path, so Expand ⇄ Dock to rail stays in sync with
        the right dock. Phones use a full-screen bottom sheet; desktop keeps the wide
        Dialog frame and its Dock control. */}
    {surfaceModal ? (
      <SurfaceHost
        frame={isMobile ? "sheet" : "modal"}
        view={
          surfaceModal.viewId === "chat"
            ? undefined
            : { id: surfaceModal.viewId, title: metaFor(surfaceModal.viewId)?.label ?? surfaceModal.viewId }
        }
      >
        {renderSurface(surfaceModal.viewId, "modal")}
      </SurfaceHost>
    ) : null}
    {/* The header drawer (hamburger) — global actions + (on mobile) surface nav. */}
    <AppDrawer
      open={drawerOpen}
      badges={{ work: attentionCount }}
      onClose={() => setDrawerOpen(false)}
      mobile={isMobile}
      surfaces={[...railSurfaces("left"), ...railSurfaces("right"), ...railSurfaces("bottom")].map((s) => ({
        id: s.id,
        label: s.label,
        icon: s.icon,
      }))}
      activeSurface={isMobile ? mobileActive : leftActive}
      onSelectSurface={(id) => {
        if (isMobile && id === "work") useUI.getState().openSurfaceModal("work");
        else setMobileActive(id);
      }}
      onOpenGlobal={openGlobalSettings}
      version={runtime?.version}
      identity={
        <FleetSwitcher
          fallbackName={brandName(runtime?.identity?.name)}
          onNewAgent={() => {
            setFleetStartNew(true);
            openGlobalSettings("fleet");
          }}
          onManageFleet={() => openGlobalSettings("fleet")}
        />
      }
    />
    {/* Global settings overlay — opened from the drawer or a palette deep-link (store-driven). */}
    <SettingsOverlay
      open={globalSettingsOpen}
      section={globalSettingsSection}
      onClose={closeGlobalSettings}
    />
    {/* Per-plugin Configure now opens as a Settings PANE (Settings ▸ Plugins ▸ <plugin>, #4488 —
        superseding the ADR 0059 modal): `openPluginConfig` opens Settings on the Plugins section
        and SettingsSurface renders the pane, so there is no longer a root dialog mount here. */}
    {/* Rail context-menu plugin actions (#1521 / #1522) — fires an Update, or renders the
        Uninstall confirm, for a plugin right-clicked on its rail icon. One root mount. */}
    <PluginRailManage />
    </>
  );
}
