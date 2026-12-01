// Pure builder operations (S3) — separated from the component so the reorder
// semantics are unit-testable without mounting the editor.

export type BuilderStep = {
  id: string;
  subagent: string;
  prompt: string;
  dependsOn: string[];
  gate: boolean;
  kind?: "subagent" | "code" | "condition";
  code?: string;
  inputs?: Record<string, string>;
  expr?: string;
  outputs?: { name: string; type: "text" | "json" }[];
  when?: { step: string; is: boolean };
  /** Canvas position, persisted on the step's unmanaged `ui` key. */
  ui?: { x: number; y: number };
};

export type StudioEdge = {
  source: string;
  target: string;
  kind: "data" | "order" | "branch";
  port?: string;
  label?: string;
};

/** Derive semantic edges without modifying the recipe or requiring resolved sources. */
export function deriveEdges(steps: BuilderStep[]): StudioEdge[] {
  const edges: StudioEdge[] = [];
  const dataKeys = new Set<string>();
  for (const step of steps) {
    const target = step.id;
    const connected = new Set<string>();
    const templates = [step.prompt];
    if (step.kind === "code") templates.push(...Object.values(step.inputs ?? {}));
    if (step.kind === "condition") templates.push(step.expr ?? "");
    for (const template of templates) {
      const refs = /\{\{\s*steps\.([a-zA-Z0-9_.-]+?)\.(?:outputs\.([a-zA-Z0-9_-]+)|output)\s*\}\}/g;
      for (const match of template.matchAll(refs)) {
        const [, source, port] = match;
        const key = JSON.stringify([source, target, port]);
        connected.add(source);
        if (dataKeys.has(key)) continue;
        dataKeys.add(key);
        edges.push({ source, target, kind: "data", port });
      }
    }
    if (step.when) {
      const port = String(step.when.is);
      edges.push({ source: step.when.step, target, kind: "branch", port, label: port });
      connected.add(step.when.step);
    }
    for (const source of step.dependsOn) {
      if (!connected.has(source)) {
        edges.push({ source, target, kind: "order" });
        connected.add(source);
      }
    }
  }
  return edges;
}

/** Screen-reader description of the relationship represented by an edge. */
export function edgeSentence(e: StudioEdge): string {
  switch (e.kind) {
    case "data":
      return `${e.target} reads steps.${e.source}.${e.port === undefined ? "output" : `outputs.${e.port}`}`;
    case "branch":
      return `${e.target} runs when ${e.source} is ${e.port}`;
    case "order":
      return `${e.target} runs after ${e.source}`;
  }
}

/** A step id not already taken: `base-copy`, then `base-copy2`, `base-copy3`… */
export function uniqueStepId(steps: BuilderStep[], base: string): string {
  const taken = new Set(steps.map((s) => s.id.trim()));
  const stem = `${base.trim() || "step"}-copy`;
  if (!taken.has(stem)) return stem;
  let n = 2;
  while (taken.has(`${stem}${n}`)) n += 1;
  return `${stem}${n}`;
}

/** Ids of every step that (transitively) depends on `id` — offering one of
 * these as an "after:" target would create a cycle, so the editor hides them. */
export function downstreamOf(steps: BuilderStep[], id: string): Set<string> {
  const edges = deriveEdges(steps);
  const out = new Set<string>();
  let grew = true;
  while (grew) {
    grew = false;
    for (const edge of edges) {
      if (out.has(edge.target)) continue;
      if (edge.source === id || out.has(edge.source)) {
        out.add(edge.target);
        grew = true;
      }
    }
  }
  return out;
}

/** Ids of every step `id` (transitively) depends on — the ancestors whose
 * outputs are actually resolved by the time this step runs. The insert-variable
 * menu offers only these (a non-upstream `{{steps.x.output}}` renders empty). */
export function upstreamOf(steps: BuilderStep[], id: string): Set<string> {
  const byId = new Map(steps.map((s) => [s.id.trim(), s]));
  const out = new Set<string>();
  const queue = [...(byId.get(id)?.dependsOn ?? [])];
  while (queue.length) {
    const dep = queue.pop()!;
    if (out.has(dep)) continue;
    out.add(dep);
    queue.push(...(byId.get(dep)?.dependsOn ?? []));
  }
  return out;
}
