import { ToastProvider } from "@protolabsai/ui/overlays";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it } from "vitest";

import { queryKeys } from "../lib/queries";
import type { SettingsField } from "../lib/types";
import { SettingsCategory, SettingsCategoryPanel } from "./SettingsCategory";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement;
let root: Root;
let client: QueryClient;
const field = (key: string, label: string, info?: string): SettingsField => ({
  key, label, info, type: "string", section: "General", value: "native",
  options: [], restart: false, scope: "agent", source: "agent",
});

beforeEach(() => {
  window.history.replaceState({}, "", "/app/agent/member/");
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
});

afterEach(async () => {
  await act(async () => root.unmount());
  client.clear();
  container.remove();
});

async function render(subtitle?: string, live = false) {
  await act(async () => root.render(
    <QueryClientProvider client={client}>
      <ToastProvider>
        {live
          ? <SettingsCategory category="Plugins" pluginId="example" subtitle={subtitle}
              pluginTabs={[{ id: "live", label: "Live", apply: "live" }]} />
          : <SettingsCategoryPanel category="Model" subtitle={subtitle} />}
      </ToastProvider>
    </QueryClientProvider>,
  ));
}

it.each([undefined, "Choose how your agent works"])("keeps subtitle %j separate from save status", async (subtitle) => {
  client.setQueryData(queryKeys.settings, {
    groups: [{ category: "Model", section: "General", fields: [field("agent_runtime", "Runtime")] }],
  });
  await render(subtitle);
  const kicker = container.querySelector(".pl-panel-header__kicker");
  if (subtitle) expect(kicker?.textContent).toBe(subtitle);
  else expect(kicker).toBeNull();
  const actions = container.querySelector(".pl-panel-header__actions")!;
  const status = actions.querySelector('[role="status"]')!;
  expect(status.className).toBe("settings-save-state");
  expect([...actions.children].map((child) => child.textContent?.trim()))
    .toEqual(["All changes saved", "Discard", "Save & apply"]);

  const input = container.querySelector("input")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "acp:example");
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  expect(status.textContent).toBe("1 unsaved change");
  expect(container.querySelector(".pl-panel-header__kicker")?.textContent).toBe(subtitle);
  expect(container.querySelector(".settings-banner")?.textContent).toContain("Running on example");
  await act(async () => (actions.querySelector("button") as HTMLButtonElement).click());
  expect(status.textContent).toBe("All changes saved");
});

it("shows only the save status in live tab actions", async () => {
  client.setQueryData(queryKeys.settings, {
    groups: [{
      category: "Plugins", section: "General", plugin_id: "example",
      settings_tab: { id: "live", label: "Live", order: 0 },
      fields: [field("example.name", "Name")],
    }],
  });
  await render(undefined, true);
  const actions = container.querySelector(".pl-panel-header__actions")!;
  expect(actions.children).toHaveLength(1);
  expect(actions.querySelector('[role="status"]')?.textContent).toBe("Changes apply as you edit");
  expect(actions.querySelector("button")).toBeNull();
  expect(container.querySelector(".pl-panel-header__kicker")).toBeNull();
});

it("opens field details from an Info button immediately after the label", async () => {
  client.setQueryData(queryKeys.settings, {
    groups: [{
      category: "Model", section: "General",
      fields: [field("model.detail", "Detailed setting", "Technical detail on demand."),
        field("model.simple", "Simple setting")],
    }],
  });
  await render();
  const detailed = container.querySelector('[data-key="model.detail"]')!;
  const label = detailed.querySelector("label")!;
  const button = detailed.querySelector<HTMLButtonElement>('button[aria-label="More about Detailed setting"]')!;
  expect(button).not.toBeNull();
  expect(label.nextElementSibling).toBe(button);
  expect(label.contains(button)).toBe(false);
  expect(container.querySelector('[data-key="model.simple"] button[aria-label^="More about"]')).toBeNull();
  expect(document.body.textContent).not.toContain("Technical detail on demand.");
  await act(async () => button.click());
  expect(document.getElementById(button.getAttribute("aria-controls")!)?.textContent)
    .toBe("Technical detail on demand.");
});
