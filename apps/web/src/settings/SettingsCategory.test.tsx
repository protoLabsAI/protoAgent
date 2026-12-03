import { ToastProvider } from "@protolabsai/ui/overlays";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api } from "../lib/api";
import type { ConfigPayload } from "../lib/types";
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
  vi.restoreAllMocks();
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

const starter = <T extends HTMLElement = HTMLButtonElement>(id: string) =>
  container.querySelector<T>(`[data-testid="starter-${id}"]`)!;
const action = (name: string) => [...container.querySelectorAll("button")].find((b) => b.textContent?.trim() === name)!;
async function click(button: HTMLButtonElement) {
  await act(async () => { button.click(); });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
}
async function input(element: HTMLInputElement, value: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(element, value);
    element.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
async function behavior(configLoads = true) {
  const schema = { groups: [{ category: "Behavior", section: "General", fields: [field("behavior.mode", "Mode")] }] };
  const payload = { config: { chat: { starter_prompts: [{ label: "Tour", prompt: "Show me around", note: "Welcome" }] } } } as ConfigPayload;
  client.setQueryData(queryKeys.settings, schema);
  if (configLoads) client.setQueryData(["config"], payload);
  vi.spyOn(api, "settingsSchema").mockResolvedValue(schema);
  const configRead = configLoads
    ? vi.spyOn(api, "config").mockResolvedValue(payload)
    : vi.spyOn(api, "config").mockRejectedValue(new Error("Config unavailable"));
  const save = vi.spyOn(api, "saveSettings").mockResolvedValue({ ok: true, messages: [], restart_required: [] });
  const mount = async () => {
    await act(async () => root.render(
      <QueryClientProvider client={client}><ToastProvider>
        <SettingsCategory category="Behavior" />
      </ToastProvider></QueryClientProvider>,
    ));
  };
  await mount();
  return { save, configRead, mount, payload };
}

it.each(["/app/", "/app/agent/member/"])("saves the shared Behavior draft to the agent at %s and refreshes config", async (url) => {
  window.history.replaceState({}, "", url);
  const { save, configRead, mount } = await behavior();
  const edit = async () => {
    await input(starter<HTMLInputElement>("label-0"), "  New tour  ");
    await click(starter("show"));
    await input(container.querySelector('[data-key="behavior.mode"] input')!, "careful");
  };
  await edit();
  expect(container.querySelector(".settings-save-state")?.textContent).toBe("3 unsaved changes");
  await click(action("Discard"));
  expect(starter<HTMLInputElement>("label-0").value).toBe("Tour");
  expect(container.querySelector<HTMLInputElement>('[data-key="behavior.mode"] input')!.value).toBe("native");
  await edit();
  configRead.mockResolvedValue({ config: { chat: { show_starter_prompts: false,
    starter_prompts: [{ label: "New tour", prompt: "Show me around", note: "Welcome" }] } } } as ConfigPayload);
  const invalidate = vi.spyOn(client, "invalidateQueries");
  await click(action("Save & apply"));
  expect(save).toHaveBeenCalledExactlyOnceWith({
    "chat.starter_prompts": [{ label: "New tour", prompt: "Show me around", note: "Welcome" }],
    "chat.show_starter_prompts": false, "behavior.mode": "careful",
  }, "agent");
  expect(configRead).toHaveBeenCalled();
  expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.settings });
  expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.runtime });
  expect(container.querySelector(".settings-save-state")?.textContent).toBe("All changes saved");
  expect(document.body.textContent).toContain("Settings saved");
  await act(async () => root.render(null));
  await mount();
  expect(starter<HTMLInputElement>("label-0").value).toBe("New tour");
});

it.each(["refused", "failed"])("blocks invalid rows and preserves the draft on a %s save", async (failure) => {
  const { save } = await behavior();
  await input(starter<HTMLInputElement>("label-0"), " ");
  await input(container.querySelector('[data-key="behavior.mode"] input')!, "careful");
  expect(action("Save & apply").disabled).toBe(true);
  await input(starter<HTMLInputElement>("label-0"), "Keep me");
  if (failure === "refused") save.mockResolvedValue({ ok: false, messages: ["Refused"], restart_required: [] });
  else save.mockRejectedValue(new Error("Offline"));
  await click(action("Save & apply"));
  expect(starter<HTMLInputElement>("label-0").value).toBe("Keep me");
  expect(container.querySelector(".settings-save-state")?.textContent).toBe("2 unsaved changes");
  expect(document.body.textContent).toContain("Save failed");
  expect(document.body.textContent).not.toContain("Settings saved");
});

it("keeps the editor and Discard disabled until saved config refresh completes", async () => {
  const { configRead, payload, save } = await behavior();
  await click(starter("remove-0"));
  let resolve!: (value: ConfigPayload) => void;
  configRead.mockReturnValue(new Promise((done) => { resolve = done; }));
  await click(action("Save & apply"));
  expect(save).toHaveBeenCalledWith({ "chat.starter_prompts": [] }, "agent");
  expect(starter("add").closest("fieldset")!.disabled).toBe(true);
  expect(action("Discard").disabled).toBe(true);
  expect(action("Save & apply").disabled).toBe(true);
  await act(async () => resolve({ ...payload, config: { ...payload.config, chat: { starter_prompts: [] } } }));
  await act(async () => { await new Promise((done) => setTimeout(done, 0)); });
  expect(starter("add").closest("fieldset")!.disabled).toBe(false);
  expect(container.querySelector(".settings-save-state")?.textContent).toBe("All changes saved");
});

it("revalidates Discard while the starter accordion is closed", async () => {
  await behavior();
  await input(starter<HTMLInputElement>("label-0"), "");
  await click([...container.querySelectorAll<HTMLButtonElement>(".pl-accordion__trigger")][0]);
  await click(action("Discard"));
  await input(container.querySelector('[data-key="behavior.mode"] input')!, "careful");
  expect(action("Save & apply").disabled).toBe(false);
});

it("reports a save as saved and shows the saved prompts even if the config refresh fails", async () => {
  const { configRead } = await behavior();
  await input(starter<HTMLInputElement>("label-0"), "Keep this draft");
  configRead.mockRejectedValue(new Error("Config unavailable"));
  await click(action("Save & apply"));
  expect(document.body.textContent).toContain("Settings saved");
  expect(document.body.textContent).not.toContain("Save failed");
  expect(container.querySelector(".settings-save-state")?.textContent).toBe("All changes saved");
  expect(starter<HTMLInputElement>("label-0").value).toBe("Keep this draft");
});

it("saves other Behavior fields while starter prompts cannot load", async () => {
  const { save } = await behavior(false);
  await act(async () => { await new Promise((done) => setTimeout(done, 0)); });
  expect(container.textContent).toContain("Could not load starter prompts.");
  expect(container.querySelector('[data-testid="starter-prompts-editor"]')).toBeNull();
  await input(container.querySelector('[data-key="behavior.mode"] input')!, "careful");
  expect(action("Save & apply").disabled).toBe(false);
  await click(action("Save & apply"));
  expect(save).toHaveBeenCalledExactlyOnceWith({ "behavior.mode": "careful" }, "agent");
  expect(document.body.textContent).toContain("Settings saved");
});

it("lets a render-function footer edit the draft only via setValue", async () => {
  client.setQueryData(queryKeys.settings, {
    groups: [{ category: "Model", section: "General", fields: [field("agent_runtime", "Runtime")] }],
  });
  const save = vi.spyOn(api, "saveSettings").mockResolvedValue({ ok: true, messages: [], restart_required: [] });
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  await act(async () => root.render(
    <QueryClientProvider client={client}>
      <ToastProvider>
        <SettingsCategoryPanel category="Model" footer={({ dirty, values, setValue }) => (
          <div data-testid="probe">
            <span data-testid="draft">{JSON.stringify(dirty)}</span>
            <span data-testid="value">{String(values.agent_runtime)}</span>
            <button type="button" onClick={() => setValue("agent_runtime", "acp:example")}>set</button>
          </div>
        )} />
      </ToastProvider>
    </QueryClientProvider>,
  ));
  const status = container.querySelector(".settings-save-state")!;
  expect(status.textContent).toBe("All changes saved");
  await act(async () => container.querySelector<HTMLButtonElement>('[data-testid="probe"] button')!.click());
  // Same path as a typed edit: the field, the draft and the save state all follow…
  expect(status.textContent).toBe("1 unsaved change");
  expect(container.querySelector('[data-testid="draft"]')?.textContent).toBe('{"agent_runtime":"acp:example"}');
  expect(container.querySelector('[data-testid="value"]')?.textContent).toBe("acp:example");
  expect(container.querySelector<HTMLInputElement>('[data-key="agent_runtime"] input')?.value).toBe("acp:example");
  // …but nothing is sent until Save & apply.
  expect(save).not.toHaveBeenCalled();
  expect(fetchMock).not.toHaveBeenCalled();
  // Discard drops it like any other draft edit.
  const discard = container.querySelector<HTMLButtonElement>(".pl-panel-header__actions button")!;
  expect(discard.textContent?.trim()).toBe("Discard");
  await act(async () => discard.click());
  expect(status.textContent).toBe("All changes saved");
  expect(container.querySelector('[data-testid="draft"]')?.textContent).toBe("{}");
  vi.unstubAllGlobals();
});

it("renders a plain-node footer unchanged", async () => {
  client.setQueryData(queryKeys.settings, {
    groups: [{ category: "Model", section: "General", fields: [field("agent_runtime", "Runtime")] }],
  });
  await act(async () => root.render(
    <QueryClientProvider client={client}>
      <ToastProvider>
        <SettingsCategoryPanel category="Model" footer={<p data-testid="plain">static footer</p>} />
      </ToastProvider>
    </QueryClientProvider>,
  ));
  expect(container.querySelector('[data-testid="plain"]')?.textContent).toBe("static footer");
  expect(container.querySelector(".settings-save-state")?.textContent).toBe("All changes saved");
});
