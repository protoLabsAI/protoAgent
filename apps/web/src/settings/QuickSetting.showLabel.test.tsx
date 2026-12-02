// QuickSetting `showLabel` (Settings readability, slice 6c): a visible labelled trigger whose
// accessible name IS its visible text (WCAG 2.5.3), focus handed back to the trigger when the
// dialog closes, and the Agents panel's "Computer settings" field set rendered in order with
// each field saved to its own scope layer. The default and summary triggers stay as they were.

import { ToastProvider } from "@protolabsai/ui/overlays";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, createElement as h } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "../lib/api";
import { queryKeys } from "../lib/queries";
import type { SettingsField, SettingsGroup } from "../lib/types";
import { COMPUTER_SETTINGS_KEYS } from "./FleetManagerPanel";
import { QuickSetting } from "./QuickSetting";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const field = (key: string, scope: "agent" | "host"): SettingsField => ({
  key,
  label: `Label ${key}`,
  type: "number",
  section: "Runtime",
  restart: false,
  options: [],
  value: 1,
  scope,
  source: scope,
});

// Deliberately listed out of the button's order, so the dialog order must come from the keys.
const groups: SettingsGroup[] = [
  {
    section: "Runtime",
    category: "Computer",
    fields: [...COMPUTER_SETTINGS_KEYS]
      .reverse()
      .map((k) => field(k, k === "runtime.autostart_on_boot" ? "agent" : "host")),
  },
] as SettingsGroup[];

const OK = { ok: true, messages: [], restart_required: [] };

let container: HTMLElement;
let root: Root;

beforeEach(() => {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  document.body.innerHTML = "";
  vi.restoreAllMocks();
});

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function mount(props: Parameters<typeof QuickSetting>[0]) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(queryKeys.settings, { groups });
  vi.spyOn(api, "settingsSchema").mockResolvedValue({ groups });
  await act(async () => {
    root.render(h(QueryClientProvider, { client }, h(ToastProvider, null, h(QuickSetting, props))));
  });
  await flush();
}

const trigger = () => container.querySelector<HTMLButtonElement>("button")!;
const byText = (text: string) =>
  [...document.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.trim() === text);
const dialogOpen = () => document.querySelector(".quick-setting-dialog") !== null;

async function open() {
  await act(async () => {
    trigger().focus();
    trigger().click();
  });
  await flush();
}

describe("QuickSetting ▸ showLabel trigger", () => {
  it("shows the title as visible text and takes its accessible name from it", async () => {
    await mount({ keys: COMPUTER_SETTINGS_KEYS, title: "Computer settings", label: "ignored", showLabel: true });
    const b = trigger();
    expect(b.textContent?.trim()).toBe("Computer settings");
    // No aria-label/title override: the name is computed from the visible content.
    expect(b.hasAttribute("aria-label")).toBe(false);
    expect(b.hasAttribute("title")).toBe(false);
    expect(b.querySelector("svg")).toBeTruthy();
  });

  it("leaves the default icon-only trigger exactly as before", async () => {
    await mount({ keys: ["runtime.stay_awake"], title: "Recall", label: "Knowledge recall settings" });
    const b = trigger();
    expect(b.getAttribute("aria-label")).toBe("Knowledge recall settings");
    expect(b.getAttribute("title")).toBe("Knowledge recall settings");
    expect(b.textContent?.trim()).toBe("");
  });

  it("leaves the summary chip trigger exactly as before", async () => {
    await mount({ keys: ["runtime.stay_awake"], title: "Stay awake", summaryKey: "runtime.stay_awake" });
    const b = trigger();
    expect(b.getAttribute("aria-label")).toBe("Stay awake");
    expect(b.querySelector(".quick-setting-summary")?.textContent).toBe("1");
  });
});

describe("QuickSetting ▸ focus return", () => {
  it.each([
    ["Cancel", async () => act(async () => byText("Cancel")!.click())],
    [
      "Escape",
      async () =>
        act(async () => {
          document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
        }),
    ],
  ])("returns focus to the opening button after %s", async (_how, close) => {
    await mount({ keys: COMPUTER_SETTINGS_KEYS, title: "Computer settings", showLabel: true });
    await open();
    expect(dialogOpen()).toBe(true);
    await close();
    await flush();
    expect(dialogOpen()).toBe(false);
    expect(document.activeElement).toBe(trigger());
  });

  it("returns focus to an icon-only trigger too", async () => {
    await mount({ keys: ["runtime.stay_awake"], title: "Stay awake" });
    await open();
    await act(async () => byText("Cancel")!.click());
    await flush();
    expect(document.activeElement).toBe(trigger());
  });
});

describe("QuickSetting ▸ Computer settings dialog", () => {
  it("lists the four runtime fields, then the eight health and restart fields", async () => {
    await mount({ keys: COMPUTER_SETTINGS_KEYS, title: "Computer settings", showLabel: true });
    await open();
    const rows = [...document.querySelectorAll<HTMLElement>(".quick-setting-body .setting-row")].map((r) => r.dataset.key);
    expect(rows).toEqual(COMPUTER_SETTINGS_KEYS);
    // Badges unchanged: host fields keep "box-shared", the agent-scoped autostart gets none.
    const badges = (k: string) => document.querySelector(`[data-key="${k}"] .setting-label`)?.textContent ?? "";
    expect(badges("runtime.autostart_on_boot")).not.toContain("box-shared");
    expect(badges("runtime.stay_awake")).toContain("box-shared");
    expect(badges("fleet.member_restart_enabled")).toContain("box-shared");
  });

  it("saves runtime.autostart_on_boot to the agent layer and the rest to the host layer", async () => {
    const save = vi.spyOn(api, "saveSettings").mockResolvedValue(OK);
    await mount({ keys: COMPUTER_SETTINGS_KEYS, title: "Computer settings", showLabel: true });
    await open();
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")!.set!;
    for (const k of ["runtime.autostart_on_boot", "runtime.memory_ceiling_mb", "fleet.health.max_attempts"]) {
      const input = document.querySelector<HTMLInputElement>(`[data-key="${k}"] input`)!;
      await act(async () => {
        setter.call(input, "3");
        input.dispatchEvent(new Event("input", { bubbles: true }));
      });
    }
    await act(async () => byText("Save")!.click());
    await flush();
    expect(save).toHaveBeenCalledTimes(2);
    expect(save).toHaveBeenCalledWith({ "runtime.autostart_on_boot": 3 }, "agent");
    expect(save).toHaveBeenCalledWith({ "runtime.memory_ceiling_mb": 3, "fleet.health.max_attempts": 3 }, "host");
    expect(document.activeElement).toBe(trigger());
  });
});
