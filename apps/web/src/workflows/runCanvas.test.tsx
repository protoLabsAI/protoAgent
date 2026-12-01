import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { NodeProps, ReactFlowProps } from "@xyflow/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api } from "../lib/api";
import { queryKeys } from "../lib/queries";
import type { WorkflowRecipe, WorkflowRunRecord } from "../lib/types";
import type { BuilderStep } from "./builderOps";
import { DagCanvas, RunCanvas } from "./DagCanvas";
import { stepViews } from "./RunTimeline";
import { WorkflowBuilder } from "./WorkflowBuilder";

// Geometry belongs to React Flow; render the app's node renderer + capture edges.
let flow: ReactFlowProps;
vi.mock("@xyflow/react", () => ({
  Position: { Left: "left", Right: "right" },
  useUpdateNodeInternals: () => () => {},
  Handle: ({ id, type }: { id: string; type: string }) => <span data-handle-id={id} data-handle-type={type} />,
  Background: () => null,
  Controls: () => null,
  ReactFlow: (props: ReactFlowProps) => {
    flow = props;
    const types = props.nodeTypes!;
    return <>{props.nodes!.map((node) => {
      const Node = types[node.type!];
      return <Node key={node.id} {...node as unknown as NodeProps} />;
    })}</>;
  },
}));
vi.mock("@protolabsai/ui/overlays", async (original) => ({
  ...await original<object>(), useToast: () => () => {},
}));

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let container: HTMLDivElement;
let root: Root;
let client: QueryClient;

const startedAt = new Date(Date.now() - 3_000).toISOString();
const record: WorkflowRunRecord = {
  run_id: "run-1", recipe_name: "review", inputs: {}, status: "paused", pending_step: "approve",
  steps: [
    { id: "research", subagent: "researcher", depends_on: [] },
    { id: "draft", subagent: "writer", depends_on: ["research"] },
    { id: "lint", subagent: "", depends_on: ["research"] },
    { id: "approve", subagent: "writer", depends_on: ["research"], gate: "human" },
    { id: "publish", subagent: "writer", depends_on: ["research"] },
    { id: "later", subagent: "writer", depends_on: ["draft"] },
  ],
  step_outputs: { research: "raw research text", lint: "Traceback: boom" },
  step_meta: {
    research: { status: "done", seconds: 41.2 },
    draft: { status: "running", started_at: startedAt },
    lint: { status: "failed", seconds: 2 },
    publish: { status: "skipped" },
  },
  failed: ["lint"],
  skipped: ["publish"],
  step_structured_outputs: { research: { summary: "three findings", score: { value: 7 } } },
};
const step = (id: string, extra: Partial<BuilderStep> = {}): BuilderStep => ({
  id, subagent: "writer", prompt: "", gate: false, dependsOn: [], ...extra,
});
const recipeSteps: BuilderStep[] = [
  step("research", { subagent: "researcher", prompt: "Research {{inputs.topic}} deeply" }),
  step("draft", { prompt: "Draft from {{steps.research.outputs.summary}}" }),
  step("lint", { kind: "code", code: "print(1)" }),
  step("approve", { gate: true, prompt: "Ship it" }),
  step("publish", { when: { step: "research", is: false } }),
  step("later"),
];

const snapshot: WorkflowRunRecord = {
  ...record,
  steps: record.steps.map((rs) => {
    const source = recipeSteps.find((s) => s.id === rs.id)!;
    return { ...source, ...rs, gate: rs.gate };
  }),
};

function stubMotion(reduced: boolean) {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: reduced && query.includes("reduce"), media: query,
    addEventListener: () => {}, removeEventListener: () => {},
  }));
}

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  stubMotion(false);
  client = new QueryClient({ defaultOptions: { queries: { enabled: false, retry: false } } });
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  client.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function renderRun(rec: WorkflowRunRecord = snapshot) {
  client.setQueryData(queryKeys.workflowRun(rec.run_id), rec);
  client.setQueryData(queryKeys.workflowRuns, {
    runs: [{ run_id: rec.run_id, recipe_name: rec.recipe_name, paused_step: "approve", prompt: "Ship it (rendered)" }],
  });
  await act(async () => root.render(
    <QueryClientProvider client={client}><RunCanvas runId={rec.run_id} /></QueryClientProvider>,
  ));
}
const node = (id: string) => container.querySelector<HTMLElement>(`[data-step-id="${id}"]`)!;
const card = (id: string) => node(id).querySelector<HTMLButtonElement>(".pl-flownode")!;
const inspector = () => container.querySelector<HTMLElement>('[aria-label="Step inspector"]')!;
const edgeInto = (target: string) => flow.edges!.find((edge) => edge.target === target)!;

it("announces build errors and shows visible error text, clearing both when valid", async () => {
  for (const error of [true, false]) {
    await act(async () => root.render(
      <DagCanvas steps={[step("fetch")]} focusIndex={null} stepFlags={[{ error }]}
        onSelect={() => {}} onConnect={() => {}} onDisconnect={() => {}}
        onMove={() => {}} onCycleRefused={() => {}} />,
    ));
    const button = card("fetch");
    expect(/has errors/i.test(button.getAttribute("aria-label")!)).toBe(error);
    const footer = button.querySelector<HTMLElement>(".pl-flownode__footer-text");
    if (error) {
      expect(footer?.textContent).toBe("Has errors");
      expect(footer?.hidden).toBe(false);
      expect(footer?.getAttribute("aria-label")).toBeNull();
    } else {
      expect(footer).toBeNull();
      expect(button.textContent).not.toMatch(/has errors/i);
    }
  }
});

it("styles every node by run status with its footer, and never styles skipped as an error", async () => {
  await renderRun();
  expect(card("research").className).toContain("pl-flownode--done");
  expect(node("research").textContent).toContain("done · 41.2s");
  expect(card("draft").className).toContain("pl-flownode--running");
  expect(node("draft").querySelector(".pl-flownode__timing")?.textContent).toMatch(/^\d+\.\ds$/);
  expect(card("lint").className).toContain("pl-flownode--failed");
  expect(card("approve").className).toContain("pl-flownode--gated");
  expect(card("later").getAttribute("data-status")).toBe("queued");

  const skipped = card("publish");
  expect(skipped.className).toContain("pl-flownode--skipped");
  expect(skipped.className).not.toMatch(/failed|error/);
  expect(skipped.querySelector(".pl-dot--error")).toBeNull();
  expect(node("publish").querySelector(".pl-flownode__footer")?.textContent).toBe("skipped");

  // The accessible name carries the status; the canvas is read-only.
  expect(container.querySelector('button[aria-label="approve, subagent step, human gate, gated"]')).not.toBeNull();
  expect(container.querySelector('button[aria-label="publish, subagent step, skipped"]')).not.toBeNull();
  expect(flow.nodesDraggable).toBe(false);
  expect(flow.nodesConnectable).toBe(false);
  expect(flow.onConnect).toBeUndefined();

  expect(edgeInto("publish").style).toMatchObject({ strokeDasharray: "2 4", stroke: "var(--pl-color-fg-subtle)" });
  expect(edgeInto("draft").style).toMatchObject({ stroke: "var(--pl-color-accent)" });
  expect(edgeInto("approve").style).toMatchObject({ stroke: "var(--pl-color-accent)" });
  expect(edgeInto("later").style?.stroke).not.toBe("var(--pl-color-accent)");
});

it("opens the inspector on the gated step and Approve resumes in the background", async () => {
  const resume = vi.spyOn(api, "resumeWorkflowBackground").mockResolvedValue({} as never);
  await renderRun();
  const panel = inspector();
  expect(panel.getAttribute("aria-live")).toBe("polite");
  expect(panel.querySelector("strong")?.textContent).toBe("approve");
  expect(panel.querySelector(".pl-badge--warning")?.textContent).toBe("gated");
  expect(panel.textContent).toContain("Ship it (rendered)");
  const approve = [...panel.querySelectorAll("button")].find((b) => b.textContent?.includes("Approve"))!;
  await act(async () => approve.click());
  expect(resume).toHaveBeenCalledWith("run-1", { action: "approve" });
});

it("opens the inspector on a failed step when nothing is gated", async () => {
  await renderRun({ ...snapshot, status: "failed", pending_step: null });
  expect(inspector().querySelector("strong")?.textContent).toBe("lint");
  expect(inspector().querySelector(".pl-badge--error")).not.toBeNull();
  expect(inspector().querySelector('[aria-label="code"]')?.textContent).toBe("print(1)");
  expect(inspector().textContent).toContain("Traceback: boom");
});

it("shows one output block per structured output, with template references highlighted", async () => {
  await renderRun();
  await act(async () => card("research").click());
  const panel = inspector();
  expect(panel.querySelector(".pl-badge--success")?.textContent).toBe("done");
  const blocks = [...panel.querySelectorAll<HTMLElement>("[data-output]")];
  expect(blocks.map((b) => b.dataset.output)).toEqual(["summary", "score"]);
  expect(blocks[0].querySelector("pre")?.textContent).toBe("three findings");
  expect(JSON.parse(blocks[1].querySelector("pre")!.textContent!)).toEqual({ value: 7 });
  expect(panel.textContent).not.toContain("raw research text");
  const ref = panel.querySelector<HTMLElement>(".run-inspector-ref")!;
  expect(ref.textContent).toBe("{{inputs.topic}}");
  expect(ref.style.color).toBe("var(--pl-color-accent-fg)");
  expect(panel.textContent).toContain("runs when at the start of the run");
});

it("explains a skipped step is not a failure", async () => {
  await renderRun();
  await act(async () => card("publish").click());
  const panel = inspector();
  expect(panel.textContent).toContain("Skipped: the branch was not taken. This is not a failure.");
  expect(panel.textContent).toContain("research is false");
  expect(panel.querySelector(".pl-badge--error")).toBeNull();
});

it("stops the running pulse under prefers-reduced-motion", async () => {
  await renderRun();
  expect(card("draft").querySelector(".pl-dot--pulse")).not.toBeNull();
  expect(card("draft").className).not.toContain("run-node-still");
  act(() => root.unmount());
  root = createRoot(container);
  stubMotion(true);
  await renderRun();
  expect(card("draft").className).toContain("run-node-still");
});

it("takes each step's gate from the run record", async () => {
  await renderRun();
  expect(container.querySelector('button[aria-label="later, subagent step, queued"]')).not.toBeNull();
  expect(container.querySelector('button[aria-label="approve, subagent step, human gate, gated"]')).not.toBeNull();
  await act(async () => card("later").click());
  expect(inspector().textContent).toContain("runs when after draft");
  expect(inspector().textContent).not.toContain("an operator approves");
  await act(async () => card("approve").click());
  expect(inspector().textContent).toContain("an operator approves");
});

it("derives skipped from step_meta or the record's skipped list", () => {
  const views = stepViews({ ...record, step_meta: {}, skipped: ["publish"] });
  expect(views.find((v) => v.id === "publish")?.status).toBe("skipped");
  expect(stepViews({ ...record, skipped: [] }).find((v) => v.id === "publish")?.status).toBe("skipped");
});

it("switches the builder canvas between Build and Run for a saved recipe", async () => {
  const initial: WorkflowRecipe = {
    name: "review", steps: [{ id: "research", subagent: "researcher", prompt: "Edited after the run" }],
  };
  client.setQueryData(queryKeys.workflowRunHistory, {
    runs: [{ run_id: "run-1", recipe_name: "review", status: "paused", steps_total: 6, steps_done: 1, failed: [] }],
  });
  client.setQueryData(queryKeys.workflowRun("run-1"), snapshot);
  await act(async () => root.render(
    <QueryClientProvider client={client}>
      <WorkflowBuilder initial={initial} subagents={["researcher"]} onSaved={() => {}} onCancel={() => {}} />
    </QueryClientProvider>,
  ));
  const group = container.querySelector('[role="group"][aria-label="Canvas mode"]')!;
  const [build, run] = [...group.querySelectorAll("button")];
  expect(build.getAttribute("aria-pressed")).toBe("true");
  expect(container.querySelector('[data-testid="dag-canvas"]')).not.toBeNull();
  const builderButton = (label: string) => [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === label)!;
  await act(async () => builderButton("Code").click());
  await act(async () => builderButton("List view").click());
  expect(container.querySelectorAll('table[aria-label="Steps"] tbody tr')).toHaveLength(2);
  await act(async () => run.click());
  expect(container.querySelector('[aria-label="Add a step"]')).toBeNull();
  expect(builderButton("List view")).toBeUndefined();
  expect(container.querySelector('[data-testid="run-canvas"]')).not.toBeNull();
  expect(container.querySelector('[data-testid="dag-canvas"]')).toBeNull();
  expect(card("draft").className).toContain("pl-flownode--running");
  await act(async () => card("research").click());
  expect(inspector().querySelector('[aria-label="prompt"]')?.textContent).toBe("Research {{inputs.topic}} deeply");
  expect(inspector().textContent).not.toContain("Edited after the run");
  // Legacy records must not borrow missing source from the editor.
  await act(async () => {
    client.setQueryData(queryKeys.workflowRun("run-1"), record);
    // Query observers deliver cache updates on the next task.
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(inspector().querySelector(".run-inspector-source")).toBeNull();
  await act(async () => build.click());
  expect(builderButton("List view").getAttribute("aria-pressed")).toBe("true");
  expect(container.querySelectorAll('table[aria-label="Steps"] tbody tr')).toHaveLength(2);
  expect(container.querySelector<HTMLTextAreaElement>("textarea")?.value).toBe("result = {}");
  await act(async () => builderButton("List view").click());
  expect(container.querySelector('[data-testid="dag-canvas"]')).not.toBeNull();
  expect(container.querySelector('[aria-label="code-copy, code step"]')).not.toBeNull();
});
