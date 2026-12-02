import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it } from "vitest";
import { subagentsQuery } from "../lib/queries";
import type { Subagent } from "../lib/types";
import { useUI } from "../state/uiStore";
import { SubagentsPanel } from "./SubagentsPanel";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let host: HTMLDivElement;
let root: Root;
let qc: QueryClient;
const initialUI = useUI.getState();

beforeEach(() => {
  useUI.setState({ globalSettingsOpen: false, globalSettingsSection: undefined, settingsSection: "subagents" });
  qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  qc.clear();
  useUI.setState(initialUI, true);
});

async function mount(subagents: Subagent[]) {
  qc.setQueryData(subagentsQuery().queryKey, { subagents });
  await act(async () => root.render(
    <QueryClientProvider client={qc}><SubagentsPanel /></QueryClientProvider>,
  ));
}

it.each([
  { enabled: true, tools: ["read_file", "web_search"], status: "On", detail: "Tools: read_file, web_search. Up to 12 turns per task." },
  { enabled: false, tools: [], status: "Off", detail: "No tools. Up to 12 turns per task." },
])("shows $status and keeps technical details behind a keyboard-focusable Info button", async ({ enabled, tools, status, detail }) => {
  await mount([{ name: "researcher", description: "Finds supporting evidence.", enabled, tools,
    default_tools: [], max_turns: 12, default_max_turns: 12 }]);
  const row = host.querySelector(".subagent-row")!;
  expect(row.textContent).toContain("researcher");
  expect(row.textContent).toContain("Finds supporting evidence.");
  expect(row.textContent).toContain(status);
  expect(row.textContent).not.toContain("turns");
  for (const tool of tools) expect(row.textContent).not.toContain(tool);
  expect(document.body.textContent).not.toContain(detail);

  const info = row.querySelector<HTMLButtonElement>('button[aria-label="More about researcher"]')!;
  expect(info.tabIndex).toBe(0);
  info.focus();
  expect(document.activeElement).toBe(info);
  await act(async () => {
    const allowed = info.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    // jsdom needs the native button's default keyboard activation supplied explicitly.
    if (allowed) info.click();
  });
  expect(document.getElementById(info.getAttribute("aria-controls")!)?.textContent).toBe(detail);
  await act(async () => {
    info.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  });
  expect(document.body.textContent).not.toContain(detail);

  // Also navigate when Settings is already open on the helper roster.
  useUI.setState({ globalSettingsOpen: true });
  const choose = Array.from(row.querySelectorAll("button")).find((b) => b.textContent === "Choose model")!;
  await act(async () => choose.click());
  expect(useUI.getState()).toMatchObject({ globalSettingsOpen: true, globalSettingsSection: "model", settingsSection: "model" });
});

it("offers Model settings when there are no helper agents", async () => {
  await mount([]);
  expect(host.textContent).toContain("No helper agents yet.");
  const open = Array.from(host.querySelectorAll("button")).find((b) => b.textContent === "Open Model settings")!;
  await act(async () => open.click());
  expect(useUI.getState()).toMatchObject({ globalSettingsOpen: true, globalSettingsSection: "model", settingsSection: "model" });
});
