import "./settings.css";

import { Alert } from "@protolabsai/ui/data";
import { Combobox, DropdownSelect, Input, SecretInput, Switch, Textarea } from "@protolabsai/ui/forms";
import { Badge, Button } from "@protolabsai/ui/primitives";
import { useMutation, useQuery, useQueryClient, useSuspenseQuery } from "@tanstack/react-query";
import { ChevronDown, ChevronUp, RotateCcw, Save } from "lucide-react";

import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent, ReactNode } from "react";

import { Accordion, AccordionItem, PanelHeader, Tabs } from "@protolabsai/ui/navigation";
import { useToast } from "@protolabsai/ui/overlays";
import { StagePanel } from "../app/ErrorBoundary";
import { HelpLink, TestConnectionButton } from "../app/ui-kit";
import { api, isHostConsole } from "../lib/api";
import { errMsg } from "../lib/format";
import { queryKeys, settingsSchemaQuery } from "../lib/queries";
import type { ConfigPayload, PluginSettingsTabDescriptor, SettingsField, SettingsGroup } from "../lib/types";
import { InfoButton } from "./InfoButton";
import { ModelChainInput, foldLegacyFallbacks } from "./ModelChainInput";
import { ModelRolesGroup } from "./ModelRolesGroup";
import { PathListPicker } from "./PathListPicker";
import { PathPicker } from "./PathPicker";
import { StarterPromptsEditor, cleanStarterPrompts, starterPromptsValid, type StarterPromptsValue } from "./StarterPromptsEditor";
import { RestartNow } from "./RestartNow";
import { fieldVisible } from "./visibility";

export type PluginSettingsTab = PluginSettingsTabDescriptor & { groups: SettingsGroup[] };

// The `footer` slot is usually a plain node, but a caller that needs the panel's live unsaved
// values (Settings ▸ Secrets' Test connection, #4702) can pass a render function instead — it
// receives dirty edits and current form values (keys are dotted config paths). A ReactNode footer keeps
// working unchanged for every other caller. `setValue(key, value)` edits the draft only — the
// same path a typed field edit takes — so the pane's unsaved state, Discard and Save & apply
// behave as for any edit; nothing is saved until the operator presses Save & apply.
export type SettingsFooter = ReactNode | ((ctx: {
  dirty: Record<string, unknown>;
  values: Record<string, unknown>;
  setValue: (key: string, value: unknown) => void;
}) => ReactNode);

/** Build the ordered Configure tabs while retaining unassigned fields in the
 * backward-compatible Configuration fallback. Exported to pin the wire-to-UI
 * contract without coupling tests to Dialog focus management. */
export function pluginSettingsTabs(
  groups: SettingsGroup[],
  descriptors: PluginSettingsTabDescriptor[] = [],
): PluginSettingsTab[] {
  const fallback = groups.filter((group) => !group.settings_tab);
  // The `apply` save model (settings-ux C2, #4489) rides on the manifest descriptors, not
  // on a group's settings_tab meta — so a schema tab reads its save model from here by id.
  const descriptorById = new Map(descriptors.map((d) => [d.id, d]));
  const declared = new Map<string, PluginSettingsTab & { order: number }>();
  for (const group of groups) {
    const meta = group.settings_tab;
    if (!meta) continue;
    const tab = declared.get(meta.id);
    if (tab) tab.groups.push(group);
    else {
      const apply = descriptorById.get(meta.id)?.apply;
      declared.set(meta.id, { id: meta.id, label: meta.label, order: meta.order, ...(apply ? { apply } : {}), groups: [group] });
    }
  }
  // Path-backed descriptors have no settings group, but share the SAME ordered
  // registry so schema and plugin-owned tabs compose deterministically (#3180).
  for (const [order, descriptor] of descriptors.entries()) {
    if (!descriptor.path) continue;
    declared.set(descriptor.id, { ...descriptor, order, groups: [] });
  }
  const tabs: PluginSettingsTab[] = [...declared.values()]
    .sort((a, b) => a.order - b.order)
    .map(({ id, label, path, apply, groups: tabGroups }) => ({
      id,
      label,
      ...(path ? { path } : {}),
      ...(apply ? { apply } : {}),
      groups: tabGroups,
    }));
  return fallback.length ? [{ id: "__configuration", label: "Configuration", groups: fallback }, ...tabs] : tabs;
}

// A tab uses the LIVE save model (settings-ux C2, #4489) when it is a plugin-owned page
// (its own UI owns its writes) or a schema tab the manifest marked `apply: live`. A live
// tab never shows Save & apply — its fields apply on change — so no tab renders both.
export function isLiveSettingsTab(tab: Pick<PluginSettingsTab, "path" | "apply">): boolean {
  return Boolean(tab.path) || tab.apply === "live";
}

// Drop-in full-panel wrapper (section + Suspense + ErrorBoundary) so any surface can
// embed a category's settings as a standalone panel — Agent, Knowledge, central Settings.
export function SettingsCategoryPanel(props: {
  category: string;
  title?: string;
  subtitle?: string;
  emptyHint?: string;
  footer?: SettingsFooter;
  lead?: ReactNode;
  leadTitle?: string;
}) {
  return (
    <StagePanel label="settings" className="settings-panel">
      <SettingsCategory {...props} />
    </StagePanel>
  );
}

// One category's settings — the field groups tagged with `category`, rendered with
// their own dirty-tracking, Save-&-apply, and per-group Test buttons. Extracted from
// the old monolithic SettingsSurface so settings can live in their home view (Agent,
// Knowledge, …) instead of one bucket. Each instance owns its own dirty state, so you
// save the settings where they live.

export function SettingsCategory({
  category,
  // Host-defaults view aggregates several categories into ONE panel; when set,
  // `categories` supersedes `category` — the fields across all of them render
  // together under a single Save bar (ADR 0047).
  categories,
  title = "Settings",
  subtitle,
  emptyHint,
  footer,
  // Rendered ABOVE the field groups — for the section that must be seen before
  // the knobs, as the first accordion item (Connections: it is what the signed-out
  // banner deep-links to, and it lived outside the accordion where it read as a
  // separate panel).
  lead,
  leadTitle = "Overview",
  // ADR 0059 — when set, render ONLY this plugin's group (its config folded into the
  // plugin's row in the Plugins surface). Pairs with category="Plugins".
  pluginId,
  // Ordered manifest registry plus a lazy renderer for path-backed plugin-owned
  // tabs (#3180). The settings layer owns shared tab/dirty state; the caller owns
  // the sandbox host so arbitrary plugin React never crosses into this component.
  // The renderer gets an `onRestartPending` helper so a plugin page's
  // restart-pending frame message can join this pane's one restart banner (#4489).
  pluginTabs,
  renderPluginTab,
  // Hosts may override the shared, idle-checked restart control.
  restartAction,
}: {
  category: string;
  categories?: string[];
  title?: string;
  subtitle?: string;
  emptyHint?: string;
  footer?: SettingsFooter;
  lead?: ReactNode;
  leadTitle?: string;
  pluginId?: string;
  pluginTabs?: PluginSettingsTabDescriptor[];
  renderPluginTab?: (tab: PluginSettingsTab, helpers: { onRestartPending: (labels: string[]) => void }) => ReactNode;
  restartAction?: ReactNode;
}) {
  const queryClient = useQueryClient();
  const { data, isFetching } = useSuspenseQuery(settingsSchemaQuery());
  const groups = useMemo(() => {
    // One category, or several aggregated into one panel (the `categories` prop).
    const inScope = (g: SettingsGroup) =>
      categories ? categories.includes(g.category || "Plugins") : (g.category || "Plugins") === category;
    let selected = data.groups.filter(inScope);
    if (pluginId) selected = selected.filter((g) => g.plugin_id === pluginId);  // one plugin's group (ADR 0059)
    return [...selected.filter((g) => g.section === "Model roles"), ...selected.filter((g) => g.section !== "Model roles")];
  }, [data.groups, category, categories, pluginId]);
  const [dirty, setDirty] = useState<Record<string, unknown>>({});
  const dirtyKeys = Object.keys(dirty);
  const hasStarterPrompts = !pluginId && (categories ? categories.includes("Behavior") : category === "Behavior");
  const config = useQuery({ queryKey: ["config"], queryFn: () => api.config(), enabled: hasStarterPrompts });
  const savedStarter: StarterPromptsValue = {
    show: config.data?.config?.chat?.show_starter_prompts ?? true,
    prompts: config.data?.config?.chat?.starter_prompts ?? null,
  };
  const starterValue: StarterPromptsValue = {
    show: "chat.show_starter_prompts" in dirty ? dirty["chat.show_starter_prompts"] as boolean : savedStarter.show,
    prompts: "chat.starter_prompts" in dirty ? dirty["chat.starter_prompts"] as StarterPromptsValue["prompts"] : savedStarter.prompts,
  };
  // Validate even while the accordion has unmounted its editor.
  const starterValid = starterPromptsValid(starterValue.prompts);
  // Only a draft that touches the starter keys depends on /api/config: other Behavior fields
  // save normally while it is loading or has failed.
  const starterDirty = "chat.show_starter_prompts" in dirty || "chat.starter_prompts" in dirty;
  const starterBlocked = starterDirty && (!starterValid || !config.data || config.isError);
  const changeStarter = (value: StarterPromptsValue) => setDirty((previous) => {
    const next = { ...previous };
    for (const [key, valueNow, saved] of [
      ["chat.show_starter_prompts", value.show, savedStarter.show],
      ["chat.starter_prompts", value.prompts, savedStarter.prompts],
    ] as const) {
      if (JSON.stringify(valueNow) === JSON.stringify(saved)) delete next[key];
      else next[key] = valueNow;
    }
    return next;
  });
  // Live-tab edits never enter `dirty` — there's no Save button to clear them — so each
  // field keeps its own optimistic value plus an inline "Saved"/error here (#4489).
  const [liveValues, setLiveValues] = useState<Record<string, unknown>>({});
  const [liveFeedback, setLiveFeedback] = useState<Record<string, { tone: "success" | "error"; text: string }>>({});
  // ONE pending-restart list per pane (settings-ux C2, #4489) — labels, deduped — fed by
  // the restart_required keys of every save AND by plugin pages' restart-pending frame
  // messages. Replaces the per-field "restart" badge as the signal that a restart is due.
  const [restartLabels, setRestartLabels] = useState<string[]>([]);
  useEffect(() => {
    const clear = () => setRestartLabels([]);
    window.addEventListener("protoagent:settings-restarted", clear);
    return () => window.removeEventListener("protoagent:settings-restarted", clear);
  }, []);
  const configureTabs = useMemo(() => pluginSettingsTabs(groups, pluginTabs), [groups, pluginTabs]);
  const [activeSettingsTab, setActiveSettingsTab] = useState("");
  useEffect(() => {
    if (!pluginId || !configureTabs.length) return;
    if (!configureTabs.some((tab) => tab.id === activeSettingsTab)) setActiveSettingsTab(configureTabs[0].id);
  }, [pluginId, configureTabs, activeSettingsTab]);
  const activeConfigureTab =
    configureTabs.find((tab) => tab.id === activeSettingsTab) ?? configureTabs[0];
  const effectiveSettingsTab = activeConfigureTab?.id ?? "";
  // Is the ACTIVE tab live? Only meaningful inside a plugin pane (that's where tabs with a
  // save model exist). When true the pane hides Save & apply and its schema fields save on
  // change — so a live control is never shown beside a Save button (settings-ux C2 §2).
  const activeTabLive = Boolean(pluginId) && !!activeConfigureTab && isLiveSettingsTab(activeConfigureTab);
  const configureTabListRef = useRef<HTMLDivElement>(null);
  const configureTabPanelId = `${useId()}-plugin-settings-panel`;
  useEffect(() => {
    if (!pluginId || configureTabs.length <= 1) return;
    const buttons = configureTabListRef.current?.querySelectorAll<HTMLButtonElement>('[role="tab"]') ?? [];
    buttons.forEach((button, index) => {
      const tab = configureTabs[index];
      if (!tab) return;
      button.id = `${configureTabPanelId}-tab-${tab.id}`;
      button.setAttribute("aria-controls", configureTabPanelId);
      button.tabIndex = tab.id === effectiveSettingsTab ? 0 : -1;
    });
  }, [pluginId, configureTabs, effectiveSettingsTab, configureTabPanelId]);
  const onConfigureTabKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (!pluginId || configureTabs.length <= 1) return;
    const target = event.target as HTMLElement;
    if (target.getAttribute("role") !== "tab") return;
    const buttons = [...(configureTabListRef.current?.querySelectorAll<HTMLButtonElement>('[role="tab"]') ?? [])]
      .filter((button) => !button.disabled);
    const current = buttons.indexOf(target as HTMLButtonElement);
    if (current < 0) return;
    let next = current;
    if (event.key === "ArrowRight") next = (current + 1) % buttons.length;
    else if (event.key === "ArrowLeft") next = (current - 1 + buttons.length) % buttons.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = buttons.length - 1;
    else return;
    event.preventDefault();
    const button = buttons[next];
    const tab = configureTabs.find((item) => `${configureTabPanelId}-tab-${item.id}` === button.id);
    if (tab) setActiveSettingsTab(tab.id);
    button.focus();
  };
  const visiblePluginGroups = pluginId
    ? activeConfigureTab?.path
      ? []
      : activeConfigureTab?.groups ?? groups
    : groups;
  // Action feedback is a TOAST, not an inline line — transient success/error belongs in the
  // global toaster (the in-progress state is already on each button's pending spinner).
  const toast = useToast();

  // #963 — conditional field visibility. The live value of every in-scope field
  // (the dirty edit if any, else the saved value), so a `depends_on` predicate is
  // reactive to what's on the form right now, not just what was last saved.
  const currentValues = useMemo(() => {
    const m = new Map<string, unknown>();
    for (const g of groups) for (const f of g.fields) m.set(f.key, f.key in dirty ? dirty[f.key] : f.value);
    return m;
  }, [groups, dirty]);
  const roleFields = data.groups.flatMap((group) => group.fields).filter((field) => field.type === "model_chain");
  const currentChain = (field: SettingsField, seen = new Set<string>()): string[] => {
    if (seen.has(field.key)) return [];
    seen.add(field.key);
    const own = settingListItems(field.key in dirty ? dirty[field.key] : field.value).filter((id) => id.trim());
    if (field.key === "model.name") {
      return field.key in dirty ? own : foldLegacyFallbacks(own, field.legacy_fallbacks);
    }
    if (own.length) return own;
    const parent = roleFields.find((candidate) => candidate.role === field.inherits);
    return parent ? currentChain(parent, seen) : [];
  };
  const parentChain = (field: SettingsField) => {
    const parent = roleFields.find((candidate) => candidate.role === field.inherits);
    return parent ? currentChain(parent) : [];
  };

  const isVisible = (field: SettingsField): boolean => fieldVisible(field, (k) => currentValues.get(k));


  // Active agent runtime (ADR 0033) — for the banner when this category
  // carries the selector. Keyed on the field, not the category: agent_runtime now lives in
  // the Model section (ADR 0033 D1 amended), so the "running on X — the model settings below
  // power protoAgent's own calls" banner finally sits above the model fields it names.
  // Reflects the pending (dirty) choice live.
  const runtimeField = groups.flatMap((g) => g.fields).find((f) => f.key === "agent_runtime");
  const activeRuntime = runtimeField
    ? String((dirty["agent_runtime"] ?? runtimeField.value) ?? "native")
    : null;
  const acpAgent = activeRuntime && activeRuntime.startsWith("acp:") ? activeRuntime.slice(4) : null;

  // Resolve a saved field KEY to its human label for the restart banner; the frame
  // channel (#4489) already posts labels, so both sources read as labels in the list.
  const labelForKey = useCallback(
    (key: string) => groups.flatMap((g) => g.fields).find((f) => f.key === key)?.label ?? key,
    [groups],
  );
  const addRestartLabels = useCallback((labels: string[]) => {
    setRestartLabels((prev) => {
      const next = [...prev];
      for (const raw of labels) {
        const label = String(raw).trim();
        if (label && !next.includes(label)) next.push(label);
      }
      return next;
    });
  }, []);

  // Which layer a Save lands in (ADR 0047). On the HOST console a host-scoped field sets the
  // box default (host layer) while an agent-scoped field is the host agent's own (agent leaf)
  // — so split the write by scope. On a fleet member everything overrides into that agent's leaf.
  const onHost = isHostConsole();
  const save = useMutation({
    mutationFn: async () => {
      if (starterBlocked) {
        throw new Error("Load starter prompts and complete every row before saving.");
      }
      const updates = { ...dirty };
      if ("chat.starter_prompts" in updates) {
        updates["chat.starter_prompts"] = cleanStarterPrompts(starterValue.prompts);
      }
      const main = roleFields.find((field) => field.key === "model.name");
      if (main?.legacy_fallbacks?.length && groups.some((group) => group.fields.includes(main)) && !(main.key in updates)) {
        updates[main.key] = currentChain(main);
      }
      if (!onHost) return { ...(await api.saveSettings(updates, "agent")), sent: updates };
      const scopeOf = (k: string) =>
        groups.flatMap((g) => g.fields).find((f) => f.key === k)?.scope ?? "agent";
      const hostU: Record<string, unknown> = {};
      const agentU: Record<string, unknown> = {};
      for (const [k, v] of Object.entries(updates)) (scopeOf(k) === "host" ? hostU : agentU)[k] = v;
      const rs = await Promise.all([
        ...(Object.keys(hostU).length ? [api.saveSettings(hostU, "host")] : []),
        ...(Object.keys(agentU).length ? [api.saveSettings(agentU, "agent")] : []),
      ]);
      return {
        ok: rs.every((r) => r.ok),
        messages: rs.flatMap((r) => r.messages),
        restart_required: rs.flatMap((r) => r.restart_required),
        sent: updates,
      };
    },
    onSuccess: async (r) => {
      if (!r.ok) { toast({ tone: "error", title: "Save failed", message: r.messages.join(" · ") }); return; }
      // Restart-only changes are collected in the pane's one banner.
      if (r.restart_required.length) addRestartLabels(r.restart_required.map(labelForKey));
      const refreshes = [
        queryClient.invalidateQueries({ queryKey: queryKeys.settings }),
        queryClient.invalidateQueries({ queryKey: queryKeys.runtime }),
        queryClient.invalidateQueries({ queryKey: queryKeys.secretsStatus }),
      ];
      if (hasStarterPrompts) {
        // Patch the cached config with what was just saved, so the editor shows the saved
        // prompts even if the refetch below fails. invalidateQueries never rejects by default
        // — a failed refetch must not turn a successful save into "Save failed".
        const sentStarter = Object.entries(r.sent).filter(
          ([k]) => k === "chat.show_starter_prompts" || k === "chat.starter_prompts",
        );
        if (sentStarter.length) {
          queryClient.setQueryData<ConfigPayload>(["config"], (old) => old && {
            ...old,
            config: {
              ...old.config,
              chat: { ...old.config.chat, ...Object.fromEntries(sentStarter.map(([k, v]) => [k.slice("chat.".length), v])) },
            },
          });
        }
        // Keep the pending state until the refreshed config has been read.
        await Promise.all([...refreshes, queryClient.invalidateQueries({ queryKey: ["config"] })]);
      }
      toast({ tone: "success", title: "Settings saved", message: r.messages.join(" · ") || "Applied." });
      setDirty({});
    },
    onError: (e) => toast({ tone: "error", title: "Save failed", message: errMsg(e) }),
  });

  // Free-form controls commit on blur; discrete choices commit immediately.
  // Serialize writes across the pane and suppress feedback for obsolete edits.
  const liveDrafts = useRef<Record<string, { value: unknown; revision: number }>>({});
  const liveRevisions = useRef<Record<string, number>>({});
  const liveWrites = useRef<Promise<void>>(Promise.resolve());
  const commitLive = (field: SettingsField) => {
    const draft = liveDrafts.current[field.key];
    if (!draft) return;
    delete liveDrafts.current[field.key];
    // Blank secrets keep the existing value; empty numbers are unfinished edits.
    if ((field.type === "secret" && !draft.value) ||
        (field.type === "number" && (draft.value === null || !Number.isFinite(draft.value)))) return;
    liveWrites.current = liveWrites.current.then(async () => {
      if (liveRevisions.current[field.key] !== draft.revision) return;
      let feedback: { tone: "success" | "error"; text: string };
      try {
        const r = await api.saveSettings(
          { [field.key]: draft.value }, onHost && field.scope === "host" ? "host" : "agent",
        );
        if (r.ok) {
          addRestartLabels(r.restart_required.map(labelForKey));
          feedback = { tone: "success", text: "Saved" };
          void queryClient.invalidateQueries({ queryKey: queryKeys.settings });
          void queryClient.invalidateQueries({ queryKey: queryKeys.runtime });
        } else {
          feedback = { tone: "error", text: `Nothing changed. ${r.messages.join(" · ")}`.trim() };
        }
      } catch (e) {
        feedback = { tone: "error", text: `Nothing changed. ${errMsg(e)}` };
      }
      if (liveRevisions.current[field.key] === draft.revision) {
        setLiveFeedback((f) => ({ ...f, [field.key]: feedback }));
      }
    });
  };
  const onLiveChange = (field: SettingsField, value: unknown) => {
    const revision = (liveRevisions.current[field.key] ?? 0) + 1;
    liveRevisions.current[field.key] = revision;
    liveDrafts.current[field.key] = { value, revision };
    setLiveValues((m) => ({ ...m, [field.key]: value }));
    setLiveFeedback((f) => { const next = { ...f }; delete next[field.key]; return next; });
    if (field.type === "bool" || field.type === "select") commitLive(field);
  };

  // Preserve the pre-save warning on core categories too. Discard removes draft
  // labels while successful saves and frame messages remain collected.
  const pendingRestartLabels = [...new Set([
    ...restartLabels,
    ...groups.flatMap((g) => g.fields)
      .filter((f) => f.restart && f.key in dirty)
      .map((f) => f.label),
  ])];

  // ADR 0047 reset-to-inherited — pop one (or more) overridden keys from the agent
  // leaf so each falls back to the Host/App layer. Invalidate the schema on success
  // so the badges + values re-resolve to the inherited source (consistent with save).
  const reset = useMutation({
    mutationFn: (keys: string[]) => api.resetSettings(keys),
    onSuccess: (r, keys) => {
      if (!r.ok) { toast({ tone: "error", title: "Reset failed", message: r.messages.join(" · ") }); return; }
      toast({ tone: "success", title: "Reset to inherited", message: r.messages.join(" · ") || "Back to the inherited value." });
      // Drop any pending edit on the reset keys — the inherited value is now authoritative.
      setDirty((d) => { const next = { ...d }; for (const k of keys) delete next[k]; return next; });
      void queryClient.invalidateQueries({ queryKey: queryKeys.settings });
      void queryClient.invalidateQueries({ queryKey: queryKeys.runtime });
    },
    onError: (e) => toast({ tone: "error", title: "Reset failed", message: errMsg(e) }),
  });

  // The single-gateway probe that lived here — "Get models" against the form's
  // api_base/key, and its Test connection (#1386, #2518) — is gone with the fields it
  // read. Those fields are no longer rendered (ADR 0106: Connections owns endpoints and
  // keys), so there is no form gateway to probe, and with several connections neither
  // button had an unambiguous subject. Both now live on the connection row, where the
  // probe targets one connection and the result belongs to it.

  // Generic per-group "Test connection" (ADR 0029).
  const [testingSection, setTestingSection] = useState<string | null>(null);
  const groupFields = (group: SettingsGroup): Record<string, unknown> => {
    const out: Record<string, unknown> = {};
    // `test: true` is plugin-level. Tab metadata may split one authored group into
    // several wire groups, but the endpoint must still receive the whole current
    // plugin section (including dirty values on inactive tabs) exactly once.
    const fieldGroups = group.plugin_id ? groups.filter((candidate) => candidate.plugin_id === group.plugin_id) : [group];
    for (const f of fieldGroups.flatMap((candidate) => candidate.fields)) {
      const short = f.key.split(".").pop() as string;
      if (f.key in dirty) out[short] = dirty[f.key];
      else if (f.type !== "secret") out[short] = f.value;
    }
    return out;
  };
  const testGroup = useMutation({
    mutationFn: (vars: { endpoint: string; fields: Record<string, unknown> }) => api.testConfig(vars.endpoint, vars.fields),
    onSuccess: (r) =>
      r.ok
        ? toast({ tone: "success", title: "Connection OK", message: r.identity || "Connected." })
        : toast({ tone: "error", title: "Connection failed", message: r.error || "no response" }),
    onError: (e) => toast({ tone: "error", title: "Connection test failed", message: errMsg(e) }),
    onSettled: () => setTestingSection(null),
  });

  const discard = () => setDirty({});

  // The fields + Test/Connect for one group — rendered inside an AccordionItem in the
  // full Settings view, or flat (no accordion) when folded into a plugin's row (ADR 0059).
  const subagentField = data.groups.flatMap((g) => g.fields).find((f) => f.key === "subagents");
  const renderRoleRow = (field: SettingsField, dot?: ReactNode, status?: ReactNode, inheritanceDetail?: string) => (
    <SettingRow key={field.key} field={{ ...field, description: roleDescription(field) }}
      dot={dot} status={status} inheritanceDetail={inheritanceDetail}
      parentChain={parentChain(field)} legacyFallbacks={field.key in dirty ? [] : field.legacy_fallbacks}
      value={field.key in dirty ? dirty[field.key] : field.value} dirty={field.key in dirty}
      onHost={onHost} onReset={() => reset.mutate([field.key])} resetting={reset.isPending}
      onChange={(v) => setDirty((d) => ({ ...d, [field.key]: v }))} />
  );
  const renderGroupBody = (group: SettingsGroup, live = false) => (
    <>
      {group.section === "Model roles" ? <ModelRolesGroup fields={group.fields.filter(isVisible)}
        valueOf={(field) => field.key in dirty ? dirty[field.key] : field.value} renderRow={renderRoleRow}
        overrides={(dirty.subagents ?? subagentField?.value ?? {}) as Record<string, Record<string, unknown>>}
        canEditSubagents={!!subagentField && isVisible(subagentField)}
        auxChain={roleFields.find((f) => f.role === "aux") ? currentChain(roleFields.find((f) => f.role === "aux")!) : []}
        onOverridesChange={(v) => setDirty((d) => ({ ...d, subagents: v }))} /> : group.fields.filter(isVisible).map((field) => (
        <SettingRow
          key={field.key}
          field={field}
          parentChain={parentChain(field)}
          legacyFallbacks={field.key in dirty ? [] : field.legacy_fallbacks}
          live={live}
          dirty={!live && field.key in dirty}
          value={live
            ? (field.key in liveValues ? liveValues[field.key] : field.value)
            : (field.key in dirty ? dirty[field.key] : field.value)}
          showInheritance
          onHost={onHost}
          onChange={(v) => (live ? onLiveChange(field, v) : setDirty((d) => ({ ...d, [field.key]: v })))}
          onReset={() => reset.mutate([field.key])}
          resetting={reset.isPending}
          feedback={live ? liveFeedback[field.key] : undefined}
          onCommit={live ? () => commitLive(field) : undefined}
        />
      ))}
      {/* Generic, data-driven group actions (ADR 0059) — a Test button from the
          manifest's `test: true` and a setup-guide link from `guide_url`. No
          per-plugin frontend. */}
      {group.test || group.guide_url ? (
        <div className="settings-group-actions">
          {group.test ? (
            <TestConnectionButton
              onClick={() => { setTestingSection(group.section); testGroup.mutate({ endpoint: group.test!.endpoint, fields: groupFields(group) }); }}
              pending={testGroup.isPending && testingSection === group.section}
              disabled={save.isPending}
            />
          ) : null}
          {group.guide_url ? <HelpLink href={group.guide_url}>Setup guide</HelpLink> : null}
        </div>
      ) : null}
    </>
  );

  return (
    <>
      {(!pluginId || groups.length > 0) ? <PanelHeader
        title={title}
        kicker={subtitle}
        actions={
          <>
            <span role="status" className="settings-save-state">
              {/* Preserve pending edits from other tabs when switching to a live tab. */}
              {dirtyKeys.length
                ? `${dirtyKeys.length} unsaved change${dirtyKeys.length === 1 ? "" : "s"}`
                : activeTabLive ? "Changes apply as you edit" : "All changes saved"}
            </span>
            {/* Live tabs own their writes and show no Save/Discard buttons. */}
            {!activeTabLive ? (
              <>
                {/* "Get models" and "Test connection" lived here when there was exactly ONE
                    gateway to probe — the form's api_base/key (#1386). With a registry of
                    connections (ADR 0106) neither has an answer: "test WHICH connection?"
                    Both moved onto the connection rows in Settings ▸ Model ▸ Connections,
                    where the question is unambiguous and the result belongs to a row. */}
                {/* Pilot of the protoLabs design system (ADR 0037 D7) — the real @protolabsai/ui Button. */}
                <Button type="button" onClick={discard} disabled={save.isPending || !dirtyKeys.length}>
                  <RotateCcw size={15} /> Discard
                </Button>
                <Button variant="primary" type="button" onClick={() => save.mutate()} disabled={save.isPending || !dirtyKeys.length || starterBlocked}>
                  <Save size={16} /> Save &amp; apply
                </Button>
              </>
            ) : null}
          </>
        }
      /> : null}
      <div className="stage-body">
        {acpAgent ? (
          <Alert status="info" className="settings-banner">
            Running on <strong>{acpAgent}</strong> (ACP) — a <strong>deprecated</strong> runtime
            mode: ACP is supported for delegates only now. This legacy config keeps working, but
            new selection is gone — switch to a native brain (gateway or a Claude/ChatGPT
            subscription) below. The model settings power protoAgent's own calls either way.
          </Alert>
        ) : null}
        {pendingRestartLabels.length ? (
          <Alert status="warning" className="settings-banner settings-restart-banner" data-testid="settings-restart-banner">
            <div className="settings-restart-body">
              <strong>
                {pendingRestartLabels.length} change{pendingRestartLabels.length === 1 ? "" : "s"}{" "}
                take{pendingRestartLabels.length === 1 ? "s" : ""} effect after a restart
              </strong>
              <span className="settings-restart-items">{pendingRestartLabels.join(", ")}</span>
              {/* Never offer to restart with unsaved changes still in this pane. */}
              <span className="settings-restart-action">
                {restartAction ?? (dirtyKeys.length
                  ? "Save or discard your changes before restarting."
                  : <RestartNow labels={restartLabels} />)}
              </span>
            </div>
          </Alert>
        ) : null}
        {/* While a background refetch is in flight (the #1643 fresh-install hydration
            re-pulls the schema), an empty group set is "still loading", not "nothing
            here" — don't flash the misleading empty hint. */}
        {pluginId && configureTabs.length > 1 ? (
          <div ref={configureTabListRef} onKeyDown={onConfigureTabKeyDown}>
            <Tabs
              responsive
              ariaLabel={`${title} sections`}
              items={configureTabs.map((tab) => ({ id: tab.id, label: tab.label }))}
              active={effectiveSettingsTab}
              onSelect={setActiveSettingsTab}
            />
          </div>
        ) : null}
        {!groups.length && !configureTabs.length && !footer && !lead && !hasStarterPrompts ? (
          <p className="muted">{isFetching ? "Loading settings…" : emptyHint || "Nothing to configure here."}</p>
        ) : null}

        {/* Each field group is a collapsible accordion (DS 0.29) so a dense category
            (the Workspace home's panels run long) can be tidied to the few sections
            you're editing. Collapsed by default — the operator expands groups as
            needed. A dirty-count badge rides the title so a collapsed group still
            announces it has unsaved edits. */}
        {/* Folded into a plugin's row (ADR 0059): render the single group's fields
            FLAT — the row's Configure toggle is the disclosure, so a nested accordion
            would be a second click. The full Settings view keeps the collapsible groups. */}
        {pluginId && activeConfigureTab?.path ? (
          <div
            className="settings-groups plugin-configure-view"
            role={configureTabs.length > 1 ? "tabpanel" : undefined}
            id={configureTabs.length > 1 ? configureTabPanelId : undefined}
            aria-labelledby={configureTabs.length > 1 ? `${configureTabPanelId}-tab-${effectiveSettingsTab}` : undefined}
          >
            {renderPluginTab?.(activeConfigureTab, { onRestartPending: addRestartLabels })}
          </div>
        ) : pluginId ? (
          <div
            className="settings-groups"
            role={configureTabs.length > 1 ? "tabpanel" : undefined}
            id={configureTabs.length > 1 ? configureTabPanelId : undefined}
            aria-labelledby={configureTabs.length > 1 ? `${configureTabPanelId}-tab-${effectiveSettingsTab}` : undefined}
          >
            {visiblePluginGroups.map((group) => (
              <div className="settings-flat-group" key={`${group.section}:${group.settings_tab?.id || "configuration"}`}>{renderGroupBody(group, activeTabLive)}</div>
            ))}
          </div>
        ) : (
          <Accordion className="settings-groups">
            {lead ? (
              <AccordionItem defaultOpen title={<span className="settings-group-head">{leadTitle}</span>}>
                {lead}
              </AccordionItem>
            ) : null}
            {hasStarterPrompts ? (
              <AccordionItem defaultOpen title={<span className="settings-group-head">Starter prompts
                {dirtyKeys.filter((key) => key === "chat.show_starter_prompts" || key === "chat.starter_prompts").length
                  ? <Badge status="warning">Unsaved</Badge> : null}
              </span>}>
                {config.isError ? <Alert status="error">Could not load starter prompts. <Button onClick={() => void config.refetch()}>Retry</Button></Alert> : null}
                {!config.data ? (config.isError ? null : <p className="muted">Loading…</p>)
                    : <fieldset disabled={save.isPending} style={{ border: 0, padding: 0, margin: 0, minWidth: 0 }}>
                      <StarterPromptsEditor mode="controlled" value={starterValue} onChange={changeStarter} />
                    </fieldset>}
              </AccordionItem>
            ) : null}
            {groups.map((group, i) => {
              const groupDirty = group.fields.filter(isVisible).reduce((n, f) => n + (f.key in dirty ? 1 : 0), 0);
              return (
                <AccordionItem
                  key={group.section}
                  // Open the first group by default so a panel never lands fully collapsed
                  // (the operator sees content immediately; the rest expand on demand).
                  defaultOpen={group.section === "Model roles" || (!lead && i === 0)}
                  title={
                    <span className="settings-group-head">
                      {group.section}
                      {groupDirty ? <Badge status="warning">{groupDirty} unsaved</Badge> : null}
                    </span>
                  }
                >
                  {renderGroupBody(group)}
                </AccordionItem>
              );
            })}
          </Accordion>
        )}
        {/* A render-function footer (ADR 0080 Test connection, #4702) gets the current form
            values so it can probe what's typed but unsaved; a plain node renders as-is. */}
        {typeof footer === "function" ? footer({
          dirty,
          values: Object.fromEntries(currentValues),
          setValue: (key, value) => setDirty((d) => ({ ...d, [key]: value })),
        }) : footer}
      </div>
    </>
  );
}

// Where a field's value comes from (ADR 0047 `source` + `scope`), told only when it says
// something (#5812). An unset field with an empty built-in value gets no badge: its input
// is empty and its placeholder says what blank means.
//   member, source=="host"                  → "From this computer"
//   member, source=="agent" && scope=="host" → "Set for this agent" + what this computer uses + reset
//   host,   scope=="host" (set)              → "Every agent on this computer" (+ who sets their own)
//   host,   scope=="host" && source=="agent" → the host agent's own value shadows the box's (#1459)
//   source=="default" with a real value      → "Built-in"
export type FieldOrigin = {
  label: string;
  status: "neutral" | "info" | "warning";
  overridden: boolean;
  note?: string;
};

export function isEmptySetting(field: SettingsField, value: unknown = field.value): boolean {
  if (field.type === "secret") return !field.is_set;
  if (value === undefined || value === null || value === "" || value === false) return true;
  if (Array.isArray(value)) return value.length === 0;
  if (typeof value === "object") return Object.keys(value as object).length === 0;
  return false;
}

// Role-specific guidance the console keeps beside the schema's plain role description:
// the main chain's fallback rule and the image role's vision requirement.
const ROLE_NOTES: Partial<Record<string, string>> = {
  main: "Fallbacks are tried in order when a model is rate-limited, out of quota or down. A bad request is never retried.",
  image_describe: "Needs a model that can read images.",
};

function roleDescription(field: SettingsField): string {
  const note = field.role ? ROLE_NOTES[field.role] : undefined;
  return [field.description, note].filter(Boolean).join(" ");
}

function describeValue(value: unknown): string {
  const text = Array.isArray(value)
    ? value.map((v) => String(v)).join(", ")
    : typeof value === "boolean"
      ? value ? "on" : "off"
      : typeof value === "object" && value !== null
        ? JSON.stringify(value)
        : String(value);
  return text.length > 60 ? `${text.slice(0, 57)}...` : text;
}

function setByAgentsNote(names: readonly string[] | undefined): string | undefined {
  if (!names?.length) return undefined;
  const shown = names.slice(0, 3).join(", ");
  const more = names.length > 3 ? ` and ${names.length - 3} more` : "";
  return names.length === 1 ? `1 agent sets its own: ${shown}.` : `${names.length} agents set their own: ${shown}${more}.`;
}

export function fieldOrigin(field: SettingsField, onHost: boolean): FieldOrigin | null {
  if (field.source === "approval_baseline")
    return {
      label: "Console approval baseline",
      status: "warning",
      overridden: false,
      note: "The config file changed outside the console. Shell approval kept the stricter setting.",
    };
  const builtIn = field.source === "default" && !isEmptySetting(field) ? { label: "Built-in", status: "neutral" as const, overridden: false } : null;
  if (onHost) {
    if (field.scope !== "host") return builtIn;
    if (field.source === "agent")
      return {
        label: "Set for this agent only",
        status: "warning",
        overridden: true,
        note: "This agent sets its own value, so this computer's value isn't used here.",
      };
    if (isEmptySetting(field)) return null;
    return { label: "Every agent on this computer", status: "info", overridden: false, note: setByAgentsNote(field.set_by_agents) };
  }
  if (field.source === "host") return isEmptySetting(field) ? null : { label: "From this computer", status: "neutral", overridden: false };
  if (field.source === "agent" && field.scope === "host") {
    const machine = field.host_value;
    const note =
      machine === undefined || isEmptySetting(field, machine)
        ? "This computer doesn't set this."
        : `This computer uses ${describeValue(machine)}.`;
    return { label: "Set for this agent", status: "warning", overridden: true, note };
  }
  if (field.source === "default") return builtIn;
  return null; // source=="agent" && scope=="agent" — just this agent's setting.
}

function SettingRow({
  dot, status, inheritanceDetail,
  parentChain,
  legacyFallbacks,
  field,
  value,
  dirty,
  onChange,
  showInheritance = true,
  onHost = false,
  onReset,
  resetting = false,
  // Live save model (settings-ux C2, #4489): the field saved on change rather than into
  // the shared dirty state, so it shows its own inline feedback and no dirty highlight.
  live = false,
  feedback,
  onCommit,
}: {
  field: SettingsField;
  dot?: ReactNode;
  status?: ReactNode;
  inheritanceDetail?: string;
  value: unknown;
  parentChain?: string[];
  legacyFallbacks?: readonly string[];
  dirty: boolean;
  onChange: (value: unknown) => void;
  onCommit?: () => void;
  showInheritance?: boolean;
  onHost?: boolean;
  onReset?: () => void;
  resetting?: boolean;
  live?: boolean;
  feedback?: { tone: "success" | "error"; text: string };
}) {
  const inherit = showInheritance ? fieldOrigin(field, onHost) : null;
  return (
    <div className={`setting-row${dirty ? " dirty" : ""}`} data-key={field.key}>
      <div className="setting-meta">
        <label className="setting-label" htmlFor={`set-${field.key}`}>
          {field.label} {dot}
          {/* A configured secret never echoes its value, so without a glanceable
              indicator a saved key looks identical to an empty one ("did it save?").
              Mirror the Delegates panel's "secret set" pill. */}
          {field.type === "secret" && field.is_set ? <Badge status="success">set</Badge> : null}
          {/* The per-field "restart" badge is gone (settings-ux C2, #4489): a restart-only
              change is COLLECTED in the one pending-restart banner after it saves, so the
              badge is never the only signal. */}
        </label>
        {field.info ? <InfoButton label={field.label}>{field.info}</InfoButton> : null}
        {status}
        {field.description ? <p className="setting-desc">{field.description}</p> : null}
        {inherit ? (
          <p className="setting-inheritance">
            <Badge status={inherit.status}>{inherit.label}</Badge>
            {inherit.note ? <span className="setting-origin-note">{inherit.note}</span> : null}
            {inherit.overridden && onReset ? (
              <Button variant="ghost" size="sm" type="button" onClick={onReset} loading={resetting}>
                {resetting ? null : <RotateCcw size={13} />}
                Use this computer's value
              </Button>
            ) : null}
          </p>
        ) : null}
        {/* Editing a still-inherited box-shared field in the Workspace view writes a
            per-agent leaf override (not the box default) — make that effect explicit. */}
        {showInheritance && !onHost && dirty && field.scope === "host" && field.source !== "agent" ? (
          <p className="setting-override-note">Saving sets this for this agent only.</p>
        ) : null}
      </div>
      <div className="setting-control" onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) onCommit?.();
      }}>
        <SettingInput field={field} value={value} onChange={onChange} parentChain={parentChain} legacyFallbacks={legacyFallbacks} inheritanceDetail={inheritanceDetail} />
        {live && feedback ? (
          <span className={`setting-live-status setting-live-status--${feedback.tone}`} role="status">
            {feedback.text}
          </span>
        ) : null}
      </div>
    </div>
  );
}

// A free-form string list (repos, allowed dirs, …) edited as ONE text field. Items are
// separated by a comma OR a newline — both work, so you can paste "a, b, c" or one per
// line. It keeps its own raw text while focused so a separator isn't eaten mid-type (the
// old controlled `value={list.join(...)}` re-derived the text every keystroke, dropping
// the trailing separator via filter(Boolean) — which made adding a 2nd item impossible).
// Parsed → a clean string[] on every change; re-syncs from `value` on an external change
// (discard / reset / load).
// Split a string-list text field into clean items: comma OR newline separated, trimmed,
// empties dropped — so "a, b", "a\nb", and "a , , b\n" all yield ["a","b"]. A quoted empty
// token — `""` — survives as the empty string: some lists use "" as a sentinel (e.g.
// knowledge.inject_namespaces, where "" means the un-namespaced rows), and blank-between-
// separators must still be droppable noise, so the sentinel needs an explicit spelling.
export function parseStringList(text: string): string[] {
  return text
    .split(/[,\n]/)
    .map((s) => s.trim())
    .filter(Boolean)
    .map((s) => (s === '""' || s === "''" ? "" : s));
}

// The inverse: render items for the text field, spelling the empty-string entry as `""`
// so it survives the round-trip (join would otherwise emit a bare separator that the
// parse drops).
export function formatStringList(items: string[]): string {
  return items.map((s) => (s === "" ? '""' : s)).join(", ");
}

// A model-role field (ADR 0133) accepts a scalar OR a list, so an existing single-model
// config arrives as a plain string (e.g. model.name: "protolabs/reasoning"). Coerce that to a
// one-item chain so the options-backed string_list editor renders the configured model rather
// than a blank row; a blank/whitespace scalar stays an empty chain. A true list keeps only its
// string entries, exactly as the editor did before model roles became list-capable.
export function settingListItems(value: unknown): string[] {
  if (Array.isArray(value)) return value.filter((v): v is string => typeof v === "string");
  return typeof value === "string" && value.trim() !== "" ? [value] : [];
}

// Swap an item with its neighbor (the ordered-list up/down buttons, #1957). Out-of-range
// moves return the list unchanged, so the boundary buttons can no-op safely.
export function moveListItem<T>(items: T[], index: number, delta: number): T[] {
  const target = index + delta;
  if (index < 0 || index >= items.length || target < 0 || target >= items.length) return items;
  const next = items.slice();
  const [moved] = next.splice(index, 1);
  next.splice(target, 0, moved);
  return next;
}

function StringListInput({ id, value, onChange }: { id: string; value: unknown; onChange: (v: unknown) => void }) {
  const items = Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
  const [text, setText] = useState(formatStringList(items));
  const lastParsed = useRef(items);
  useEffect(() => {
    // Adopt the parent value only when it changed to something we didn't just emit
    // (e.g. Discard reverted it) — otherwise leave the user's in-progress text alone.
    if (JSON.stringify(items) !== JSON.stringify(lastParsed.current)) {
      setText(formatStringList(items));
      lastParsed.current = items;
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value]);
  return (
    <Textarea
      id={id}
      className="setting-input setting-textarea"
      rows={2}
      value={text}
      placeholder={'comma-separated (e.g. owner/repo, owner/repo2 — "" for an empty entry)'}
      onChange={(e) => {
        setText(e.target.value);
        const parsed = parseStringList(e.target.value);
        lastParsed.current = parsed;
        onChange(parsed);
      }}
    />
  );
}

export function SettingInput({ field, value, onChange, parentChain, inheritanceDetail, legacyFallbacks = field.legacy_fallbacks }: { field: SettingsField; value: unknown; onChange: (value: unknown) => void; parentChain?: string[]; legacyFallbacks?: readonly string[]; inheritanceDetail?: string }) {
  const id = `set-${field.key}`;

  // A model role (ADR 0133) renders the one chain control — ordered Combobox rows with
  // ↑ ↓ ✕, "+ Add fallback", and (for a blank inheriting role) the "Inherits <parent>"
  // toggletip, resolved against the current panel edits.
  if (field.type === "model_chain") {
    return <ModelChainInput field={field} value={value} onChange={onChange} parentChain={parentChain} legacyFallbacks={legacyFallbacks} inheritanceDetail={inheritanceDetail} />;
  }

  if (field.type === "bool") {
    return (
      <Switch
        id={id}
        checked={Boolean(value)}
        onCheckedChange={onChange}
        label={value ? "on" : "off"}
      />
    );
  }
  if (field.type === "number") {
    return (
      <Input
        id={id}
        className="setting-input"
        type="number"
        value={value === undefined || value === null ? "" : String(value)}
        min={field.minimum}
        max={field.maximum}
        onChange={(e) => onChange(e.target.value === "" ? null : Number(e.target.value))}
      />
    );
  }
  if (field.type === "select" && field.options.length) {
    return (
      <DropdownSelect
        id={id}
        className="setting-input"
        value={String(value ?? "")}
        onValueChange={(v) => onChange(v)}
        options={field.options.map((opt) => ({ value: opt, label: field.option_labels?.[opt] ?? opt }))}
      />
    );
  }
  // A string_list backed by gateway options (e.g. routing.fallback_models)
  // renders as a list of datalist comboboxes — one per value plus a trailing
  // blank row to add — so you pick models from the gateway (or type any alias),
  // ordered. Clearing a row removes it. (model_chain is handled above.)
  if (field.type === "string_list" && field.options.length) {
    // A scalar lead (model.name: "…") coerces to a one-item chain so the role renders its
    // configured model rather than a blank row (ADR 0133); see settingListItems.
    const items = settingListItems(value);
    const update = (i: number, v: string) => {
      const next = items.slice();
      if (v) next[i] = v;
      else next.splice(i, 1);
      onChange(next);
    };
    // A column of DS Comboboxes — one per value plus a trailing blank-to-add row;
    // each carries its own suggestion list (the gateway models), and clearing a row
    // removes it. Type any alias OR pick a suggestion. Filled rows get up/down
    // buttons (#1957) — these lists are ORDERED (favorites rank the /model picker;
    // fallbacks are retried in order), so reordering must not require retyping.
    return (
      <div id={id} className="setting-list" style={{ display: "flex", flexDirection: "column", gap: "0.35rem" }}>
        {[...items, ""].map((item, i) => (
          <div key={i} className="setting-list-row" style={{ display: "flex", gap: "0.35rem", alignItems: "center" }}>
            <div style={{ flex: 1 }}>
              <Combobox
                className="setting-input"
                options={field.options}
                value={item}
                placeholder={i === items.length ? "add a model…" : ""}
                onValueChange={(v) => update(i, v)}
              />
            </div>
            {i < items.length && items.length > 1 ? (
              <>
                <Button variant="ghost" size="sm" type="button" aria-label={`Move ${item} up`} disabled={i === 0} onClick={() => onChange(moveListItem(items, i, -1))}>
                  <ChevronUp size={14} />
                </Button>
                <Button variant="ghost" size="sm" type="button" aria-label={`Move ${item} down`} disabled={i === items.length - 1} onClick={() => onChange(moveListItem(items, i, 1))}>
                  <ChevronDown size={14} />
                </Button>
              </>
            ) : null}
          </div>
        ))}
      </div>
    );
  }
  if (field.type === "string_list") {
    return <StringListInput id={id} value={value} onChange={onChange} />;
  }
  if (field.type === "text") {
    // A scalar multiline string (#964) — a system prompt, template, or blurb. Renders
    // a textarea but casts/saves exactly like `string` (one value, no list semantics).
    return (
      <Textarea
        id={id}
        className="setting-input setting-textarea"
        rows={4}
        placeholder={field.placeholder || undefined}
        value={typeof value === "string" ? value : value === undefined || value === null ? "" : String(value)}
        onChange={(e) => onChange(e.target.value)}
      />
    );
  }
  if (field.type === "path" && field.multiple) {
    // Several paths (`multiple: true`, e.g. a plugin's data folders): one row per path,
    // each with its own Browse…, saved as ONE "\n"-joined string like the single box.
    return (
      <PathListPicker
        id={id}
        label={field.label}
        kind={field.path_kind === "file" ? "file" : "dir"}
        value={typeof value === "string" ? value : ""}
        onChange={onChange}
      />
    );
  }
  if (field.type === "path") {
    // Free text still works (paste a path you know), but Browse… makes the common case
    // impossible to get wrong — you can only choose something that exists.
    return (
      <PathPicker
        id={id}
        kind={field.path_kind === "file" ? "file" : "dir"}
        value={typeof value === "string" ? value : ""}
        onChange={onChange}
      />
    );
  }
  if (field.type === "secret") {
    return (
      <SecretInput
        id={id}
        className="setting-input"
        autoComplete="new-password"
        value={typeof value === "string" ? value : ""}
        placeholder={field.is_set ? "•••••••• (set — leave blank to keep)" : "unset"}
        onChange={(e) => onChange(e.target.value)}
      />
    );
  }
  // A free-text string field that carries gateway-sourced options (e.g.
  // routing.aux_model, knowledge.transcribe_model) renders as a combobox: type
  // any alias OR pick from the gateway's models. Unlike `select`, blank/arbitrary
  // values stay valid (these fields aren't membership-checked), so a datalist of
  // suggestions is the right control.
  if (field.options.length) {
    return (
      <Combobox
        id={id}
        className="setting-input"
        options={field.options}
        placeholder="type or pick a model"
        value={typeof value === "string" ? value : value === undefined || value === null ? "" : String(value)}
        onValueChange={onChange}
      />
    );
  }
  return (
    <Input
      id={id}
      className="setting-input"
      type="text"
      placeholder={field.placeholder || undefined}
      value={typeof value === "string" ? value : value === undefined || value === null ? "" : String(value)}
      onChange={(e) => onChange(e.target.value)}
    />
  );
}
