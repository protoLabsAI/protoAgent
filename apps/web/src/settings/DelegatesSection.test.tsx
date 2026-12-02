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

it("labels each row action with visible text and an accessible name carrying the agent's name", async () => {
  vi.spyOn(api, "delegates").mockResolvedValue({ delegates: [{
    name: "opus", type: "openai", description: "", configured: true, error: null, has_secret: false,
  }] });
  await render();
  await until(() => expect(host.querySelector(".subagent-row")).not.toBeNull());
  const actions = host.querySelector(".subagent-row .issue-actions")!;
  const buttons = Array.from(actions.querySelectorAll("button"));
  expect(buttons.map((b) => b.textContent?.trim())).toEqual(["Test", "Edit", "Delete"]);
  expect(buttons.map((b) => b.getAttribute("aria-label"))).toEqual(["Test opus", "Edit opus", "Delete opus"]);
  for (const b of buttons) {
    expect(b.querySelector("svg")).not.toBeNull(); // keeps its icon
    expect(b.hasAttribute("title")).toBe(false);
  }
});

const ACP_SPEC = {
  type: "acp", label: "Coding agent", blurb: "",
  fields: [{
    key: "env", label: "Environment", kind: "envmap", required: false,
    help: "Extra variables.", placeholder: "", options: [],
  }],
};

async function openAddForm() {
  vi.mocked(api.delegateTypes).mockResolvedValue({ types: [ACP_SPEC] });
  vi.spyOn(api, "delegates").mockResolvedValue({ delegates: [] });
  vi.spyOn(api, "acpAgents").mockResolvedValue({ agents: [
    { id: "claude", label: "Claude Code", command: "npx", args: [] },
  ] });
  await render();
  const add = () => Array.from(host.querySelectorAll("button")).find((b) => b.textContent?.includes("Add outside agent"));
  await until(() => expect(add()?.disabled).toBe(false));
  await act(async () => add()!.click());
  await until(() => expect(document.querySelector(".delegate-env-remove")).not.toBeNull());
  await until(() => expect(document.querySelector("#acp-preset")).not.toBeNull());
}

async function openInfo(label: string) {
  const info = document.querySelector<HTMLButtonElement>(`button[aria-label="More about ${label}"]`)!;
  expect(info).not.toBeNull();
  expect(info.tabIndex).toBe(0);
  info.focus();
  expect(document.activeElement).toBe(info);
  await act(async () => info.click());
  return document.getElementById(info.getAttribute("aria-controls")!)!;
}

it("ends the coding-agent help at 'adapter.' and moves the install command into Info", async () => {
  await openAddForm();
  const help = document.querySelector("#acp-preset")!.closest(".field")!.querySelector("small.delegate-field-help")!;
  expect(help.textContent!.replace(/\s+/g, " ").trim()).toBe(
    "Pre-fills the launch fields below for a known coding agent. Claude Code needs the adapter.",
  );
  expect(help.querySelector("code")).toBeNull();
  const panel = await openInfo("the Claude Code adapter");
  expect(panel.querySelector("code")?.textContent).toBe("npm i -g @agentclientprotocol/claude-agent-acp");
});

it("gives the remove list plain wording, no placeholder, and its examples in Info", async () => {
  await openAddForm();
  const field = document.querySelector(".delegate-env-remove")!;
  const textarea = field.querySelector("textarea")!;
  expect(textarea.hasAttribute("placeholder")).toBe(false);
  const labelId = textarea.getAttribute("aria-labelledby")!;
  expect(document.getElementById(labelId)?.textContent).toBe("Don't pass these settings on");
  expect(field.querySelector("small")!.textContent!.replace(/\s+/g, " ").trim()).toBe(
    "Names this computer won't pass on to the outside agent. One per line. End a name with _ to match every name that starts with it.",
  );
  // Nothing always-visible in the dialog names config files or env jargon.
  const dialogText = document.querySelector(".delegate-form")!.textContent!;
  expect(dialogText).not.toMatch(/secrets\.yaml|PROTOAGENT_|\benv\b/);
  const panel = await openInfo("settings not passed on");
  expect(panel.textContent!.replace(/\s+/g, " ").trim()).toBe(
    "For example: PROTOAGENT_, A2A_AUTH_TOKEN. PROTOAGENT_ removes every PROTOAGENT_* variable.",
  );
});
