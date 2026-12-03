import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { NodeProps, ReactFlowProps } from "@xyflow/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../lib/api";
import type { WorkflowRecipe } from "../lib/types";
import { WorkflowBuilder } from "./WorkflowBuilder";

vi.mock("@xyflow/react", () => ({
  Position: { Left: "left", Right: "right" },
  useUpdateNodeInternals: () => () => {},
  Handle: () => null, Background: () => null, Controls: () => null,
  ReactFlow: (props: ReactFlowProps) => {
    // The boundary owns viewport conversion; exercise the builder's drop wiring.
    props.onInit?.({ screenToFlowPosition: ({ x, y }: { x: number; y: number }) =>
      ({ x: x / 2, y: y / 2 }) } as Parameters<NonNullable<ReactFlowProps["onInit"]>>[0]);
    const Node = props.nodeTypes!.step;
    return <>{props.nodes!.map((node) => <Node key={node.id} {...node as unknown as NodeProps} />)}</>;
  },
}));
vi.mock("@protolabsai/ui/overlays", async (original) => ({
  ...await original<object>(), useToast: () => () => {},
}));
(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let container: HTMLDivElement;
let root: Root;
const initial: WorkflowRecipe = {
  name: "example", version: 3,
  steps: [{ id: "start", subagent: "researcher", prompt: "Research" }],
};
beforeEach(() => {
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  vi.spyOn(api, "validateWorkflow").mockResolvedValue({ errors: [] });
  vi.spyOn(api, "saveWorkflow").mockResolvedValue({ saved: true, name: "example" });
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});
function render(recipe = initial) {
  act(() => root.render(<WorkflowBuilder initial={recipe} subagents={["researcher"]} onSaved={() => {}} onCancel={() => {}} />));
}
function button(text: string) {
  return [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === text)!;
}
function click(text: string) { act(() => button(text).click()); }
function type(selector: string, value: string) {
  const el = container.querySelector<HTMLInputElement | HTMLTextAreaElement>(selector)!;
  const prototype = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  act(() => {
    Object.getOwnPropertyDescriptor(prototype, "value")!.set!.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
function select(label: string, value: string) {
  const trigger = container.querySelector<HTMLButtonElement>(`[aria-label="${label}"]`)!;
  act(() => trigger.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true })));
  const option = [...document.querySelectorAll<HTMLElement>('[role="menuitemradio"]')].find((el) => el.textContent === value)!;
  act(() => option.click());
}

it.each(["click", "Enter", "drop"])("adds every kind with unique ids and selects it via %s", async (method) => {
  render();
  for (const label of ["Subagent", "Code", "Condition", "Code"]) {
    const entry = button(label);
    expect(entry.classList.contains("pl-btn")).toBe(true);
    if (method === "click") click(label);
    else if (method === "Enter") act(() => {
      entry.focus();
      entry.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    });
    else {
      const data = new Map<string, string>();
      const dataTransfer = { setData: (k: string, v: string) => data.set(k, v), getData: (k: string) => data.get(k) };
      act(() => {
        const drag = new Event("dragstart", { bubbles: true });
        Object.defineProperty(drag, "dataTransfer", { value: dataTransfer });
        entry.dispatchEvent(drag);
        const drop = new MouseEvent("drop", { bubbles: true, clientX: 200, clientY: 100 });
        Object.defineProperty(drop, "dataTransfer", { value: dataTransfer });
        container.querySelector('[data-testid="dag-canvas"]')!.dispatchEvent(drop);
      });
    }
    if (label === "Subagent") type("textarea", "Do the next step");
    else expect(container.querySelector("textarea")!.value).toBe(label === "Code" ? "result = {}" : "true");
    const selected = container.querySelector('.pl-flownode[aria-pressed="true"]') ??
      container.querySelector('button[aria-pressed="true"][aria-label]');
    expect(selected?.getAttribute("aria-label")).toContain(`${label.toLowerCase()} step`);
    expect(container.querySelector<HTMLInputElement>('[aria-label="Step id"]')!.value).toBe(
      label === "Subagent" ? "step-copy" : label === "Condition" ? "condition-copy" :
        container.querySelector('[aria-label="code-copy2, code step"]') ? "code-copy2" : "code-copy");
  }
  expect(container.querySelectorAll('[aria-label$=", code step"]')).toHaveLength(2);
  await act(async () => button("Save").click());
  const added = (vi.mocked(api.saveWorkflow).mock.calls[0][0] as WorkflowRecipe).steps.slice(1);
  if (method === "drop") expect(added.map((s) => s.ui)).toEqual(Array(4).fill({ x: 100, y: 50 }));
  else expect(new Set(added.map((s) => s.ui?.y)).size).toBe(4);
});

it("edits code, input mappings, expression, outputs and branches and saves them; lists every step and edge", async () => {
  render();
  click("Condition");
  type("textarea", "{{steps.start.output}} != ''");
  click("Code");
  type("textarea", "result = {'score': 7}");
  click("Add code input");
  type('[aria-label="Input name 1"]', "source");
  type('[aria-label="Input value 1"]', "{{steps.start.output}}");
  click("Add output");
  type('[aria-label="Output name 1"]', "score");
  select("Output type 1", "json");
  select("When condition", "condition-copy");
  select("When value", "false");
  await act(async () => button("Save").click());
  const recipe = vi.mocked(api.saveWorkflow).mock.calls[0][0] as WorkflowRecipe;
  expect(recipe.steps[1]).toMatchObject({ kind: "condition", expr: "{{steps.start.output}} != ''" });
  expect(recipe.steps[2]).toMatchObject({
    kind: "code", code: "result = {'score': 7}", inputs: { source: "{{steps.start.output}}" },
    outputs: [{ name: "score", type: "json" }], when: { step: "condition-copy", is: false },
    depends_on: ["condition-copy"],
  });
  // The server rejects subagent/prompt on a code step; neither belongs on a condition step.
  for (const step of recipe.steps.slice(1)) {
    expect(step).not.toHaveProperty("subagent");
    expect(step).not.toHaveProperty("prompt");
  }
  expect(recipe.steps[0]).toMatchObject({ subagent: "researcher", prompt: "Research" });
  expect(recipe.steps[1].ui).not.toEqual(recipe.steps[2].ui);
  click("List view");
  expect(container.querySelectorAll('table[aria-label="Steps"] tbody tr')).toHaveLength(3);
  const rows = [...container.querySelectorAll('table[aria-label="Edges"] tbody tr')].map((r) => r.textContent);
  expect(rows).toEqual([
    "condition-copy reads steps.start.output",
    "code-copy reads steps.start.output",
    "code-copy runs when condition-copy is false",
  ]);
  click("code-copy");
  click("Remove output");
  click("Remove input");
  select("When condition", "Always run");
  await act(async () => button("Save").click());
  expect((vi.mocked(api.saveWorkflow).mock.calls[1][0] as WorkflowRecipe).steps[2]).toMatchObject({ outputs: [], inputs: {} });
  expect((vi.mocked(api.saveWorkflow).mock.calls[1][0] as WorkflowRecipe).steps[2].when).toBeUndefined();
});

it.each([{ existing: [] }, { existing: ["next"] }])("preserves and deduplicates dependencies when changing or clearing a condition ($existing)", async ({ existing }) => {
  render({ ...initial, steps: [
    { id: "work", subagent: "", prompt: "", kind: "code", code: "result = {}", depends_on: ["start", "previous", ...existing], when: { step: "previous", is: false } },
    ...initial.steps,
    { id: "previous", subagent: "", prompt: "", kind: "condition", expr: "true" },
    { id: "next", subagent: "", prompt: "", kind: "condition", expr: "true" },
  ] });
  select("When condition", "next");
  await act(async () => button("Save").click());
  expect((vi.mocked(api.saveWorkflow).mock.calls[0][0] as WorkflowRecipe).steps[0]).toMatchObject({
    depends_on: ["start", "previous", "next"], when: { step: "next", is: false },
  });
  select("When condition", "Always run");
  await act(async () => button("Save").click());
  const saved = (vi.mocked(api.saveWorkflow).mock.calls[1][0] as WorkflowRecipe).steps[0];
  expect(saved.depends_on).toEqual(["start", "previous", "next"]);
  expect(saved.when).toBeUndefined();
});
