import { Checkbox, Input, Textarea } from "@protolabsai/ui/forms";
import { Alert } from "@protolabsai/ui/data";
import { Badge, Button, Empty } from "@protolabsai/ui/primitives";
import { ConfirmDialog, Dialog, useToast } from "@protolabsai/ui/overlays";
import { PanelHeader } from "@protolabsai/ui/navigation";
import { useMutation, useQueryClient, useSuspenseQuery } from "@tanstack/react-query";
import { ArrowDownFromLine, ArrowUpToLine, Library, Pencil, Pin, Plus, Share2, Sparkles, Trash2 } from "lucide-react";

import { useEffect, useMemo, useState } from "react";

import { RefreshButton } from "../app/ui-kit";
import { StagePanel } from "../app/ErrorBoundary";
import { api } from "../lib/api";
import { ago, errMsg } from "../lib/format";
import { invalidateChatCommands, playbooksQuery, queryKeys } from "../lib/queries";
import { RestartNow } from "../settings/RestartNow";
import { QuickSetting } from "../settings/QuickSetting";
import type { Playbook } from "../lib/types";

// Playbooks surface (ADR 0009) — browse + manage the procedural-memory skill
// index (skills.db) the operator was otherwise blind to. "Playbooks" is the
// operator-facing name for skill-v1 artifacts: user = operator-authored SKILL.md,
// bundled = shipped example, learned = agent-emitted (curated/decaying).
// Full CRUD: author a new skill, edit one (editing a learned skill materializes
// it as a durable user SKILL.md), delete. This is also the single home for the
// shared-skills commons (ADR 0041): private skills show a "share" (promote) action,
// commons skills an "unshare" (forget) — it absorbed the former Settings ▸ Shared
// Skills panel. Bundled examples are read-only; commons content is read-only here
// (manage it via share/unshare), the underlying skill is edited in its own agent.

type Draft = {
  name: string;
  description: string;
  body: string;
  tools: string;
  userFacing: boolean;
  userOnly: boolean;
  slash: string;
};
export const EMPTY_DRAFT: Draft = { name: "", description: "", body: "", tools: "", userFacing: false, userOnly: false, slash: "" };

export function SkillForm({
  draft,
  setDraft,
  onSave,
  onCancel,
  saving,
  saveLabel,
}: {
  draft: Draft;
  setDraft: (d: Draft) => void;
  onSave: () => void;
  onCancel: () => void;
  saving: boolean;
  saveLabel: string;
}) {
  const incomplete = !draft.name.trim() || !draft.description.trim() || !draft.body.trim();
  return (
    <div className="skill-form">
      <Input
        type="text"
        placeholder="name — e.g. “Release notes”"
        value={draft.name}
        onChange={(e) => setDraft({ ...draft, name: e.target.value })}
        aria-label="skill name"
      />
      <Input
        type="text"
        placeholder="description — when should the agent reach for this? (the trigger signal)"
        value={draft.description}
        onChange={(e) => setDraft({ ...draft, description: e.target.value })}
        aria-label="skill description"
      />
      <Textarea
        rows={8}
        placeholder="The steps, in Markdown."
        value={draft.body}
        onChange={(e) => setDraft({ ...draft, body: e.target.value })}
        aria-label="skill body"
      />
      <Input
        type="text"
        placeholder="tools (comma-separated, optional)"
        value={draft.tools}
        onChange={(e) => setDraft({ ...draft, tools: e.target.value })}
        aria-label="skill tools"
      />
      <div className="knowledge-chunk-form-row">
        <Checkbox
          checked={draft.userFacing}
          // Unchecking the slash trigger also clears "user only" (it requires a slash).
          onCheckedChange={(v: boolean) => setDraft({ ...draft, userFacing: v, userOnly: v && draft.userOnly })}
          aria-label="invokable as a slash command"
          label={
            <>
              Invokable as a <code>/slash</code> command
            </>
          }
        />
        {draft.userFacing ? (
          <Input
            type="text"
            placeholder="slash token (optional — defaults to the name)"
            value={draft.slash}
            onChange={(e) => setDraft({ ...draft, slash: e.target.value })}
            aria-label="slash token"
            style={{ maxWidth: 260 }}
          />
        ) : null}
      </div>
      {draft.userFacing ? (
        <div className="knowledge-chunk-form-row">
          <Checkbox
            checked={draft.userOnly}
            onCheckedChange={(v: boolean) => setDraft({ ...draft, userOnly: v })}
            aria-label="hide from the agent — operator slash command only"
            label={
              <>
                Hide from the agent — operator <code>/slash</code> command only
              </>
            }
          />
        </div>
      ) : null}
      <div className="knowledge-chunk-form-row">
        <Button type="button" variant="primary" size="sm" disabled={saving || incomplete} onClick={onSave}>
          {saveLabel}
        </Button>
        <Button type="button" variant="ghost" size="sm" onClick={onCancel}>
          Cancel
        </Button>
      </div>
    </div>
  );
}

// An operator can edit user-authored + agent-learned skills; bundled examples and
// shared commons skills are read-only. Tolerate older payloads (no `origin`) by
// falling back to the source: a flat "disk" skill we can't classify is treated as
// editable so the affordance never silently disappears for non-layered stores.
function isEditable(p: Playbook): boolean {
  if (typeof p.editable === "boolean") return p.editable;
  if (p.tier === "commons") return false;
  return p.source !== "disk";
}

// Source badge — what KIND of skill this is, independent of its tier: "yours"
// (operator-authored SKILL.md), "pinned" (bundled example, read-only), or
// "learned" (agent-emitted). The shared/private TIER is a separate badge.
function SourceBadge({ p }: { p: Playbook }) {
  if (p.source === "disk") {
    return p.origin === "user" ? (
      <span title="You wrote this skill.">
        <Badge status="success">
          <Pencil size={12} /> yours
        </Badge>
      </span>
    ) : (
      <span title="Built-in example. Read-only.">
        <Badge status="info">
          <Pin size={12} /> pinned
        </Badge>
      </span>
    );
  }
  return (
    <span title="Saved by the agent. Fades if unused.">
      <Badge status="neutral">
        <Sparkles size={12} /> learned
      </Badge>
    </span>
  );
}

// The body reads the skills index with `useSuspenseQuery` (ADR 0013): the initial
// load is a <Suspense> fallback and a failure is the <StagePanel> retry card — no
// useEffect / busy-flag / try-catch. Every write is a `useMutation` that toasts on
// failure (the old no-op `onError` prop swallowed those) and invalidates the list;
// a delete patches the cache directly (it removes one known row).
function PlaybooksBody() {
  const { data, isFetching } = useSuspenseQuery(playbooksQuery());
  const enabled = data.enabled;
  const playbooks = data.playbooks;
  const qc = useQueryClient();
  const toast = useToast();
  const onError = (message: string) => {
    if (message) toast({ tone: "error", title: "Skills", message });
  };

  const [restartNeeded, setRestartNeeded] = useState(false);
  useEffect(() => {
    const clear = () => setRestartNeeded(false);
    window.addEventListener("protoagent:settings-restarted", clear);
    return () => window.removeEventListener("protoagent:settings-restarted", clear);
  }, []);

  const turnOn = useMutation({
    mutationFn: () => api.saveSettings({ "skills.enabled": true }, "agent"),
    onSuccess: (r) => {
      if (!r.ok) {
        onError("Could not turn on skills. Try again.");
        return;
      }
      setRestartNeeded(r.restart_required.length > 0);
      void qc.invalidateQueries({ queryKey: queryKeys.settings });
      void qc.invalidateQueries({ queryKey: queryKeys.runtime });
      invalidate();
    },
    onError: () => onError("Could not turn on skills. Try again."),
  });

  const [query, setQuery] = useState("");
  const [pending, setPending] = useState<Playbook | null>(null);
  const [forgetPending, setForgetPending] = useState<Playbook | null>(null);

  const [adding, setAdding] = useState(false);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [draft, setDraft] = useState<Draft>(EMPTY_DRAFT);

  // A playbook saved with `user_facing` + a `slash:` token IS a chat slash command — the
  // server resolves user-facing skills into `/api/chat/commands` (graph/slash_commands.py),
  // so create/edit/delete/promote all change the composer's `/` menu as well as this list.
  // Both invalidations ride in the one helper so a new mutation here can't refresh the
  // surface and silently leave the `/` menu stale (#3283).
  const invalidate = () => {
    void qc.invalidateQueries({ queryKey: queryKeys.playbooks });
    void invalidateChatCommands(qc);
  };

  function cancelForm() {
    setAdding(false);
    setEditingId(null);
    setDraft(EMPTY_DRAFT);
  }

  function openCreate() {
    setEditingId(null);
    setDraft(EMPTY_DRAFT);
    setAdding(true);
  }

  // Open the editor: fetch the skill WITH its body (the list omits prompt bodies)
  // to pre-fill the draft, then switch the dialog into edit mode.
  const startEdit = useMutation({
    mutationFn: (p: Playbook) => api.getPlaybook(p.id),
    onSuccess: (r, p) => {
      const s = r.skill;
      if (!s) {
        onError("could not load that skill");
        return;
      }
      setAdding(false);
      setDraft({
        name: s.name,
        description: s.description,
        body: s.prompt_template || "",
        tools: (s.tools_used || []).join(", "),
        userFacing: !!s.user_facing,
        userOnly: !!s.user_only,
        slash: s.slash || "",
      });
      setEditingId(p.id);
    },
    onError: (e) => onError(errMsg(e)),
  });

  const saveSkill = useMutation({
    mutationFn: () => {
      const payload = {
        name: draft.name.trim(),
        description: draft.description.trim(),
        prompt_template: draft.body,
        tools_used: draft.tools
          .split(",")
          .map((t) => t.trim())
          .filter(Boolean),
        user_facing: draft.userFacing || draft.userOnly,
        user_only: draft.userOnly,
        slash: draft.slash.trim(),
      };
      return editingId !== null ? api.updatePlaybook(editingId, payload) : api.createPlaybook(payload);
    },
    onSuccess: (r) => {
      if (!r.skill) {
        onError("save failed");
        return;
      }
      cancelForm();
      invalidate();
    },
    onError: (e) => onError(errMsg(e)),
  });

  const promote = useMutation({
    mutationFn: (p: Playbook) => api.promotePlaybook(p.id),
    onSuccess: (r) => {
      if (!r.promoted) {
        onError(r.error || "promote failed");
        return;
      }
      invalidate(); // the skill now also reads from the commons tier
    },
    onError: (e) => onError(errMsg(e)),
  });
  const promotingId = promote.isPending ? promote.variables?.id : undefined;

  // Unshare = forget from the commons (the inverse of promote). Confirmed, since it
  // affects every agent on the box. A private copy of the skill (if any) is untouched.
  const unshare = useMutation({
    mutationFn: (p: Playbook) => api.forgetPlaybook(p.id),
    onSuccess: (r) => {
      if (!r.forgotten) {
        onError(r.error || "unshare failed");
        return;
      }
      invalidate();
    },
    onError: (e) => onError(errMsg(e)),
  });

  // Delete removes one known row, so patch the cached list directly rather than refetch.
  const del = useMutation({
    mutationFn: (p: Playbook) => api.deletePlaybook(p.id),
    onSuccess: (r, p) => {
      if (!r.deleted) {
        onError(r.error || "delete failed");
        return;
      }
      qc.setQueryData<{ enabled: boolean; playbooks: Playbook[] }>(queryKeys.playbooks, (old) =>
        old ? { ...old, playbooks: old.playbooks.filter((x) => x.id !== p.id) } : old,
      );
      // A `user_facing` playbook IS a /slash command, so deleting one has to retire the row
      // as well as the list — the save path above already does this at :201, and the delete
      // path skipping it is the asymmetry. It matters more since the command list became a
      // SHARED query: it used to self-heal because every ChatSessionSlot refetched on mount,
      // and now an already-open composer would keep offering a command the server no longer
      // resolves until the staleTime lapsed.
      void invalidateChatCommands(qc);
    },
    onError: (e) => onError(errMsg(e)),
  });

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return playbooks;
    return playbooks.filter(
      (p) =>
        p.name.toLowerCase().includes(q) ||
        p.description.toLowerCase().includes(q) ||
        p.tools_used.some((t) => t.toLowerCase().includes(q)),
    );
  }, [playbooks, query]);

  const pinned = filtered.filter((p) => p.source === "disk").length;
  const learned = filtered.length - pinned;
  // Tier is present only when the index is layered (commons ∪ private). When it
  // is, surface a commons count so the operator sees the shared library at a glance.
  const layered = playbooks.some((p) => p.tier);
  const fromCommons = filtered.filter((p) => p.tier === "commons").length;

  return (
    <>
      <PanelHeader
        title="Skills"
        kicker={`Step-by-step guides the agent can follow · ${pinned} pinned · ${learned} learned${layered ? ` · ${fromCommons} shared` : ""}`}
        actions={
          <>
            {/* Skill sharing tier + the box commons location — set right where you manage
                skills (ADR 0048: the canonical editor for the Capabilities sharing knobs). */}
            <QuickSetting keys={["skills.scope", "commons.path"]} title="Skill sharing" label="Sharing" icon={<Share2 size={16} />} />
            {enabled ? (
              <Button
                icon
                variant="ghost"
                type="button"
                onClick={openCreate}
                title="Author a new skill"
                data-testid="playbook-new"
              >
                <Plus size={16} />
              </Button>
            ) : null}
            <RefreshButton onClick={invalidate} busy={isFetching} />
          </>
        }
      />

      <div className="stage-body">
        {restartNeeded ? (
          <Alert status="warning">
            Skills will turn on after a restart.
            <RestartNow labels={["Skills"]} onRestarted={() => setRestartNeeded(false)} />
          </Alert>
        ) : null}
        <Input
          className="playbook-search"
          type="search"
          placeholder="Search skills (name, description, tools)…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />

        {!enabled ? (
          <Empty title="Skills are off." action={
            <Button onClick={() => turnOn.mutate()} loading={turnOn.isPending} disabled={turnOn.isPending || restartNeeded}>
              Turn on
            </Button>
          } />
        ) : filtered.length === 0 ? (
          playbooks.length === 0 ? (
            <Empty
              title="No skills yet"
              description="Write one, or the agent can save one after a run."
              action={<Button onClick={openCreate}>New skill</Button>}
            />
          ) : (
            <Empty>No skills match your search.</Empty>
          )
        ) : (
          <ul className="playbook-list">
            {filtered.map((p) => (
              <li key={p.id} className="playbook-card">
                <>
                    <div className="playbook-main">
                      <div className="playbook-title">
                        <SourceBadge p={p} />
                        {p.tier === "commons" ? (
                          <span title="Shared — every agent on this computer can read it">
                            <Badge status="neutral">
                              <Library size={12} /> Shared
                            </Badge>
                          </span>
                        ) : p.tier === "private" ? (
                          <span title="Private to this agent — share it with every agent on this computer">
                            <Badge status="neutral">private</Badge>
                          </span>
                        ) : null}
                        {p.user_facing ? (
                          <span title={`Invokable as /${p.slash || p.name}`}>
                            <Badge status="neutral">/{p.slash || p.name}</Badge>
                          </span>
                        ) : null}
                        {p.user_only ? (
                          <span title="Hidden from the agent — an operator /slash command only">
                            <Badge status="warning">user-only</Badge>
                          </span>
                        ) : null}
                        <strong>{p.name}</strong>
                      </div>
                      <p className="playbook-desc">{p.description}</p>
                      {p.tools_used.length ? (
                        <div className="playbook-tools">
                          {p.tools_used.map((t) => (
                            <code key={t}>{t}</code>
                          ))}
                        </div>
                      ) : null}
                    </div>
                    <div className="playbook-meta">
                      <span title="confidence">conf {Math.round((p.confidence ?? 1) * 100)}%</span>
                      <span title="last used">used {ago(p.last_used)}</span>
                      {p.tier === "private" ? (
                        <Button
                          type="button"
                          icon
                          variant="ghost"
                          title="Share with every agent on this computer"
                          onClick={() => promote.mutate(p)}
                          loading={promotingId === p.id}
                          data-testid={`playbook-promote-${p.id}`}
                        >
                          <ArrowUpToLine size={14} />
                        </Button>
                      ) : null}
                      {isEditable(p) ? (
                        <>
                          <Button
                            type="button"
                            icon
                            variant="ghost"
                            title="Edit skill"
                            onClick={() => startEdit.mutate(p)}
                            data-testid={`playbook-edit-${p.id}`}
                          >
                            <Pencil size={14} />
                          </Button>
                          <Button
                            type="button"
                            icon
                            variant="danger"
                            title="Delete skill"
                            onClick={() => setPending(p)}
                            data-testid={`playbook-delete-${p.id}`}
                          >
                            <Trash2 size={14} />
                          </Button>
                        </>
                      ) : p.tier === "commons" ? (
                        <Button
                          type="button"
                          icon
                          variant="ghost"
                          title="Stop sharing — other agents on this computer won't read it"
                          onClick={() => setForgetPending(p)}
                          data-testid={`playbook-forget-${p.id}`}
                        >
                          <ArrowDownFromLine size={14} />
                        </Button>
                      ) : (
                        <span className="playbook-readonly" title="Bundled skill — read-only here">
                          read-only
                        </span>
                      )}
                    </div>
                </>
              </li>
            ))}
          </ul>
        )}
      </div>

      <ConfirmDialog
        open={pending !== null}
        title="Delete skill?"
        confirmLabel="Delete"
        destructive
        onConfirm={() => {
          if (pending) del.mutate(pending);
          setPending(null);
        }}
        onClose={() => setPending(null)}
      >
        {pending
          ? `Remove "${pending.name}"${pending.origin === "user" ? " — its saved file is deleted too." : "."}`
          : undefined}
      </ConfirmDialog>

      <ConfirmDialog
        open={forgetPending !== null}
        title="Unshare this skill?"
        confirmLabel="Unshare"
        destructive
        onConfirm={() => {
          if (forgetPending) unshare.mutate(forgetPending);
          setForgetPending(null);
        }}
        onClose={() => setForgetPending(null)}
      >
        {forgetPending
          ? `"${forgetPending.name}" will no longer be shared — no other agent on this computer will read it. A private copy (if any) is kept.`
          : undefined}
      </ConfirmDialog>

      {/* Author / edit a skill in a modal — keeps the list intact instead of taking
          over the panel. One form for both; the title + save label adapt. */}
      <Dialog
        open={adding || editingId !== null}
        onClose={cancelForm}
        title={editingId !== null ? "Edit skill" : "New skill"}
        width="min(640px, 94vw)"
        className="skill-dialog"
        padding="roomy"
      >
        <SkillForm
          draft={draft}
          setDraft={setDraft}
          onSave={() => saveSkill.mutate()}
          onCancel={cancelForm}
          saving={saveSkill.isPending}
          saveLabel={editingId !== null ? "Save changes" : "Create skill"}
        />
      </Dialog>
    </>
  );
}

export function PlaybooksSurface() {
  return (
    <StagePanel label="skills" testId="playbooks-surface">
      <PlaybooksBody />
    </StagePanel>
  );
}
