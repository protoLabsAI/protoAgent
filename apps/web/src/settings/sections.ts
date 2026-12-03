import { visibleSections } from "./sectionGate";
import type { GatedSection } from "./sectionGate";

// The Settings section TABLE — ids, labels, icon names, gates, group order — and nothing else.
//
// This module is a LEAF ON PURPOSE. Its only import is ./sectionGate, which itself imports
// nothing; it pulls in no React, no lucide components and no panels. That is what lets a
// consumer that merely needs to NAME a settings section (⌘K, a deep link, the desktop
// Launcher window, which mounts the palette registry but never mounts App) read the table
// without depending on the whole settings tree: importing anything at all from
// SettingsSurface.tsx drags ~105 first-party modules of panel source in with it.
//
// Be precise about what that buys, because the tempting claim is FALSE today: main.tsx
// imports App and Launcher statically and vite declares no `manualChunks`, so both desktop
// windows load ONE entry chunk and the panel tree is already in the Launcher's bytes. The
// leaf saves no bytes right now. It keeps the module GRAPH honest, which is (a) what makes a
// by-name consumer's import list short enough to assert at all — CI has no bundle-size gate,
// so a source guard is the only kind available, and sections.test.ts is it — and (b) the
// precondition for the split that WOULD save bytes: lazy-loading App so the Launcher window
// stops shipping the console. app/settingsPalette.test.ts pins the one-entry-chunk fact, so
// this paragraph fails the day it stops being true.
//
// SettingsSurface.tsx COMPOSES this table with the halves that genuinely need React: the
// `render: () => …` per id and the name → lucide component map.
//
// Settings readability: one surface grouped by the operator's question. This agent includes
// Theme and Tracing; What it can use holds managers; Access holds ownership and credentials.
// This computer holds the hub roster and host-only diagnostics; This device holds preferences.
// Copy & move sits last without a heading. Grouping changes neither config scope nor saved ids.

export type SectionMeta = GatedSection & {
  /** Nav label. Stable — the persisted `settingsSection` in uiStore keys off `id`, not this. */
  label: string;
  /**
   * The lucide icon's CANONICAL name, never the component: a component here would drag
   * lucide-react into every consumer of this table. Both of today's consumers — the Settings
   * rail and ⌘K's generated deep-links — draw it through ./sectionIcons, one static
   * exhaustive map, which is what lets a second consumer NAME a section for free and DRAW it
   * for ~0 bytes. That map does NOT vouch for the name, though: lucide keeps DEPRECATED
   * aliases (`BarChart3`) as top-level named exports after dropping them from its `icons`
   * map, so an alias type-checks against `Record<SettingsSectionIcon, LucideIcon>` and renders
   * perfectly, while being invisible to anything that resolves the STRING — `icons[name] ||
   * Package`, which is what lib/lucideIcon does for a name chosen at runtime and what the next
   * consumer (a plugin's rail, a fork) will do. Storing names is only worth it while they stay
   * resolvable, so sections.test.ts pins every one against `icons`.
   */
  icon: string;
};

// THIS AGENT — definition, tracing and appearance. Tracing stays reachable in member windows.
export const AGENT_SECTIONS = [
  { id: "model", label: "Model", icon: "Cpu" },
  { id: "identity", label: "Personality", icon: "Sparkles" },
  { id: "behavior", label: "Behavior", icon: "Brain" },
  { id: "knowledge", label: "Knowledge", icon: "Database" },
  { id: "tracing", label: "Tracing", icon: "Activity" },
  { id: "plugins", label: "Plugins", icon: "Puzzle" },
  { id: "theme", label: "Theme", icon: "Palette" },
] as const satisfies readonly SectionMeta[];

// WHAT IT CAN USE — managers retain their contextual sharing/tier chips.
export const CAPABILITY_SECTIONS = [
  { id: "tools", label: "Tools", icon: "Wrench" },
  { id: "skills", label: "Skills", icon: "BookMarked" },
  { id: "mcp", label: "Connectors", icon: "Plug" },
  { id: "subagents", label: "Helper agents", icon: "Bot" },
  { id: "delegates", label: "Outside agents", icon: "Network" },
] as const satisfies readonly SectionMeta[];

// ACCESS — ownership, ungated pairing, and feature-flagged external secrets.
export const ACCESS_SECTIONS = [
  { id: "access", label: "Owner & access", icon: "KeyRound" },
  { id: "devices", label: "Paired devices", icon: "Smartphone" },
  { id: "secrets", label: "Secrets", icon: "Lock", flag: "secrets-panel" },
] as const satisfies readonly SectionMeta[];

// THIS COMPUTER — hub roster everywhere; Status and Usage & cost remain host-only.
export const BOX_SECTIONS = [
  { id: "fleet", label: "Agents", icon: "Server" },
  { id: "overview", label: "Status", icon: "Gauge", hostOnly: true },
  { id: "telemetry", label: "Usage & cost", icon: "ChartColumn", hostOnly: true },
] as const satisfies readonly SectionMeta[];

// THIS DEVICE — preferences keep their existing backends and storage scope.
export const CONSOLE_SECTIONS = [
  { id: "chat", label: "Chat", icon: "MessageSquare" },
  { id: "keybindings", label: "Keyboard shortcuts", icon: "Keyboard" },
  { id: "storage", label: "Storage", icon: "HardDrive" },
] as const satisfies readonly SectionMeta[];

// No heading — Copy & move exports/imports the agent definition after all other groups.
export const TRANSFER_SECTIONS = [
  { id: "snapshot", label: "Copy & move", icon: "Package" },
] as const satisfies readonly SectionMeta[];

// The Developer panel (ADR 0068) joins "This device" only off prod — a dev build, a
// non-prod channel, or an explicit ?dev/?flag: reveal — so production operators never see it.
// It is appended at render time rather than carrying a `flag:` because its visibility is a
// CHANNEL decision (developerPanelVisible), not a per-flag one.
export const DEVELOPER_SECTION = {
  id: "developer",
  label: "Developer",
  icon: "FlaskConical",
} as const satisfies SectionMeta;

export const GROUP_LABELS = {
  agent: "This agent",
  capabilities: "What it can use",
  access: "Access",
  box: "This computer",
  console: "This device",
} as const;

/** The named nav headings, as a literal union — a `.label ===` match can't be fat-fingered. */
export type SettingsGroupLabel = (typeof GROUP_LABELS)[keyof typeof GROUP_LABELS];

/** Every declared section, gates ignored — the domain of the id/icon unions below. */
export const ALL_SECTIONS = [
  ...AGENT_SECTIONS,
  ...CAPABILITY_SECTIONS,
  ...ACCESS_SECTIONS,
  ...BOX_SECTIONS,
  ...CONSOLE_SECTIONS,
  DEVELOPER_SECTION,
  ...TRANSFER_SECTIONS,
] as const;

/** The persisted `settingsSection` ids (uiStore). Changing one is a migration, not a rename. */
export type SettingsSectionId = (typeof ALL_SECTIONS)[number]["id"];
/** The lucide names the table actually uses — keeps SettingsSurface's icon map exhaustive. */
export type SettingsSectionIcon = (typeof ALL_SECTIONS)[number]["icon"];
/**
 * A row of the table with its literal `id`/`icon` INTACT — deliberately not widened to
 * SectionMeta. Widening is what would force an `as SettingsSectionId` at every lookup, and a
 * cast is exactly where `Record<SettingsSectionId, …>` stops being a guarantee: it is checked
 * where the map is declared but not where it is read. Keeping the literals means a row that
 * reached `settingsSectionGroups` without reaching ALL_SECTIONS (two hand-kept compositions of
 * the same arrays) fails to type-check here, instead of rendering a blank pane and no glyph.
 */
export type SettingsSection = (typeof ALL_SECTIONS)[number];

/**
 * A nav group. `label` is OPTIONAL: the unnamed "Copy & move" group at the bottom
 * renders no heading in the rail — DS SideNav skips a null label — and gives its
 * palette rows no hint. Consumers must treat a missing label as "no heading", never as a
 * placeholder such as "Other".
 */
export type SectionGroup = { label?: SettingsGroupLabel; sections: SettingsSection[] };

export type SectionVisibility = {
  /** ADR 0068 flag predicate — useFlagPredicate() in the console. */
  flagOn: (id: string) => boolean;
  /**
   * isHostConsole(); false in a sister agent's window. REQUIRED, unlike `developerVisible`:
   * there is no safe default for it. Defaulting it to `true` (as this once did) hands a
   * consumer that forgot it the host console's answer, so a member window would offer
   * Status/Usage & cost deep links that then resolve to the first section instead — the exact
   * silent fallback quirk 2 below exists to prevent. Omitting `developerVisible` only ever
   * offers LESS, so that one keeps its default.
   */
  onHost: boolean;
  /** developerPanelVisible(channel) — appends the Developer section to "This device". */
  developerVisible?: boolean;
};

/**
 * The nav groups, in render order, with both quirks the surface has always had:
 *
 *  1. "This device" is NOT run through the gate. Its sections are device-local prefs with no
 *     flag and no host axis; instead the Developer section is APPENDED here when the channel
 *     allows it. A consumer that ran this group through `visibleSections` too would be
 *     mirroring a rule that does not exist.
 *  2. The "This computer" group is omitted only when it is EMPTY. Off the host console it NARROWS to
 *     Agents rather than disappearing — that is what keeps openGlobalSettings("fleet")
 *     resolving in a member window instead of falling back to the first section.
 */
export function settingsSectionGroups({
  flagOn,
  onHost,
  developerVisible = false,
}: SectionVisibility): SectionGroup[] {
  // Generic, not `(list: readonly SectionMeta[])`: the annotation would widen every row to
  // SectionMeta here and lose the literal ids/icons the consumer's exhaustive maps key off.
  const shown = <T extends SectionMeta>(list: readonly T[]) => visibleSections(list, flagOn, onHost);
  const agentSections = shown(AGENT_SECTIONS);
  const capabilitySections = shown(CAPABILITY_SECTIONS);
  const accessSections = shown(ACCESS_SECTIONS);
  const boxSections = shown(BOX_SECTIONS);
  const consoleSections: SettingsSection[] = developerVisible
    ? [...CONSOLE_SECTIONS, DEVELOPER_SECTION]
    : [...CONSOLE_SECTIONS];
  return [
    { label: GROUP_LABELS.agent, sections: agentSections },
    { label: GROUP_LABELS.capabilities, sections: capabilitySections },
    { label: GROUP_LABELS.access, sections: accessSections },
    ...(boxSections.length ? [{ label: GROUP_LABELS.box, sections: boxSections }] : []),
    { label: GROUP_LABELS.console, sections: consoleSections },
    { sections: [...TRANSFER_SECTIONS] },
  ];
}

/**
 * The flat, ordered resolvable set — the same list a persisted/deep-linked id resolves
 * against. Flattening the groups (rather than re-deriving) is what keeps nav and resolution
 * from drifting apart: a section that is not in some group is not reachable, full stop.
 */
export function settingsSections(visibility: SectionVisibility): SettingsSection[] {
  return settingsSectionGroups(visibility).flatMap((g) => g.sections);
}
