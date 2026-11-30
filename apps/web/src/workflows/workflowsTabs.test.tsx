import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api } from "../lib/api";
import { queryKeys } from "../lib/queries";
import { WorkflowsSurface } from "./WorkflowsSurface";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let container: HTMLElement;
let root: Root;
let client: QueryClient;
const paused = {
  run_id: "paused", recipe_name: "review", paused_step: "approve",
  prompt: "Review this plan", step_outputs: {}, inputs: {},
};
const record = {
  run_id: "past", recipe_name: "previous recipe", status: "done" as const,
  steps: [], inputs: {}, step_outputs: {}, step_meta: {}, pending_step: null,
  failed: [], output: "Previous output",
};

beforeEach(async () => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(queryKeys.workflows, { workflows: [] });
  client.setQueryData(queryKeys.subagents, { subagents: [] });
  client.setQueryData(queryKeys.workflowRuns, { runs: [paused] });
  const history = { runs: [{ ...record, steps_done: 0, steps_total: 0 }] };
  client.setQueryData(queryKeys.workflowRunHistory, history);
  client.setQueryData(queryKeys.workflowRun("past"), record);
  vi.spyOn(api, "workflowRuns").mockResolvedValue({ runs: [paused] });
  vi.spyOn(api, "workflowRunHistory").mockResolvedValue(history);
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => root.render(
    <QueryClientProvider client={client}><WorkflowsSurface /></QueryClientProvider>,
  ));
});
afterEach(() => {
  act(() => root.unmount());
  client.clear();
  container.remove();
  vi.restoreAllMocks();
});
const tabs = () => Array.from(container.querySelectorAll<HTMLButtonElement>('[role="tab"]'));
const visible = (element: Element | null) => !!element && !element.closest("[hidden]");
const click = async (element: HTMLElement) => { await act(async () => element.click()); };

it("defaults to Studio and moves gates and history to Runs with a live paused count", async () => {
  expect(tabs().map((t) => t.textContent)).toEqual(["Studio", "Runs1", "Gallery"]);
  expect(tabs()[0].getAttribute("aria-selected")).toBe("true");
  expect(visible(container.querySelector(".workflow-gates"))).toBe(false);
  expect(visible(container.querySelector(".run-history"))).toBe(false);
  await click(tabs()[1]);
  expect(visible(container.querySelector(".workflow-gates"))).toBe(true);
  expect(visible(container.querySelector(".run-history"))).toBe(true);
  expect(visible(container.querySelector(".subagent-row"))).toBe(false);
  await act(async () => {
    client.setQueryData(queryKeys.workflowRuns, { runs: [] });
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  expect(tabs()[1].textContent).toBe("Runs0");
  expect(container.querySelector(".workflow-gates")).toBeNull();
});
it("opens history in Studio showing that run", async () => {
  await click(tabs()[1]);
  await click(container.querySelector<HTMLElement>(".run-history summary")!);
  await click(container.querySelector<HTMLButtonElement>(".run-history-row")!);
  expect(tabs()[0].getAttribute("aria-selected")).toBe("true");
  const timeline = container.querySelector(".run-timeline");
  expect(visible(timeline)).toBe(true);
  expect(timeline?.textContent).toContain("Previous output");
  expect(timeline?.textContent).toContain("previous recipe");
});
it("supports arrow navigation and shows the Gallery placeholder", async () => {
  tabs()[0].focus();
  for (const index of [1, 2, 0]) {
    await act(async () => document.activeElement!.dispatchEvent(
      new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }),
    ));
    expect(document.activeElement).toBe(tabs()[index]);
    expect(tabs()[index].getAttribute("aria-selected")).toBe("true");
    const gallery = container.querySelector(".pl-empty");
    expect(gallery?.textContent).toContain("Recipe gallery coming soon");
    expect(visible(gallery)).toBe(index === 2);
  }
  await act(async () => document.activeElement!.dispatchEvent(
    new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true }),
  ));
  expect(document.activeElement).toBe(tabs()[2]);
});
