import { CodeBlock } from "@protolabsai/ui/ai";
import { Textarea } from "@protolabsai/ui/forms";
import { Tabs } from "@protolabsai/ui/navigation";
import { ConfirmDialog, Dialog, useToast } from "@protolabsai/ui/overlays";
import { Badge, Button, Callout, Card, Empty } from "@protolabsai/ui/primitives";
import { useQuery } from "@tanstack/react-query";
import { Copy, CopyPlus, Download, FolderOpen, Upload, X } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";

import { api } from "../lib/api";
import { errMsg } from "../lib/format";
import { queryKeys } from "../lib/queries";
import type { WorkflowSummary } from "../lib/types";

// Workflows Studio §7 — the Gallery tab (one card per recipe), Import (header action +
// the Gallery's drop zone) and Export (the Studio's recipe toolbar).
//
// Import parses CLIENT-SIDE as JSON only: the console bundles no YAML parser, so a
// .yaml/.yml file is accepted when its text is JSON (JSON is valid YAML) and otherwise
// rejected with a message saying so. Export emits both YAML and JSON (`toYaml` below).

/** Bundled recipes first, then saved; alphabetical within each group. */
export function galleryOrder(workflows: WorkflowSummary[]): WorkflowSummary[] {
  const rank = (w: WorkflowSummary) => (w.source === "saved" ? 1 : 0);
  return [...workflows].sort((a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name));
}

/** `<name>-copy`, or `<name>-copy-2`, `-3`… — the first one no recipe already uses. */
export function uniqueCopyName(name: string, taken: Iterable<string>): string {
  const used = new Set(taken);
  const base = `${name}-copy`;
  if (!used.has(base)) return base;
  let n = 2;
  while (used.has(`${base}-${n}`)) n += 1;
  return `${base}-${n}`;
}

export type ParsedRecipe = { recipe: Record<string, unknown>; error?: undefined } | { recipe?: undefined; error: string };

/** Parse pasted/imported recipe text. JSON only (see the header note). */
export function parseRecipeText(text: string): ParsedRecipe {
  const trimmed = text.trim();
  if (!trimmed) return { error: "Paste a recipe, or choose a file." };
  let value: unknown;
  try {
    value = JSON.parse(trimmed);
  } catch (e) {
    return {
      error: trimmed.startsWith("{")
        ? `Not valid JSON: ${errMsg(e)}`
        : "Only JSON recipes can be imported here — the console has no YAML parser. Convert the recipe to JSON, or drop the YAML file into the workflows directory.",
    };
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return { error: "A recipe must be a JSON object with a name and steps." };
  }
  return { recipe: value as Record<string, unknown> };
}

// --- YAML emitter (export only) ------------------------------------------------------

const YAML_RESERVED = /^(?:true|false|yes|no|on|off|null|y|n|~)$/i;
const YAML_PLAIN = /^[A-Za-z_/][A-Za-z0-9_ ./()'-]*$/;

function yamlString(s: string): string {
  if (s && YAML_PLAIN.test(s) && !s.endsWith(" ") && !YAML_RESERVED.test(s)) return s;
  // JSON's double-quoted strings are valid YAML double-quoted scalars.
  return JSON.stringify(s);
}

/** A block literal (`|-` / `|`) fits multi-line text that has no leading-space first
 *  line, no CR and at most one trailing newline; anything else is quoted. */
function blockLiteral(s: string): { header: string; lines: string[] } | null {
  if (!s.includes("\n") || s.includes("\r") || /^[ \t]/.test(s) || s.endsWith("\n\n")) return null;
  const clip = s.endsWith("\n");
  return { header: clip ? "|" : "|-", lines: (clip ? s.slice(0, -1) : s).split("\n") };
}

function yamlInline(v: unknown): string | null {
  if (v === null || v === undefined) return "null";
  if (typeof v === "boolean" || typeof v === "number") return String(v);
  if (typeof v === "string") return blockLiteral(v) ? null : yamlString(v);
  if (Array.isArray(v)) return v.length ? null : "[]";
  if (typeof v === "object") return Object.keys(v as object).length ? null : "{}";
  return yamlString(String(v));
}

function yamlBlock(v: unknown, depth: number): string[] {
  const pad = "  ".repeat(depth);
  const out: string[] = [];
  const nested = (prefix: string, value: unknown) => {
    const inline = yamlInline(value);
    if (inline !== null) {
      out.push(`${prefix} ${inline}`);
      return;
    }
    const lit = typeof value === "string" ? blockLiteral(value) : null;
    if (lit) {
      out.push(`${prefix} ${lit.header}`);
      for (const line of lit.lines) out.push(line ? `${pad}  ${line}` : "");
      return;
    }
    out.push(prefix);
    out.push(...yamlBlock(value, depth + 1));
  };
  if (Array.isArray(v)) {
    for (const item of v) {
      if (item && typeof item === "object" && !Array.isArray(item) && Object.keys(item).length) {
        // A mapping item: its first key rides the dash line.
        const lines = yamlBlock(item, depth + 1);
        out.push(`${pad}- ${lines[0].slice(pad.length + 2)}`, ...lines.slice(1));
      } else {
        nested(`${pad}-`, item);
      }
    }
  } else if (v && typeof v === "object") {
    for (const [key, value] of Object.entries(v as Record<string, unknown>)) {
      if (value === undefined) continue;
      nested(`${pad}${yamlString(key)}:`, value);
    }
  }
  return out;
}

/** Serialize a JSON-shaped value as block-style YAML (a recipe export). */
export function toYaml(value: unknown): string {
  const inline = yamlInline(value);
  if (inline !== null) return `${inline}\n`;
  return `${yamlBlock(value, 0).join("\n")}\n`;
}

// --- Gallery -------------------------------------------------------------------------

export function WorkflowGallery({
  workflows,
  duplicating,
  onOpen,
  onDuplicate,
  onImportText,
  onImport,
}: {
  workflows: WorkflowSummary[];
  /** Name of the recipe whose duplicate is in flight. */
  duplicating: string | null;
  onOpen: (name: string) => void;
  onDuplicate: (name: string) => void;
  /** A file dropped on (or chosen from) the drop zone, as text. */
  onImportText: (text: string) => void;
  /** Open the import dialog empty, for pasting. */
  onImport: () => void;
}) {
  const ordered = useMemo(() => galleryOrder(workflows), [workflows]);
  const [dragging, setDragging] = useState(false);
  const fileRef = useRef<HTMLInputElement | null>(null);

  const readFile = async (file: File | undefined) => {
    if (file) onImportText(await file.text());
  };

  return (
    <div className="workflow-gallery">
      <div
        className={`workflow-dropzone${dragging ? " workflow-dropzone-active" : ""}`}
        aria-label="Import a recipe: drop a .json, .yaml or .yml file"
        onDragOver={(event) => {
          event.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(event) => {
          event.preventDefault();
          setDragging(false);
          void readFile(event.dataTransfer?.files?.[0]);
        }}
      >
        <Upload size={16} />
        <span>Drop a recipe file here (JSON; YAML files must contain JSON)</span>
        <Button variant="ghost" type="button" onClick={() => fileRef.current?.click()}>
          <FolderOpen size={14} /> Choose file
        </Button>
        <Button variant="ghost" type="button" onClick={onImport}>
          Paste…
        </Button>
        <input
          ref={fileRef}
          type="file"
          hidden
          accept=".json,.yaml,.yml,application/json"
          aria-label="recipe file"
          onChange={(event) => {
            void readFile(event.target.files?.[0]);
            event.target.value = "";
          }}
        />
      </div>

      {!ordered.length ? (
        <Empty title="No recipes yet" description="Import one, or build one in Studio." />
      ) : (
        <div className="workflow-gallery-grid">
          {ordered.map((w) => (
            <Card key={w.name} className="workflow-gallery-card" data-recipe={w.name}>
              <div className="workflow-gallery-head">
                <strong>{w.name}</strong>
                <Badge status={w.source === "saved" ? "info" : "neutral"}>
                  {w.source === "saved" ? (w.overrides_bundled ? "saved · overrides bundled" : "saved") : "bundled"}
                </Badge>
              </div>
              {w.description ? <p className="workflow-desc">{w.description}</p> : null}
              <div className="workflow-gallery-meta">
                <span className="workflow-gallery-steps">
                  {w.steps.length} step{w.steps.length === 1 ? "" : "s"}
                </span>
                {(w.kinds ?? []).map((kind) => (
                  <Badge key={kind}>{kind}</Badge>
                ))}
              </div>
              <div className="panel-actions">
                <Button variant="primary" type="button" onClick={() => onOpen(w.name)}>
                  Open in Studio
                </Button>
                <Button
                  variant="ghost"
                  type="button"
                  onClick={() => onDuplicate(w.name)}
                  loading={duplicating === w.name}
                  disabled={duplicating !== null}
                >
                  {duplicating === w.name ? null : <CopyPlus size={14} />} Duplicate
                </Button>
              </div>
            </Card>
          ))}
        </div>
      )}
    </div>
  );
}

// --- Import --------------------------------------------------------------------------

export function ImportRecipeDialog({
  open,
  initialText,
  workflows,
  onClose,
  onImported,
}: {
  open: boolean;
  initialText: string;
  workflows: WorkflowSummary[];
  onClose: () => void;
  onImported: (name: string) => void;
}) {
  const [text, setText] = useState(initialText);
  const [check, setCheck] = useState<{ text: string; errors: string[] } | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement | null>(null);

  // A fresh open (or a newly dropped file) replaces the draft.
  useEffect(() => {
    if (open) {
      setText(initialText);
      setSaveError(null);
      setConfirming(false);
    }
  }, [open, initialText]);

  const parsed = useMemo(() => parseRecipeText(text), [text]);
  const recipe = parsed.recipe;

  // Server-side validation of the parsed recipe, debounced; a result only counts for
  // the exact text it was computed from, so a stale answer can't enable Save.
  useEffect(() => {
    if (!open || !recipe) return;
    let live = true;
    const timer = setTimeout(() => {
      api.validateWorkflow(recipe).then(
        (r) => live && setCheck({ text, errors: r.errors ?? [] }),
        (e) => live && setCheck({ text, errors: [errMsg(e)] }),
      );
    }, 200);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [open, recipe, text]);

  const current = check && check.text === text ? check : null;
  const valid = Boolean(recipe && current && current.errors.length === 0);
  const name = typeof recipe?.name === "string" ? recipe.name : "";
  const existing = workflows.find((w) => w.name === name) ?? null;

  async function save() {
    if (!recipe || !valid) return;
    setConfirming(false);
    setSaving(true);
    setSaveError(null);
    try {
      const r = await api.saveWorkflow(recipe);
      onImported(r.name || name);
    } catch (e) {
      setSaveError(errMsg(e));
    } finally {
      setSaving(false);
    }
  }

  return (
    <>
      <Dialog
        open={open && !confirming}
        onClose={onClose}
        title="Import workflow"
        footer={
          <>
            <Button type="button" onClick={onClose}>
              Cancel
            </Button>
            <Button
              variant="primary"
              type="button"
              disabled={!valid || saving}
              loading={saving}
              onClick={() => (existing ? setConfirming(true) : void save())}
            >
              Save
            </Button>
          </>
        }
      >
        <div className="workflow-import">
          <p className="workflow-desc">
            Paste a recipe or choose a .json / .yaml / .yml file. JSON only — the console has no YAML parser, so a
            YAML file must contain JSON.
          </p>
          <div className="panel-actions">
            <Button variant="ghost" type="button" onClick={() => fileRef.current?.click()}>
              <FolderOpen size={14} /> Choose file
            </Button>
            <input
              ref={fileRef}
              type="file"
              hidden
              accept=".json,.yaml,.yml,application/json"
              aria-label="recipe file to import"
              onChange={async (event) => {
                const file = event.target.files?.[0];
                event.target.value = "";
                if (file) setText(await file.text());
              }}
            />
          </div>
          <Textarea
            value={text}
            rows={12}
            onChange={(event) => setText(event.target.value)}
            aria-label="recipe text"
            placeholder='{"name": "my-recipe", "steps": [...]}'
          />
          {parsed.error && text.trim() ? (
            <Callout tone="error">{parsed.error}</Callout>
          ) : current && current.errors.length ? (
            <Callout tone="error">
              <ul className="workflow-import-errors">
                {current.errors.map((err) => (
                  <li key={err}>{err}</li>
                ))}
              </ul>
            </Callout>
          ) : valid ? (
            <Callout tone="success">
              {existing ? `Valid — "${name}" already exists; saving asks before overwriting it.` : `Valid — ready to save "${name}".`}
            </Callout>
          ) : null}
          {saveError ? <Callout tone="error">{saveError}</Callout> : null}
        </div>
      </Dialog>
      <ConfirmDialog
        open={open && confirming}
        title={`Overwrite "${name}"?`}
        confirmLabel="Overwrite"
        destructive
        onConfirm={() => void save()}
        onClose={() => setConfirming(false)}
      >
        <p>
          {existing?.source === "bundled"
            ? `A bundled recipe named "${name}" exists. Saving stores your copy, which overrides the bundled one.`
            : `A recipe named "${name}" already exists. Saving replaces it.`}
        </p>
      </ConfirmDialog>
    </>
  );
}

// --- Export --------------------------------------------------------------------------

export function RecipeExport({ name, onClose }: { name: string; onClose: () => void }) {
  const toast = useToast();
  const [format, setFormat] = useState<"yaml" | "json">("yaml");
  const { data, error, isPending } = useQuery({
    queryKey: [...queryKeys.workflows, "recipe", name],
    queryFn: () => api.workflowRecipe(name),
  });
  const text = useMemo(() => {
    if (!data) return "";
    return format === "yaml" ? toYaml(data.recipe) : `${JSON.stringify(data.recipe, null, 2)}\n`;
  }, [data, format]);
  const filename = `${name}.${format === "yaml" ? "yaml" : "json"}`;

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      toast({ tone: "success", message: `Copied ${name} as ${format.toUpperCase()}` });
    } catch (e) {
      toast({ tone: "error", message: `Couldn't copy: ${errMsg(e)}` });
    }
  };
  const download = () => {
    const blob = new Blob([text], { type: format === "yaml" ? "application/yaml" : "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  return (
    <section className="workflow-export" aria-label={`Export ${name}`}>
      <div className="workflow-export-head">
        <strong>Export</strong>
        <Tabs
          variant="segmented"
          active={format}
          onSelect={(id) => setFormat(id === "json" ? "json" : "yaml")}
          ariaLabel="Export format"
          items={[
            { id: "yaml", label: "YAML" },
            { id: "json", label: "JSON" },
          ]}
        />
        <Button icon variant="ghost" type="button" onClick={onClose} title="Close export">
          <X size={14} />
        </Button>
      </div>
      {error ? (
        <Callout tone="error">{errMsg(error)}</Callout>
      ) : isPending ? (
        <p className="workflow-desc">Loading recipe…</p>
      ) : (
        <>
          <CodeBlock code={text} language={format} showCopy={false} />
          <div className="panel-actions">
            <Button variant="ghost" type="button" onClick={() => void copy()}>
              <Copy size={14} /> Copy
            </Button>
            <Button variant="ghost" type="button" onClick={download}>
              <Download size={14} /> Download {filename}
            </Button>
          </div>
        </>
      )}
    </section>
  );
}
