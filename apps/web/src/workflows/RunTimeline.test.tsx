import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it } from "vitest";

import { queryKeys } from "../lib/queries";
import type { WorkflowRunRecord } from "../lib/types";
import { RunTimeline } from "./RunTimeline";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

it.each(["meta", "list", "both"] as const)("shows skipped branches from %s after a record refresh, even with output", async (source) => {
  const client = new QueryClient({ defaultOptions: { queries: { enabled: false, retry: false } } });
  const container = document.createElement("div");
  const root = createRoot(container);
  const record: WorkflowRunRecord = {
    run_id: "conditional-run", recipe_name: "branches", inputs: {}, status: "running", pending_step: null,
    steps: [
      { id: "check", subagent: "", depends_on: [] },
      { id: "branch", subagent: "worker", depends_on: ["check"] },
    ],
    step_outputs: { check: "false" }, step_meta: {},
  };
  const key = queryKeys.workflowRun(record.run_id);
  client.setQueryData(key, record);
  try {
    await act(async () => root.render(
      <QueryClientProvider client={client}><RunTimeline runId={record.run_id} onClose={() => {}} /></QueryClientProvider>,
    ));
    expect(container.querySelector(".run-step-row-queued")?.textContent).toContain("branch");
    await act(async () => {
      client.setQueryData(key, {
        ...record, status: "done",
        step_outputs: { ...record.step_outputs, branch: "Skipped: condition check was false" },
        step_meta: source === "list" ? {} : { branch: { status: "skipped" } },
        ...(source === "meta" ? {} : { skipped: ["branch"] }),
      } satisfies WorkflowRunRecord);
    });
    // Flush the query observer's batched notification without waiting for polling.
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    const skipped = container.querySelector(".run-step-row-skipped");
    expect(skipped?.querySelector("summary")?.textContent).toContain("skipped");
    expect(skipped?.querySelector('[aria-label="Skipped"]')).not.toBeNull();
    expect(skipped?.querySelector("pre")?.textContent).toBe("Skipped: condition check was false");
    expect(container.querySelector(".lane-chip-skipped")?.textContent).toBe("branch");
    expect(container.querySelector(".run-step-row-done strong")?.textContent).toBe("check");
    expect(container.querySelector(".run-step-row-failed")).toBeNull();
  } finally {
    await act(async () => root.unmount());
    client.clear();
  }
});
