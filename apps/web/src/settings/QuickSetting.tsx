import "./settings.css";

import { Badge, Button } from "@protolabsai/ui/primitives";
import { Dialog, useToast } from "@protolabsai/ui/overlays";
import { PanelHeader } from "@protolabsai/ui/navigation";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ExternalLink, Save, Settings2 } from "lucide-react";
import { useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";

import { api } from "../lib/api";
import { errMsg } from "../lib/format";
import { queryKeys, settingsSchemaQuery } from "../lib/queries";
import type { SettingsField } from "../lib/types";
import { SettingInput } from "./SettingsCategory";
import { fieldVisible } from "./visibility";

// QuickSetting (ADR 0048) — a contextual settings shortcut: a small icon button that
// opens a dialog editing one (or a few) named fields right where they're relevant,
// instead of making the operator navigate to the central Settings home. It edits the
// SAME fields via the SAME /api/settings write path + cascade (so a host-scoped field
// saves to the host layer); the central Settings surface stays the canonical
// one-stop-shop. Drop one in anywhere:
//
//   <QuickSetting keys={["skills.scope"]} title="Skill sharing" />
//   <QuickSetting keys={["model.temperature", "model.max_tokens"]} title="Model tuning" />
//   <QuickSetting keys={COMPUTER_SETTINGS_KEYS} title="Computer settings" showLabel />

export function QuickSetting({
  keys,
  title = "Quick settings",
  label,
  icon,
  deepLink,
  summaryKey,
  showLabel,
  children,
}: {
  keys: string[];
  title?: string;
  /** Accessible label / tooltip for the trigger button (defaults to title). */
  label?: string;
  /** Trigger glyph (defaults to a gear). */
  icon?: ReactNode;
  /** Optional "Open full settings →" callback (e.g. route to the central home). */
  deepLink?: () => void;
  /** When set, the trigger renders as a CHIP showing this field's current value
   * (e.g. the model alias on the chat composer) instead of an icon-only button. */
  summaryKey?: string;
  /** When set, the trigger is a ghost Button showing the icon AND the title as visible
   * text. Its accessible name comes from that text (WCAG 2.5.3 label-in-name), so no
   * aria-label/title override is applied — `label` is ignored in this mode. */
  showLabel?: boolean;
  children?: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  // The DS Dialog traps focus while open but never returns it to the opener on close (and
  // this dialog unmounts outright), so focus would fall to <body>. Remember the trigger on
  // open and hand focus back to it on close — unless something else (e.g. a deep link's
  // navigation) already took focus.
  const openerRef = useRef<HTMLElement | null>(null);
  useLayoutEffect(() => {
    if (open || !openerRef.current) return;
    const opener = openerRef.current;
    openerRef.current = null;
    const lost = () => !document.activeElement || document.activeElement === document.body;
    if (opener.isConnected && lost()) opener.focus();
    // A backdrop mousedown can blur the restored trigger after this effect; repair it.
    const frame = requestAnimationFrame(() => {
      if (opener.isConnected && lost()) opener.focus();
    });
    return () => cancelAnimationFrame(frame);
  }, [open]);
  const openDialog = (e: { currentTarget: HTMLElement }) => {
    openerRef.current = e.currentTarget;
    setOpen(true);
  };
  // Only fetch the (cached) schema when a chip summary is requested.
  const schema = useQuery({ ...settingsSchemaQuery(), enabled: Boolean(summaryKey) });
  const summary = summaryKey
    ? schema.data?.groups.flatMap((g) => g.fields).find((f) => f.key === summaryKey)?.value
    : undefined;
  const tip = label ?? title;

  return (
    <>
      {showLabel ? (
        <Button variant="ghost" type="button" onClick={openDialog}>
          {icon ?? <Settings2 size={15} />}
          {title}
        </Button>
      ) : summaryKey ? (
        <Button variant="ghost" size="sm" type="button" title={tip} aria-label={tip} onClick={openDialog}>
          {icon ?? <Settings2 size={14} />}
          <span className="quick-setting-summary">{summary != null && summary !== "" ? String(summary) : title}</span>
        </Button>
      ) : (
        <Button icon variant="ghost" type="button" title={tip} aria-label={tip} onClick={openDialog}>
          {icon ?? <Settings2 size={15} />}
        </Button>
      )}
      {open ? (
        <QuickSettingDialog keys={keys} title={title} deepLink={deepLink} onClose={() => setOpen(false)}>
          {children}
        </QuickSettingDialog>
      ) : null}
    </>
  );
}

function QuickSettingDialog({
  keys,
  title,
  deepLink,
  onClose,
  children,
}: {
  keys: string[];
  title: string;
  deepLink?: () => void;
  onClose: () => void;
  children?: ReactNode;
}) {
  const queryClient = useQueryClient();
  const schema = useQuery(settingsSchemaQuery());
  const [dirty, setDirty] = useState<Record<string, unknown>>({});
  // Action feedback is a TOAST, not an inline line — the in-progress state is on the Save
  // button's pending spinner; transient success/error belongs in the global toaster.
  const toast = useToast();

  const fields = useMemo<SettingsField[]>(() => {
    const byKey = new globalThis.Map<string, SettingsField>();
    for (const g of schema.data?.groups ?? []) for (const f of g.fields) byKey.set(f.key, f);
    return keys.map((k) => byKey.get(k)).filter((f): f is SettingsField => Boolean(f));
  }, [schema.data, keys]);

  // Live value per key — the dirty edit if any, else the saved value — so `depends_on`
  // reacts to what's on the form right now (flip the parent off and its dependents
  // collapse in the same click), matching SettingsCategory.
  //
  // Built from the WHOLE schema, not just `fields`: a chip names an arbitrary key set, so
  // it can list a dependent whose parent it doesn't list. Resolving only within `fields`
  // would read that parent as `undefined` and hide a row that should show.
  const currentValues = useMemo(() => {
    const m = new globalThis.Map<string, unknown>();
    for (const g of schema.data?.groups ?? []) {
      for (const f of g.fields) m.set(f.key, f.key in dirty ? dirty[f.key] : f.value);
    }
    return m;
  }, [schema.data, dirty]);

  // #963's rule, which this dialog never applied: a field whose `depends_on` isn't
  // satisfied governs nothing, so it must not render as an operable control. Without it a
  // chip showed e.g. "Require approval per command" while run_command was off — a switch
  // that looks live and does nothing. The canonical settings pages have always filtered.
  const visibleFields = useMemo(
    () => fields.filter((f) => fieldVisible(f, (k) => currentValues.get(k))),
    [fields, currentValues],
  );

  // Each edit lands in its OWN field's layer (ADR 0047): a host-scoped field writes the
  // host layer, an agent-scoped one the agent leaf. A dialog mixing both (e.g. "Computer
  // settings") splits into one /api/settings call per layer; a single-scope dialog sends
  // exactly one request, as before. Same split as SettingsCategory's host-console save.
  const save = useMutation({
    mutationFn: async () => {
      const scopeOf = (k: string) => fields.find((f) => f.key === k)?.scope ?? "agent";
      const hostU: Record<string, unknown> = {};
      const agentU: Record<string, unknown> = {};
      for (const [k, v] of Object.entries(dirty)) (scopeOf(k) === "host" ? hostU : agentU)[k] = v;
      const rs = await Promise.all([
        ...(Object.keys(hostU).length ? [api.saveSettings(hostU, "host")] : []),
        ...(Object.keys(agentU).length ? [api.saveSettings(agentU, "agent")] : []),
      ]);
      return { ok: rs.every((r) => r.ok), messages: rs.flatMap((r) => r.messages) };
    },
    onSuccess: (r) => {
      if (!r.ok) {
        toast({ tone: "error", title: "Save failed", message: r.messages.join(" · ") });
        return;
      }
      toast({ tone: "success", title: "Saved", message: "Settings applied." });
      void queryClient.invalidateQueries({ queryKey: queryKeys.settings });
      // …and the runtime status, which reports config-derived capabilities the shell gates
      // on (e.g. `code_pane.enabled` — the Code surface appears/disappears without a reload).
      void queryClient.invalidateQueries({ queryKey: queryKeys.runtime });
      onClose();
    },
    onError: (e) => toast({ tone: "error", title: "Save failed", message: errMsg(e) }),
  });

  const dirtyKeys = Object.keys(dirty);

  return (
    <Dialog
      open
      onClose={onClose}
      title={title}
      width={460}
      padding="roomy"
      className="quick-setting-dialog"
      footer={
        <>
          {deepLink ? (
            <Button type="button" variant="ghost" onClick={() => { onClose(); deepLink(); }}>
              <ExternalLink size={14} /> Open full settings
            </Button>
          ) : null}
          <Button type="button" onClick={onClose} disabled={save.isPending}>Cancel</Button>
          <Button variant="primary" type="button" onClick={() => save.mutate()} loading={save.isPending} disabled={!dirtyKeys.length}>
            {save.isPending ? null : <Save size={15} />} Save
          </Button>
        </>
      }
    >
      {schema.isLoading ? (
        <p className="muted">Loading…</p>
      ) : !visibleFields.length && !children ? (
        // Covers both "no such keys" and "every key here is gated off right now" — either
        // way there is nothing operable to show, and an empty dialog would be a lie.
        <p className="muted">Nothing to configure here.</p>
      ) : (
        <div className="quick-setting-body">
          {visibleFields.map((field) => (
            <div className="setting-row" key={field.key} data-key={field.key}>
              <div className="setting-meta">
                <label className="setting-label" htmlFor={`set-${field.key}`}>
                  {field.label}
                  {field.restart ? <Badge status="warning">restart</Badge> : null}
                  {field.scope === "host" ? <Badge status="info">box-shared</Badge> : null}
                </label>
                {field.description ? <p className="setting-desc">{field.description}</p> : null}
              </div>
              <div className="setting-control">
                <SettingInput
                  field={field}
                  value={field.key in dirty ? dirty[field.key] : field.value}
                  onChange={(v) => setDirty((d) => ({ ...d, [field.key]: v }))}
                />
              </div>
            </div>
          ))}
          {children}
        </div>
      )}
    </Dialog>
  );
}
