import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { Connection, NodeProps, ReactFlowProps } from "@xyflow/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api } from "../lib/api";
import type { WorkflowRecipe } from "../lib/types";
import { DagCanvas } from "./DagCanvas";
import type { BuilderStep } from "./builderOps";
import { WorkflowBuilder } from "./WorkflowBuilder";

// Geometry and dragging belong to React Flow. Exercise the application's
// renderer and event handlers at that boundary, using real DS nodes.
let flow: ReactFlowProps;
vi.mock("@xyflow/react", () => ({
  Position: { Left: "left", Right: "right" },
  useUpdateNodeInternals: () => updateInternals,
  Handle: ({ id, type }: { id: string; type: string }) => <span data-handle-id={id} data-handle-type={type} />,
  Background: () => null,
  Controls: () => null,
  ReactFlow: (props: ReactFlowProps) => {
    flow = props;
    const Node = props.nodeTypes!.step;
    return <>{props.nodes!.map((node) => <Node key={node.id} {...node as unknown as NodeProps} />)}</>;
  },
}));
const updateInternals = () => {};
vi.mock("@protolabsai/ui/overlays", async (original) => ({
  ...await original<object>(), useToast: () => () => {},
}));

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let container: HTMLDivElement;
let root: Root;
const step = (id: string, extra: Partial<BuilderStep> = {}): BuilderStep => ({
  id, subagent: "researcher", prompt: "Research", gate: false, dependsOn: [], ...extra,
});
const steps = [
  step("research", { gate: true, outputs: [{ name: "notes", type: "text" }, { name: "score", type: "json" }] }),
  step("compute", { kind: "code", code: "print(1)", inputs: { score: "{{steps.research.outputs.score}}" } }),
  step("check", { kind: "condition", expr: "1 > 0", dependsOn: ["compute"] }),
  step("publish", { when: { step: "check", is: true } }),
];
const connection = (source: string, target: string, sourceHandle = "header"): Connection => ({
  source, target, sourceHandle, targetHandle: "input",
});

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function renderCanvas(items = steps) {
  const callbacks = { onSelect: vi.fn(), onConnect: vi.fn(), onDisconnect: vi.fn(), onMove: vi.fn(), onCycleRefused: vi.fn() };
  act(() => root.render(<DagCanvas steps={items} focusIndex={0} stepFlags={[{ error: true }]} {...callbacks} />));
  return callbacks;
}

it("renders native selectable kind nodes, metadata, gates, typed ports and input anchors", () => {
  const callbacks = renderCanvas();
  expect([...container.querySelectorAll(".pl-flownode__kind")].map((n) => n.textContent)).toEqual(["AI", "PY", "IF", "AI"]);
  const research = container.querySelector<HTMLButtonElement>('button[aria-label="research — has errors, subagent step, human gate"]')!;
  expect(research.getAttribute("aria-pressed")).toBe("true");
  expect(research.querySelector('.pl-flownode__footer-text')?.textContent).toBe("Has errors");
  expect(research.querySelector('[data-port-anchor="notes"]')?.getAttribute("data-port-type")).toBe("text");
  expect(research.querySelector('[data-port-anchor="score"]')?.getAttribute("data-port-type")).toBe("json");
  expect(container.querySelector('[data-port-anchor="true"]')).not.toBeNull();
  expect(container.querySelector('[data-port-anchor="false"]')).not.toBeNull();
  expect(container.querySelectorAll('[data-handle-id="input"]')).toHaveLength(4);
  expect(container.textContent).toContain("python · execute_code");
  expect(container.querySelector('[data-kind="condition"] .pl-flownode__meta--mono')?.textContent).toBe("1 > 0");
  expect(container.textContent).toContain("researcher · when check is true");
  act(() => container.querySelector<HTMLButtonElement>('button[aria-label="compute, code step"]')!.click());
  expect(callbacks.onSelect).toHaveBeenCalledWith(1);
});

it("draws semantic edges from their ports and describes them in a hidden Connections list", () => {
  const callbacks = renderCanvas();
  const [data, order, branch] = flow.edges!;
  expect(data).toMatchObject({ sourceHandle: "output:score", deletable: false, style: { stroke: "var(--pl-color-fg-muted)" } });
  expect(data.style?.strokeDasharray).toBeUndefined();
  expect(order).toMatchObject({ sourceHandle: "header", style: { strokeDasharray: "5 4", stroke: "var(--pl-color-fg-subtle)" } });
  expect(branch).toMatchObject({ sourceHandle: "branch:true", label: "true", labelStyle: { fontFamily: "var(--pl-font-mono)" } });
  const list = container.querySelector<HTMLElement>('ul[aria-label="Connections"]')!;
  expect([...list.children].map((li) => li.textContent)).toEqual([
    "compute reads steps.research.outputs.score", "check runs after compute", "publish runs when check is true",
  ]);
  expect(list.style.clipPath).toBe("inset(50%)");
  act(() => flow.onEdgesChange!([{ type: "remove", id: data.id }, { type: "remove", id: branch.id }]));
  expect(callbacks.onDisconnect.mock.calls).toEqual([["check", "publish", "branch"]]);
});

it("refuses transitive cycles through data and branch edges and ignores missing endpoints", () => {
  const callbacks = renderCanvas();
  act(() => {
    flow.onConnect!(connection("publish", "research"));
    flow.onConnect!(connection("publish", "check"));
    flow.onConnect!(connection("research", "research"));
    flow.onConnect!(connection("missing", "research"));
  });
  expect(callbacks.onCycleRefused).toHaveBeenCalledTimes(2);
  expect(callbacks.onConnect).not.toHaveBeenCalled();
});

it.each([true, false])("saves a %s branch drop, preserves recipe fields, then removes the branch and saves an order drop", async (branch) => {
  const save = vi.spyOn(api, "saveWorkflow").mockResolvedValue({ saved: true, name: "example" });
  vi.spyOn(api, "validateWorkflow").mockResolvedValue({ errors: [] });
  const initial: WorkflowRecipe = {
    name: "example",
    steps: steps.map(({ dependsOn, gate, ...s }) => ({ ...s, depends_on: dependsOn, gate: gate ? "human" : undefined })),
  };
  act(() => root.render(<WorkflowBuilder initial={initial} subagents={["researcher"]} onSaved={() => {}} onCancel={() => {}} />));
  act(() => flow.onConnect!(connection("check", "compute", `branch:${branch}`)));
  // check already depends on compute: this drop must not change the recipe.
  act(() => flow.onConnect!(connection("check", "publish", `branch:${branch}`)));
  const saveButton = () => [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Save changes")!;
  await act(async () => saveButton().click());
  const saved = save.mock.calls[0][0] as WorkflowRecipe;
  expect(saved.steps[3].when).toEqual({ step: "check", is: branch });
  expect(saved.steps[3].depends_on).toContain("check");
  expect(saved.steps[1].when).toBeUndefined();
  expect(saved.steps[0].outputs).toEqual(initial.steps[0].outputs);
  expect(saved.steps[1].code).toBe("print(1)");
  expect(saved.steps[2].expr).toBe("1 > 0");
  const edge = flow.edges!.find((e) => e.target === "publish")!;
  act(() => flow.onEdgesChange!([{ type: "remove", id: edge.id }]));
  act(() => flow.onConnect!(connection("research", "publish", "output:notes")));
  await act(async () => saveButton().click());
  const updated = save.mock.calls[1][0] as WorkflowRecipe;
  expect(updated.steps[3].when).toBeUndefined();
  expect(updated.steps[3].depends_on).toEqual(["check", "research"]);
});
