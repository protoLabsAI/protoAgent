import { Boxes, Store } from "lucide-react";
import { useFlagPredicate } from "../flags/flags";
import { sectionIcon } from "./sectionIcons";
import { settingsSectionGroups } from "./sections";
import type { SettingsSection, SettingsSectionId } from "./sections";
import { useEffect, type ReactNode } from "react";

import { SideNav, Tabs } from "@protolabsai/ui/navigation";
import { StatusDot } from "@protolabsai/ui/data";
import { useQuery, useSuspenseQuery } from "@tanstack/react-query";

import { IdentityPanel } from "../agent/IdentityPanel";
import { pythonRuntimeQuery, runtimeStatusQuery } from "../lib/queries";
import { pythonRuntimeView } from "../app/pythonRuntime";
import { McpPanel } from "../app/McpPanel";
import { StagePanel } from "../app/ErrorBoundary";
import { SubagentsPanel } from "../app/SubagentsPanel";
import { ToolsPanel } from "../app/ToolsPanel";
import { isHostConsole } from "../lib/api";
import { PluginsSurface } from "../plugins/PluginsSurface";
import { PluginSettingsPane } from "../plugins/PluginSettingsDialog";
import { PlaybooksSurface } from "../playbooks/PlaybooksSurface";
import { TelemetrySurface } from "../telemetry/TelemetrySurface";
import { useIsMobile } from "../lib/useIsMobile";
import { useUI } from "../state/uiStore";
import { DelegatesSection } from "./DelegatesSection";
import { SnapshotPanel } from "./SnapshotPanel";
import { FleetSurface } from "./FleetSurface";
import { KeybindingsPanel } from "./KeybindingsPanel";
import { ChatSettingsPanel } from "./ChatSettingsPanel";
import { StoragePanel } from "./StoragePanel";
import { DeveloperPanel } from "./DeveloperPanel";
import { developerPanelVisible, useDeveloperChannel } from "../flags/flags";
import { OverviewPanel } from "./OverviewPanel";
import { DevicesPanel } from "./DevicesPanel";
import { SecretsPanel } from "./SecretsPanel";
import { ProvidersPanel } from "./ProvidersPanel";
import { SettingsCategoryPanel } from "./SettingsCategory";
import { ThemeSurface } from "./ThemeSurface";

// The Settings IA and the section TABLE (ids · labels · icon names · flag/hostOnly gates ·
// group order) live in ./sections — a leaf that imports neither React nor lucide, so ⌘K and
// the desktop Launcher can name a section without dragging this whole panel tree along, and
// the name → glyph map lives in ./sectionIcons, so they can DRAW one just as cheaply. This
// file supplies the half that genuinely needs the tree: what each id renders.

// Per-plugin Configure pane (settings-ux C1, #4488) — looks up the plugin's runtime meta
// (settings_tabs / loaded / error / incomplete) inside a Suspense boundary and hands it to the
// presentational pane. Kept separate from `PluginSettingsHome` so the suspense query lives
// under its own StagePanel, not above it.
function PluginConfigLoader({ pluginId, pluginName, onBack }: { pluginId: string; pluginName: string; onBack: () => void }) {
  const { data: runtime } = useSuspenseQuery(runtimeStatusQuery());
  const plugin = runtime.plugins?.find((p) => p.id === pluginId);
  return (
    <PluginSettingsPane
      pluginId={pluginId}
      pluginName={pluginName}
      needsConfig={plugin?.incomplete ? plugin.needs_config : undefined}
      settingsTabs={plugin?.settings_tabs}
      pluginLoaded={plugin?.loaded}
      pluginError={plugin?.error}
      onBack={onBack}
    />
  );
}

// The Plugins manager (install · enable · configure, plus the Discover directory) — the
// Plugins domain. Configure opens the plugin's own PANE here (Settings ▸ Plugins ▸ <plugin>,
// #4488), replacing the modal that stacked over Settings (ADR 0059); `configurePlugin` selects
// the pane vs the list.
function PluginSettingsHome() {
  const pluginsTab = useUI((s) => s.pluginsTab);
  const setPluginsTab = useUI((s) => s.setPluginsTab);
  const configurePlugin = useUI((s) => s.configurePlugin);
  const closePluginConfig = useUI((s) => s.closePluginConfig);
  if (configurePlugin) {
    return (
      <StagePanel label="plugin-config">
        <PluginConfigLoader
          key={configurePlugin.id}
          pluginId={configurePlugin.id}
          pluginName={configurePlugin.name}
          onBack={closePluginConfig}
        />
      </StagePanel>
    );
  }
  return (
    <>
      <Tabs
        responsive
        active={pluginsTab}
        onSelect={(t) => setPluginsTab(t as "local" | "market")}
        items={[
          { id: "local", label: "Installed", icon: <Boxes size={15} /> },
          { id: "market", label: "Discover", icon: <Store size={15} /> },
        ]}
      />
      <PluginsSurface tab={pluginsTab} />
    </>
  );
}

// What each section id RENDERS. Keyed by id and typed `Record<SettingsSectionId, …>`, so
// adding a row to the table without a panel here fails the build rather than blanking a pane.
const RENDERERS: Record<SettingsSectionId, () => ReactNode> = {
  identity: () => <IdentityPanel />,
  access: () => <SettingsCategoryPanel category="Identity" title="Owner & access" subtitle="Choose who can use and manage this agent." />,
  devices: () => <DevicesPanel />,
  // Connections is the first, default-open accordion group (the OAuth account lifecycle, #2460).
  model: () => (
    <SettingsCategoryPanel
      category="Model"
      title="Model"
      subtitle="Choose the models this agent uses."
      leadTitle="Connections"
      lead={<ProvidersPanel />}
    />
  ),
  behavior: () => <SettingsCategoryPanel category="Behavior" title="Behavior" subtitle="Choose how this agent works and responds." />,
  knowledge: () => <SettingsCategoryPanel category="Knowledge" title="Knowledge" subtitle="Choose what this agent remembers and recalls." />,
  // graph/settings_schema.py maps section "Tracing" → category "Observability"; naming any
  // other category here renders an empty panel (#3017).
  tracing: () => <SettingsCategoryPanel category="Observability" title="Tracing" subtitle="Record detailed activity for this agent in Langfuse." />,
  secrets: () => <SecretsPanel />,
  plugins: () => <PluginSettingsHome />,
  snapshot: () => <SnapshotPanel />,
  tools: () => <ToolsPanel />,
  mcp: () => <McpPanel />,
  skills: () => <PlaybooksSurface />,
  subagents: () => <SubagentsPanel />,
  delegates: () => <DelegatesSection />,
  overview: () => <OverviewPanel />,
  fleet: () => <FleetSurface />,
  telemetry: () => <TelemetrySurface />,
  theme: () => <ThemeSurface />,
  chat: () => <ChatSettingsPanel />,
  keybindings: () => <KeybindingsPanel />,
  storage: () => <StoragePanel />,
  developer: () => <DeveloperPanel />,
};

// One consolidated settings surface. `initialSection` deep-links a section (the overlay / a
// palette command). The Box group's agent-scoped sections are gated to the host console;
// Fleet is not.
export function SettingsSurface({ initialSection }: { initialSection?: string } = {}) {
  const onHost = isHostConsole();
  // On phones the two-column shell can't fit a 200px rail + readable content, so collapse
  // the SideNav to its DS Menu switcher (mobile only — the desktop rail is deliberately a tablist).
  const isMobile = useIsMobile();
  const persistedSection = useUI((s) => s.settingsSection);
  const setSection = useUI((s) => s.setSettingsSection);

  // Deep-link: select the requested section once when opened on one (overlay / palette).
  // BELT-AND-BRACES only. `openGlobalSettings(section)` already writes the active
  // `settingsSection`, precisely because this effect cannot be the authority: it is keyed on
  // the VALUE of `initialSection`, so re-running a deep-link for the section the dialog is
  // already pointed at never re-fires it (and the overlay's `key={section}` never remounts),
  // which used to leave the operator on whatever pane they had wandered to. This keeps a
  // mount with an `initialSection` the store didn't set — a fork embedding the surface
  // directly — landing on the right pane.
  useEffect(() => {
    if (initialSection) setSection(initialSection);
  }, [initialSection, setSection]);

  // The Developer panel (ADR 0068) joins "This console" only off prod — a dev build, a
  // non-prod channel, or an explicit ?dev/?flag: reveal — so production operators never see it.
  const channel = useDeveloperChannel();
  // settingsSectionGroups drops flag-off sections everywhere they'd be reachable — nav,
  // active-id resolution, and the palette/deep-link path that reads the same persisted id —
  // and the same for `hostOnly` sections off the host console. A sister agent's window keeps
  // the Box group, narrowed to what still names the box from there (Fleet). Narrowing the group —
  // rather than dropping it — is what makes the header's "Fleet settings" deep-link resolve in
  // a member window instead of silently falling back to the first section.
  const flagOn = useFlagPredicate();
  const groups = settingsSectionGroups({ flagOn, onHost, developerVisible: developerPanelVisible(channel) });

  // The resolvable set IS the flattened nav, so nothing can be reachable that isn't listed.
  const sections = groups.flatMap((g) => g.sections);
  const active = sections.find((s) => s.id === persistedSection) ?? sections[0];

  // #2186 — the managed Python runtime's state was computed for the Tools panel's
  // install card, but nothing ADVERTISED it before a tool call failed: on a stock
  // desktop install you learned the runtime was unprovisioned by tripping over it
  // mid-task. Badge the Tools nav entry whenever the card is actionable
  // (unprovisioned / stale baseline / failed install) so the state is met while
  // browsing, not at failure time — the deps_missing-badge pattern (ADR 0094 D4).
  const pyRuntime = pythonRuntimeView(useQuery(pythonRuntimeQuery()).data);
  const toolsBadge =
    pyRuntime.kind === "action" ? (
      <span
        title={
          pyRuntime.installing
            ? "Installing Python runtime…"
            : pyRuntime.error
              ? "Python runtime install failed — retry in Tools"
              : pyRuntime.stale
                ? "Python runtime needs a refresh"
                : "Python runtime not provisioned — execute_code and the document skills can't run yet"
        }
      >
        <StatusDot status="warning" pulse={pyRuntime.installing} />
      </span>
    ) : undefined;

  // No cast on either lookup: settingsSectionGroups hands back rows with literal ids/icons,
  // so an entry RENDERERS (or sectionIcons' map) doesn't cover is a type error here rather
  // than `undefined` — a crashed <Icon /> or a blank content pane at runtime.
  const toItem = (s: SettingsSection) => ({
    id: s.id,
    label: s.label,
    icon: sectionIcon(s.icon, 15),
    badge: s.id === "tools" ? toolsBadge : undefined,
  });
  const navGroups = groups.map((g) => ({ label: g.label, items: g.sections.map(toItem) }));

  return (
    <div className="settings-shell">
      <SideNav responsive={isMobile} ariaLabel="Settings sections" groups={navGroups} active={active.id} onSelect={(id) => setSection(id)} />
      {/* Keyed by section: switching sections remounts the content, so one section's unsaved
          edits can never carry into the next (they shared a React position before). */}
      <div className="settings-content" key={active.id}>
        {RENDERERS[active.id]()}
      </div>
    </div>
  );
}
