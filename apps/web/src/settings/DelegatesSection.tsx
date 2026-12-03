import "./settings.css";
import "./delegates.css";

import { DropdownSelect, Input, RadioCard, RadioCardGroup, SecretInput, Switch, Textarea } from "@protolabsai/ui/forms";
import { Badge, Button } from "@protolabsai/ui/primitives";
import { Dialog, useToast } from "@protolabsai/ui/overlays";

import { StatusDot } from "@protolabsai/ui/data";

import { StatusPill } from "../app/StatusPill";
import { HelpLink } from "../app/ui-kit";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, ChevronRight, Lock, Pencil, Plug, Plus, ShieldCheck, Trash2 } from "lucide-react";
import { useEffect, useId, useMemo, useRef, useState } from "react";

import { api } from "../lib/api";
import { ago, errMsg } from "../lib/format";
import { acpAgentsQuery, delegatesQuery, delegateTypesQuery, queryKeys } from "../lib/queries";
import type { DelegateFieldSpec, DelegateProbe, DelegateTypeSpec, DelegateView } from "../lib/types";
import { InfoButton } from "./InfoButton";
import { SettingsSubPanel } from "./SettingsSubPanel";

// Delegates panel (ADR 0025, PR3) — manage the agents & endpoints the agent can
// talk to via delegate_to, under Settings → Capabilities. Hot-swappable: create/
// edit/delete write config + secrets and the server reloads, so changes take
// effect on the next turn. Read non-suspense so a 404 (plugin disabled) shows a
// hint rather than blanking Settings.

const DELEGATES_GUIDE_URL = "https://protolabsai.github.io/protoAgent/guides/delegates";

// ── dotted-key helpers (delegate fields use keys like "auth.token") ───────────
function setDotted(obj: Record<string, unknown>, key: string, val: unknown): void {
  const parts = key.split(".");
  let cur = obj;
  for (let i = 0; i < parts.length - 1; i += 1) {
    const k = parts[i];
    if (typeof cur[k] !== "object" || cur[k] === null) cur[k] = {};
    cur = cur[k] as Record<string, unknown>;
  }
  cur[parts[parts.length - 1]] = val;
}
function getDotted(obj: unknown, key: string): unknown {
  return key.split(".").reduce<unknown>((cur, k) => (cur == null ? undefined : (cur as Record<string, unknown>)[k]), obj);
}

function coerce(field: DelegateFieldSpec, raw: unknown): unknown {
  if (field.kind === "args") {
    return String(raw ?? "").split(/\s+/).filter(Boolean);
  }
  if (field.kind === "number") {
    return raw === "" || raw == null ? undefined : Number(raw);
  }
  return typeof raw === "string" ? raw : raw == null ? "" : String(raw);
}

// ── per-delegate env editor (#2114) ──────────────────────────────────────────
// One env var as the form state models it. A `secret` row routes its value to
// secrets.yaml on save; on edit it seeds masked (value blank) — blank = keep stored.
type EnvRow = { uid: string; key: string; value: string; secret: boolean };

// Row identity for React keys — component-scoped via useRef (a module-level counter
// would persist across HMR and leak across instances).

// Seed the env rows from a DelegateView. A masked value ("***") marks a stored
// secret — seed the row secret + blank so we don't echo the mask back on save.
function seedEnvRows(initial: DelegateView | null): EnvRow[] {
  const env = initial?.env;
  if (!env || typeof env !== "object" || Array.isArray(env)) return [];
  // "***" is only the mask sentinel when the API says this delegate HAS stored env
  // secrets — a genuine literal "***" value on a secret-free delegate must round-trip
  // as-is (QA panel on #2150).
  const hasSecrets = Boolean(initial?.has_env_secrets);
  return Object.entries(env as Record<string, unknown>).map(([key, v], i) => {
    const masked = hasSecrets && v === "***";
    return { uid: `seed-${i}-${key}`, key, value: masked ? "" : String(v ?? ""), secret: masked };
  });
}

// env_remove seeds as a comma-separated string for the list editor.
function seedEnvRemove(initial: DelegateView | null): string {
  const er = initial?.env_remove;
  return Array.isArray(er) ? er.map((x) => String(x)).join(", ") : "";
}

// Is this field carrying a value the operator actually chose? Blank means unset, and a
// value equal to the field's declared default means "unchanged" — neither is a reason to
// spring the Advanced section open. `seed()` only fills keys the delegate actually stores
// (it does NOT prefill defaults), so anything else is a deliberate setting.
function hasMeaningfulValue(raw: string | undefined, f: DelegateFieldSpec): boolean {
  const v = (raw ?? "").trim();
  if (!v) return false;
  return v !== (f.default == null ? "" : String(f.default));
}

function probeLine(p: DelegateProbe): string {
  if (p.ok) {
    const lat = p.latency_ms != null ? ` (${p.latency_ms} ms)` : "";
    return `${p.detail || "reachable"}${lat}`;
  }
  return `${p.error || "unreachable"}`;
}

export function DelegatesSection() {
  const qc = useQueryClient();
  const list = useQuery(delegatesQuery());
  const types = useQuery(delegateTypesQuery());
  const [editing, setEditing] = useState<DelegateView | null>(null);
  const [adding, setAdding] = useState(false);
  // Per-row probe chips (test results) stay inline; transient add/remove/save feedback toasts.
  const [probes, setProbes] = useState<Record<string, DelegateProbe>>({});
  const toast = useToast();

  const invalidate = () => qc.invalidateQueries({ queryKey: queryKeys.delegates });
  const delegates = list.data?.delegates ?? [];
  const typeSpecs = types.data?.types ?? [];
  // May THIS instance edit fleet-shared entries? The hub can; a member sees them read-only.
  const canShare = list.data?.can_share ?? true;
  const closeForm = () => { setAdding(false); setEditing(null); };

  const remove = useMutation({
    mutationFn: (name: string) => api.deleteDelegate(name),
    onSuccess: (r, name) => {
      // Deleting an override of a fleet-shared entry REVEALS the shared one (ADR 0105).
      const wasShadow = delegates.find((d) => d.name === name)?.shadows_host;
      toast({
        tone: "success",
        title: wasShadow ? "Override removed" : "Outside agent removed",
        message: wasShadow ? `Your own "${name}" is gone — the shared one is back.` : r.message || "Removed.",
      });
      void invalidate();
    },
    onError: (e) => toast({ tone: "error", title: "Remove failed", message: errMsg(e) }),
  });

  const testRow = useMutation({
    mutationFn: (d: DelegateView) => api.testDelegate({ name: d.name, type: d.type }),
    onSuccess: (p, d) => setProbes((m) => ({ ...m, [d.name]: p })),
    onError: (e, d) => setProbes((m) => ({ ...m, [d.name]: { ok: false, error: errMsg(e) } })),
  });

  // The delegate registry is built-in, so this normally resolves. A 404 here means the
  // registry route is unreachable (e.g. an older remote fleet agent). Allow a retry.
  if (list.isError) {
    return (
      <SettingsSubPanel label="delegates" title="Outside agents">
        <p className="setting-desc">
          Couldn't load outside agents.{" "}
          <Button type="button" onClick={() => { void list.refetch(); }} disabled={list.isFetching}>Retry</Button>{" "}
          <HelpLink href={DELEGATES_GUIDE_URL}>Guide</HelpLink>
        </p>
      </SettingsSubPanel>
    );
  }


  return (
    <SettingsSubPanel label="delegates" title="Outside agents">
      <div className="delegates-section">
        <p className="setting-desc">
          Manage the outside agents this agent can ask for help. · {delegates.length}
        </p>

        <div className="subagent-list">
          {delegates.map((d) => {
            const p = probes[d.name];
            return (
              <div className="subagent-row" key={d.name}>
                <div>
                  <strong>
                    {d.health ? (
                      <span
                        title={d.health.ok
                          ? `${d.health.detail || "reachable"}${d.health.latency_ms != null ? ` (${d.health.latency_ms} ms)` : ""}`
                          : d.health.error || "unreachable"}
                      >
                        <StatusDot status={d.health.ok ? "success" : d.health.ok === false ? "error" : "neutral"} />
                      </span>
                    ) : null}
                    {d.name} <Badge status="neutral">{
                      d.type === "acp" ? "Coding agent" : d.type === "a2a" ? "Connected agent" : d.type === "openai" ? "Model endpoint" : "Outside agent"
                    }</Badge>
                    <InfoButton label={`${d.name} type`}>Type: <code>{d.type}</code></InfoButton>
                    {d.scope === "host" ? (
                      <span title={canShare ? "Shared with every agent on this computer" : "Shared by the main computer — edit it there"}>
                        <StatusPill label="Shared" tone="muted" />
                      </span>
                    ) : null}
                    {!d.configured ? <StatusPill label="unconfigured" tone="warning" /> : null}
                    {/* The health dot can be green while every real call fails — an acp probe
                        only runs the ACP handshake, not a session. Surface the last actual
                        dispatch so that disagreement is visible here instead of only in chat. */}
                    {d.last_dispatch?.ok === false ? (
                      <span title={d.last_dispatch.error || "dispatch failed"}>
                        <StatusPill label={`last call failed ${ago(d.last_dispatch.at)}`} tone="error" />
                      </span>
                    ) : null}
                    {d.has_secret ? <StatusPill label="secret set" tone="muted" /> : null}
                  </strong>
                  <span>{p ? probeLine(p) : d.description || d.error || ""}</span>
                </div>
                <div className="issue-actions">
                  <Button size="sm" variant="ghost" aria-label={`Test ${d.name}`} onClick={() => testRow.mutate(d)} loading={testRow.isPending && testRow.variables?.name === d.name} disabled={testRow.isPending}>
                    <ShieldCheck size={15} aria-hidden /> Test
                  </Button>
                  {d.scope === "host" && !canShare ? null : (
                    <>
                      <Button size="sm" variant="ghost" aria-label={`Edit ${d.name}`} onClick={() => { setEditing(d); setAdding(false); }}>
                        <Pencil size={15} aria-hidden /> Edit
                      </Button>
                      <Button size="sm" variant="ghost" aria-label={`Delete ${d.name}`} onClick={() => remove.mutate(d.name)} disabled={remove.isPending}>
                        <Trash2 size={15} aria-hidden /> Delete
                      </Button>
                    </>
                  )}
                </div>
              </div>
            );
          })}
          {!delegates.length ? <p className="setting-desc">No outside agents yet.</p> : null}
        </div>

        <div className="settings-group-actions">
          <Button type="button" onClick={() => { setEditing(null); setAdding(true); }} disabled={!typeSpecs.length}>
            <Plus size={15} /> Add outside agent
          </Button>
        </div>

        {/* Add / edit happen in a dialog (the form used to render inline and push the
            panel down). The DS Dialog supplies the header + close, so DelegateForm
            carries only the fields + actions. */}
        <Dialog
          open={adding || editing != null}
          padding="roomy"
          onClose={closeForm}
          title={editing ? `Edit ${editing.name}` : "Add an outside agent"}
          width="min(560px, 94vw)"
          className="delegate-dialog"
        >
          <DelegateForm
            key={editing?.name ?? "_new"}
            spec={typeSpecs}
            initial={editing}
            canShare={canShare}
            onClose={closeForm}
            onSaved={(msg) => { closeForm(); toast({ tone: "success", title: "Outside agent saved", message: msg }); void invalidate(); }}
          />
        </Dialog>
      </div>
    </SettingsSubPanel>
  );
}

function DelegateForm({
  spec,
  initial,
  canShare,
  onClose,
  onSaved,
}: {
  spec: DelegateTypeSpec[];
  initial: DelegateView | null;
  canShare: boolean;
  onClose: () => void;
  onSaved: (msg: string) => void;
}) {
  const editing = Boolean(initial);
  // Fleet-shared (host layer, ADR 0105): registered once on the hub, on every member's bench.
  const [shared, setShared] = useState(initial?.scope === "host");
  const [type, setType] = useState(initial?.type || spec[0]?.type || "a2a");
  const [name, setName] = useState(initial?.name || "");
  const [description, setDescription] = useState(initial?.description || "");
  const [vals, setVals] = useState<Record<string, string>>(() => seed(initial, spec));
  // The env editor (#2114) is form-level state (not in `vals`): the `envmap` field
  // drives key/value/secret rows plus the env_remove list.
  const [envRows, setEnvRows] = useState<EnvRow[]>(() => seedEnvRows(initial));
  const [envRemove, setEnvRemove] = useState(() => seedEnvRemove(initial));
  const [preset, setPreset] = useState(""); // ACP coding-agent preset (fills command/args)
  const [probe, setProbe] = useState<DelegateProbe | null>(null);
  const [err, setErr] = useState("");

  const current = useMemo(() => spec.find((s) => s.type === type), [spec, type]);
  // The canonical ACP coding-agent catalog (single source — /api/acp-agents).
  const acpAgents = useQuery({ ...acpAgentsQuery(), enabled: type === "acp" });

  const hasEnvField = (current?.fields ?? []).some((f) => f.kind === "envmap");
  const primaryFields = useMemo(() => (current?.fields ?? []).filter((f) => !f.advanced), [current]);
  const advancedFields = useMemo(() => (current?.fields ?? []).filter((f) => f.advanced), [current]);

  // Does this delegate ALREADY carry a non-default advanced value? Editing one with, say,
  // `manage_git: true` must not hide that behind a collapsed section — the operator would
  // read the form as a full description of the delegate and be wrong. So the section starts
  // open when there's something in it, and otherwise stays shut.
  const hasAdvancedValues = useMemo(
    () =>
      advancedFields.some((f) =>
        f.kind === "envmap"
          ? envRows.some((r) => r.key.trim()) || envRemove.trim() !== ""
          : hasMeaningfulValue(vals[f.key], f),
      ),
    [advancedFields, vals, envRows, envRemove],
  );
  const [advancedOpen, setAdvancedOpen] = useState(false);
  // Open once, on arrival at a delegate that has advanced values — not on every keystroke,
  // so the operator can still collapse the section back while editing.
  //
  // `!current` is load-order, not paranoia: the field schema arrives from its own query, and
  // Edit (unlike Add, which is disabled until the schema lands) can open the dialog first.
  // Deciding while `current` is undefined means deciding against an EMPTY field list —
  // hasAdvancedValues is false, the id gets recorded, and the section is latched shut for a
  // delegate that does have advanced values. That is the exact "the form claims this
  // delegate has no env" failure this effect exists to prevent. Waiting for the schema and
  // re-evaluating when it lands is the whole fix; the id guard still makes it fire once.
  const openedFor = useRef<string | null>(null);
  useEffect(() => {
    const id = `${initial?.name ?? ""}:${type}`;
    if (!current || openedFor.current === id) return;
    openedFor.current = id;
    setAdvancedOpen(hasAdvancedValues);
  }, [initial?.name, type, current, hasAdvancedValues]);

  function renderField(f: DelegateFieldSpec) {
    return f.kind === "envmap" ? (
      <EnvEditor
        key={f.key}
        field={f}
        rows={envRows}
        setRows={setEnvRows}
        envRemove={envRemove}
        setEnvRemove={setEnvRemove}
      />
    ) : (
      <DelegateField
        key={f.key}
        field={f}
        value={vals[f.key] ?? ""}
        hasStoredSecret={editing && f.kind === "secret" && Boolean(initial?.has_secret)}
        onChange={(v) => setVals((m) => ({ ...m, [f.key]: v }))}
      />
    );
  }

  function buildEntry(): Record<string, unknown> {
    const entry: Record<string, unknown> = { name, type, description, scope: shared ? "host" : "agent" };
    for (const f of current?.fields ?? []) {
      if (f.kind === "envmap") continue; // serialized from form-level env state below
      const v = coerce(f, vals[f.key]);
      // skip blank secrets on edit so we don't overwrite a stored one with ""
      if (f.kind === "secret" && (v === "" || v == null)) continue;
      if (v === "" || v == null) continue;
      setDotted(entry, f.key, v);
    }
    if (hasEnvField) {
      // env: {NAME: value} for every keyed row; a value verbatim (blank secret row =
      // keep stored). env_secret lists the toggled keys — the backend routes those (+
      // any secret-named key) to secrets.yaml and keeps an empty reference in config.
      const env: Record<string, string> = {};
      const envSecret: string[] = [];
      for (const row of envRows) {
        const k = row.key.trim();
        if (!k) continue;
        env[k] = row.value;
        if (row.secret) envSecret.push(k);
      }
      if (Object.keys(env).length) {
        entry.env = env;
        if (envSecret.length) entry.env_secret = envSecret;
      }
      const removeList = envRemove.split(/[\n,]+/).map((s) => s.trim()).filter(Boolean);
      if (removeList.length) entry.env_remove = removeList;
    }
    return entry;
  }

  const test = useMutation({
    mutationFn: () => api.testDelegate(buildEntry()),
    onSuccess: (p) => { setProbe(p); setErr(""); },
    onError: (e) => setErr(errMsg(e)),
  });

  const save = useMutation({
    mutationFn: () => (editing ? api.updateDelegate(name, buildEntry()) : api.createDelegate(buildEntry())),
    onSuccess: (r) => onSaved(r.message || (editing ? "updated" : "created")),
    onError: (e) => setErr(errMsg(e)),
  });

  return (
    <div className="delegate-form">
      {!editing ? (
        <RadioCardGroup
          name="delegate-type"
          min="160px"
          value={type}
          onValueChange={(v) => { setType(v); setProbe(null); setPreset(""); }}
        >
          {spec.map((s) => (
            <RadioCard key={s.type} value={s.type} title={s.label} blurb={s.blurb} />
          ))}
        </RadioCardGroup>
      ) : null}

      <label className="field">
        <span>Name</span>
        <Input value={name} disabled={editing} onChange={(e) => setName(e.target.value)} placeholder="e.g. opus" />
      </label>
      <label className="field">
        <span>Description</span>
        <Input value={description} onChange={(e) => setDescription(e.target.value)} placeholder="What it's for (the model reads this to pick it)." />
      </label>
      {canShare ? (
        <div className="field delegate-share">
          <span>Share with every agent</span>
          <Switch
            id="delegate-share-fleet"
            checked={shared}
            onCheckedChange={setShared}
            label={shared ? "every agent on this computer sees it" : "only this agent"}
          />
        </div>
      ) : null}

      {type === "acp" && (acpAgents.data?.agents?.length ?? 0) > 0 ? (
        <label className="field">
          <span>Coding agent</span>
          <DropdownSelect
            id="acp-preset"
            value={preset}
            onValueChange={(id) => {
              setPreset(id);
              const a = acpAgents.data?.agents.find((x) => x.id === id);
              if (a) setVals((m) => ({ ...m, command: a.command, args: a.args.join(" ") }));
            }}
            options={[
              { value: "", label: "Custom / pick a preset…" },
              ...(acpAgents.data?.agents.map((a) => ({ value: a.id, label: a.label })) ?? []),
            ]}
          />
          <small className="delegate-field-help">
            Pre-fills the launch fields below for a known coding agent. Claude Code needs the
            adapter.
          </small>
          <InfoButton label="the Claude Code adapter">
            <code>npm i -g @agentclientprotocol/claude-agent-acp</code>
          </InfoButton>
        </label>
      ) : null}

      {primaryFields.map(renderField)}

      {/* Advanced fields (backend-declared `advanced`) collapse behind a chevron, the same
          shape as the archetype picker's advanced tier. This is the difference between an
          acp form asking for 4 things and one asking for 10, when the other 6 have defaults
          almost nobody changes. Hidden entirely when a type has none, so a fork whose
          adapter predates the flag looks exactly as it did before. */}
      {advancedFields.length ? (
        <div className="delegate-advanced">
          <button
            type="button"
            className="archetype-configure-toggle"
            aria-expanded={advancedOpen}
            onClick={() => setAdvancedOpen((o) => !o)}
          >
            {advancedOpen ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
            <span>Advanced ({advancedFields.length})</span>
            {!advancedOpen && hasAdvancedValues ? <StatusPill label="set" tone="muted" /> : null}
          </button>
          {advancedOpen ? advancedFields.map(renderField) : null}
        </div>
      ) : null}

      {probe ? <p className="settings-inline-status">{probeLine(probe)}</p> : null}
      {err ? <p className="settings-status">{err}</p> : null}

      <div className="settings-group-actions">
        <Button type="button" onClick={() => test.mutate()} loading={test.isPending}>
          {test.isPending ? null : <Plug size={15} />} Test
        </Button>
        <Button type="button" onClick={onClose}>Cancel</Button>
        <Button variant="primary" type="button" onClick={() => save.mutate()} loading={save.isPending} disabled={!name.trim()}>
          Save
        </Button>
      </div>
    </div>
  );
}

function DelegateField({
  field,
  value,
  hasStoredSecret,
  onChange,
}: {
  field: DelegateFieldSpec;
  value: string;
  hasStoredSecret: boolean;
  onChange: (v: string) => void;
}) {
  const common = { id: `del-${field.key}`, value, onChange: (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>) => onChange(e.target.value) };
  let control: React.ReactNode;
  if (field.kind === "select" && field.options.length) {
    control = (
      <DropdownSelect
        id={`del-${field.key}`}
        value={value}
        onValueChange={onChange}
        options={field.options.map((o) => ({ value: o, label: o || "(none)" }))}
      />
    );
  } else if (field.kind === "textarea") {
    control = <Textarea rows={3} placeholder={field.placeholder} {...common} />;
  } else if (field.kind === "secret") {
    control = (
      <SecretInput
        autoComplete="new-password"
        placeholder={hasStoredSecret ? "•••••••• (set — leave blank to keep)" : field.placeholder || "unset"}
        {...common}
      />
    );
  } else if (field.kind === "number") {
    control = <Input type="number" placeholder={field.placeholder} {...common} />;
  } else {
    control = <Input type="text" placeholder={field.placeholder} {...common} />;
  }
  return (
    <label className="field">
      <span>{field.label}{field.required ? " *" : ""}</span>
      {control}
      {field.help ? <small className="delegate-field-help">{field.help}</small> : null}
    </label>
  );
}

// The per-delegate env editor (#2114): key/value rows with a per-row secret toggle,
// plus the env_remove list. Rendered in place of a plain field for the `envmap` kind.
function EnvEditor({
  field,
  rows,
  setRows,
  envRemove,
  setEnvRemove,
}: {
  field: DelegateFieldSpec;
  rows: EnvRow[];
  setRows: React.Dispatch<React.SetStateAction<EnvRow[]>>;
  envRemove: string;
  setEnvRemove: (v: string) => void;
}) {
  const patch = (i: number, p: Partial<EnvRow>) => setRows((r) => r.map((row, j) => (j === i ? { ...row, ...p } : row)));
  const uidSeq = useRef(0);
  const removeLabelId = useId();
  const addRow = () => setRows((r) => [...r, { uid: `row-${++uidSeq.current}`, key: "", value: "", secret: false }]);
  const delRow = (i: number) => setRows((r) => r.filter((_, j) => j !== i));
  return (
    <div className="field delegate-envmap">
      {/* The adapter's help names config files and env jargon, so it lives behind Info
          rather than as always-visible text under the rows. */}
      <span>
        {field.label}
        {field.help ? <InfoButton label={field.label}>{field.help}</InfoButton> : null}
      </span>
      <div className="delegate-env-rows">
        {rows.map((row, i) => (
          <div className="delegate-env-row" key={row.uid}>
            <Input
              aria-label="env name"
              placeholder="NAME"
              value={row.key}
              onChange={(e) => patch(i, { key: e.target.value })}
            />
            {row.secret ? (
              <SecretInput
                aria-label="env value"
                autoComplete="new-password"
                placeholder="•••••••• (secret — blank keeps stored)"
                value={row.value}
                onChange={(e) => patch(i, { value: e.target.value })}
              />
            ) : (
              <Input
                aria-label="env value"
                placeholder="value"
                value={row.value}
                onChange={(e) => patch(i, { value: e.target.value })}
              />
            )}
            <Button
              icon
              variant={row.secret ? "primary" : "ghost"}
              type="button"
              title={row.secret ? "Secret — stored safely, never shown again" : "Store as secret"}
              aria-pressed={row.secret}
              onClick={() => patch(i, { secret: !row.secret })}
            >
              <Lock size={14} />
            </Button>
            <Button icon variant="ghost" type="button" title="Remove variable" onClick={() => delRow(i)}>
              <Trash2 size={14} />
            </Button>
          </div>
        ))}
      </div>
      <div className="delegate-env-add">
        <Button icon variant="ghost" type="button" title="Add variable" onClick={addRow}>
          <Plus size={14} />
        </Button>
        <span className="delegate-field-help">Add variable</span>
      </div>
      {/* A div + aria-labelledby, not a wrapping <label>: a label would target the first
          labelable descendant, and the Info button now sits before the textarea. */}
      <div className="field delegate-env-remove">
        <span>
          <span id={removeLabelId}>Don&apos;t pass these settings on</span>
          <InfoButton label="settings not passed on">
            For example: <code>PROTOAGENT_, A2A_AUTH_TOKEN</code>. <code>PROTOAGENT_</code> removes
            every <code>PROTOAGENT_*</code> variable.
          </InfoButton>
        </span>
        <Textarea
          aria-labelledby={removeLabelId}
          rows={2}
          value={envRemove}
          onChange={(e) => setEnvRemove(e.target.value)}
        />
        <small className="delegate-field-help">
          Names this computer won&apos;t pass on to the outside agent. One per line. End a name
          with _ to match every name that starts with it.
        </small>
      </div>
    </div>
  );
}

function seed(initial: DelegateView | null, spec: DelegateTypeSpec[]): Record<string, string> {
  const out: Record<string, string> = {};
  if (!initial) return out;
  const t = spec.find((s) => s.type === initial.type);
  for (const f of t?.fields ?? []) {
    if (f.kind === "envmap") continue; // env editor seeds from form-level state (seedEnvRows)
    const v = getDotted(initial, f.key);
    if (f.kind === "args" && Array.isArray(v)) out[f.key] = v.join(" ");
    else if (f.kind === "secret") out[f.key] = ""; // redacted; blank = keep stored
    else if (v != null) out[f.key] = String(v);
  }
  return out;
}
