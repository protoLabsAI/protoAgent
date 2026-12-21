import "./identity.css";

import { Input, Textarea } from "@protolabsai/ui/forms";
import { Button } from "@protolabsai/ui/primitives";
import { useToast } from "@protolabsai/ui/overlays";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { useEffect, useState } from "react";
import { Eye, Pencil, Save } from "lucide-react";

import { PanelHeader } from "@protolabsai/ui/navigation";
import { Markdown } from "../chat/LazyMarkdown";
import { SoulHistoryButton } from "./SoulHistory";
import { api } from "../lib/api";
import { queryKeys } from "../lib/queries";

// Agent → Identity: who this agent is. The SOUL.md (persona) renders as Markdown by default and
// fills the panel; "Edit" flips it to a raw textarea. Saving routes the name through the canonical
// settings cascade (POST /api/settings — the same path every other field uses; `identity.name` is
// ui_hidden in the schema so this panel stays its single editor) and writes SOUL.md via POST
// /api/config, then hot-reloads. It does NOT touch `identity.operator` — that's owned solely by the
// Operator & access panel; echoing a cached copy here used to clobber fresh edits made there.

export function IdentityPanel() {
  const qc = useQueryClient();
  const toast = useToast();
  const { data, isLoading } = useQuery({ queryKey: ["config"], queryFn: () => api.config() });

  const [name, setName] = useState("");
  const [soul, setSoul] = useState("");
  const [seeded, setSeeded] = useState(false);
  const [editing, setEditing] = useState(false); // default: rendered Markdown

  useEffect(() => {
    if (data && !seeded) {
      setName(data.config?.identity?.name || "");
      setSoul(data.soul || "");
      setSeeded(true);
    }
  }, [data, seeded]);

  const baseName = data?.config?.identity?.name || "";
  const baseSoul = data?.soul || "";
  const dirty = seeded && (name.trim() !== baseName || soul !== baseSoul);

  // An archetype seeds the persona once. Let existing Engineers review the new
  // pairing behavior without rewriting custom instructions during an upgrade.
  const engineer = data?.config?.plugins?.enabled?.includes("engineer") ?? false;
  const preset = useQuery({
    queryKey: ["soul-preset", "engineer"],
    queryFn: () => api.soulPreset("engineer"),
    enabled: engineer,
  });

  const save = useMutation({
    mutationFn: async () => {
      // Name → the canonical schema cascade; SOUL (not a schema field) → /api/config with a null
      // config so nothing else in the config doc is touched. Only write what actually changed.
      const results = [];
      if (name.trim() !== baseName) {
        const renamed = await api.saveSettings({ "identity.name": name.trim() });
        if (!renamed.ok) return { ok: false, messages: renamed.messages ?? [] };
        results.push(renamed);
      }
      if (soul !== baseSoul) results.push(await api.applyConfig(null, soul));
      // Both endpoints report a REFUSED save as `{ok:false, messages}` with a 200 — a failed
      // reload rolls the write back on the server, leaving disk and the running agent on the
      // old identity. This panel used to ignore that and toast "Identity saved · Agent
      // reloaded" regardless, so a rolled-back rename read as a console bug ("I renamed it
      // and nothing changed"). Every other settings panel checks `ok`; so does this one now.
      return {
        ok: results.every((r) => r.ok),
        messages: results.flatMap((r) => r.messages ?? []),
      };
    },
    onSuccess: (r) => {
      if (!r.ok) {
        toast({ tone: "error", title: "Save failed", message: r.messages.join(" · ") || "Check the server log." });
        return;
      }
      toast({ tone: "success", title: "Personality saved", message: r.messages.join(" · ") || "Agent reloaded." });
    },
    // A rename can succeed even if the subsequent persona write fails.
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ["config"] });
      qc.invalidateQueries({ queryKey: queryKeys.runtime });
      // The agent switcher / header label reads the HUB's fleet list, which the server
      // restamps from this identity — refresh it so a rename lands without waiting out the
      // switcher's 3s poll.
      qc.invalidateQueries({ queryKey: queryKeys.fleet });
      qc.invalidateQueries({ queryKey: queryKeys.settings });
    },
    onError: () => toast({ tone: "error", title: "Save failed", message: "Check the server log." }),
  });

  // A version restore re-writes SOUL.md out-of-band (through the same cascade a Save uses), so pull
  // the fresh config and re-seed the editor to the restored persona. Only re-seed when the field is
  // clean — an unsaved draft in the textarea shouldn't be clobbered by someone hitting Restore.
  const handleRestored = async () => {
    const fresh = await qc.fetchQuery({ queryKey: ["config"], queryFn: () => api.config() });
    if (!dirty) {
      setName(fresh.config?.identity?.name || "");
      setSoul(fresh.soul || "");
      setEditing(false);
    }
    qc.invalidateQueries({ queryKey: queryKeys.runtime });
  };

  return (
    <section className="panel stage-panel">
      <PanelHeader
        title="Personality"
        kicker="Name and persona"
        actions={
          <Button
            variant="primary"
            type="button"
            disabled={!dirty || save.isPending}
            onClick={() => save.mutate()}
            data-testid="identity-save"
          >
            <Save size={15} /> {save.isPending ? "Saving…" : "Save"}
          </Button>
        }
      />
      <div className="stage-body identity-body">
        {isLoading || !seeded ? (
          <p className="muted">Loading…</p>
        ) : (
          <>
            <label className="field">
              <span>Agent name</span>
              <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="my-agent" data-testid="identity-name" />
            </label>
            {/* No "what saving does" hint here: the copy names no file or internal mechanism.
                Save success/failure is reported via toast, not an inline strip. */}
            <div className="field soul-field">
              <div className="soul-head">
                <span>Persona</span>
                <div className="soul-head-actions">
                  <SoulHistoryButton onRestored={handleRestored} />
                  <Button variant="ghost" type="button" onClick={() => setEditing((e) => !e)} data-testid="identity-soul-toggle">
                    {editing ? <><Eye size={14} /> Preview</> : <><Pencil size={14} /> Edit</>}
                  </Button>
                </div>
              </div>
              {engineer && preset.data?.content && preset.data.content.trim() !== baseSoul.trim() && (
                <div>
                  <Button variant="ghost" size="sm" disabled={save.isPending || (soul !== baseSoul && soul !== preset.data.content)}
                    onClick={() => {
                      setSoul(soul === baseSoul ? preset.data.content : baseSoul);
                      setEditing(false);
                    }}>
                    {soul === baseSoul ? "Preview Engineer preset" : "Restore current persona"}
                  </Button>
                </div>
              )}
              {editing ? (
                <Textarea
                  value={soul}
                  onChange={(e) => setSoul(e.target.value)}
                  spellCheck={false}
                  placeholder="# You are …"
                  data-testid="identity-soul"
                  className="soul-textarea"
                  style={{ fontFamily: "var(--pl-font-mono)", fontSize: "var(--pl-font-size-sm)", lineHeight: 1.5 }}
                />
              ) : (
                <div className="soul-preview markdown-body" data-testid="identity-soul-preview" onDoubleClick={() => setEditing(true)}>
                  <Markdown>{soul.trim() || "No persona yet. Select **Edit** to write one."}</Markdown>
                </div>
              )}
            </div>
          </>
        )}
      </div>
    </section>
  );
}
