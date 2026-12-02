import { ToastProvider } from "@protolabsai/ui/overlays";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api } from "../lib/api";
import { queryKeys } from "../lib/queries";
import { DelegatesSection } from "./DelegatesSection";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let host: HTMLDivElement, root: Root, client: QueryClient;

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.spyOn(api, "delegateTypes").mockResolvedValue({ types: [] });
});

afterEach(async () => {
  await act(async () => root.unmount());
  client.clear();
  host.remove();
  vi.restoreAllMocks();
});

async function render() {
  await act(async () => root.render(
    <QueryClientProvider client={client}><ToastProvider><DelegatesSection /></ToastProvider></QueryClientProvider>,
  ));
}

async function until(check: () => void) {
  await vi.waitFor(async () => { await act(async () => {}); check(); });
}

it.each([false, true])("recovers from a failed list read with Retry (cached: %s)", async (cached) => {
  if (cached) client.setQueryData(queryKeys.delegates, { delegates: [{
    name: "old", type: "acp", description: "", configured: true, error: null, has_secret: false,
  }] });
  const read = vi.spyOn(api, "delegates").mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValue({ delegates: [] });
  await render();
  await until(() => expect(host.textContent).toContain("Couldn't load outside agents."));
  const retry = Array.from(host.querySelectorAll("button")).find((b) => b.textContent === "Retry")!;
  await act(async () => retry.click());
  await until(() => expect(host.textContent).toContain("No outside agents yet."));
  expect(read).toHaveBeenCalledTimes(2);
  expect(host.textContent).toContain("Manage the outside agents this agent can ask for help. · 0");
  expect(host.textContent).not.toContain("Couldn't load outside agents.");
  expect(host.querySelector(".subagent-row")).toBeNull();
});

it.each([
  ["acp", "Coding agent"],
  ["a2a", "Connected agent"],
  ["openai", "Model endpoint"],
  ["custom", "Outside agent"],
])("shows %s as %s with focusable technical details", async (type, label) => {
  vi.spyOn(api, "delegates").mockResolvedValue({ delegates: [{
    name: "helper", type, description: "", configured: true, error: null, has_secret: false,
  }] });
  await render();
  await until(() => expect(host.querySelector(".subagent-row")).not.toBeNull());
  const row = host.querySelector(".subagent-row")!;
  expect(row.querySelector(".pl-badge")?.textContent).toBe(label);
  expect(row.querySelector("code")).toBeNull();
  expect(host.textContent).toContain("Manage the outside agents this agent can ask for help. · 1");
  const info = row.querySelector<HTMLButtonElement>('button[aria-label="More about helper type"]')!;
  expect(info.tabIndex).toBe(0);
  info.focus();
  expect(document.activeElement).toBe(info);
  await act(async () => info.click());
  expect(document.getElementById(info.getAttribute("aria-controls")!)?.querySelector("code")?.textContent).toBe(type);
});
