// QuickSetting saves each edited field to its OWN scope layer (ADR 0047, slice 6c0): a
// dialog mixing agent- and host-scoped fields splits into one /api/settings call per
// layer; a single-scope dialog still sends exactly one request.

import { ToastProvider } from "@protolabsai/ui/overlays";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, createElement as h, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "../lib/api";
import { queryKeys } from "../lib/queries";
import type { SettingsField, SettingsGroup } from "../lib/types";
import { QuickSetting } from "./QuickSetting";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const numberField = (key: string, scope: "agent" | "host"): SettingsField => ({
  key,
  label: key,
  type: "number",
  section: "Runtime",
  restart: false,
  options: [],
  value: 1,
  scope,
  source: scope,
});

const groups: SettingsGroup[] = [
  {
    section: "Runtime",
    category: "Computer",
    fields: [
      numberField("runtime.autostart_delay", "agent"),
      numberField("runtime.memory_ceiling_mb", "host"),
      numberField("fleet.health.interval", "host"),
    ],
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

async function openDialog(keys: string[], children?: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(queryKeys.settings, { groups });
  vi.spyOn(api, "settingsSchema").mockResolvedValue({ groups });
  await act(async () => {
    root.render(h(QueryClientProvider, { client }, h(ToastProvider, null, h(QuickSetting, { keys, title: "Computer settings", children }))));
  });
  await act(async () => {
    container.querySelector<HTMLButtonElement>('button[aria-label="Computer settings"]')!.click();
  });
  await flush();
}

async function change(key: string, value: string) {
  const input = document.querySelector<HTMLInputElement>(`[data-key="${key}"] input`);
  if (!input) throw new Error(`missing input ${key}`);
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")!.set!;
  await act(async () => {
    setter.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function clickSave() {
  const button = [...document.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Save");
  if (!button) throw new Error("no Save button");
  await act(async () => button.click());
  await flush();
}

const toastText = () => [...document.querySelectorAll(".pl-toast__msg")].map((n) => n.textContent).join(" | ");
const dialogOpen = () => document.querySelector(".quick-setting-dialog") !== null;

describe("QuickSetting ▸ save layer per field scope", () => {
  it("splits a mixed dialog: agent-scoped edits to the agent layer, host-scoped to the host layer", async () => {
    const save = vi.spyOn(api, "saveSettings").mockResolvedValue(OK);
    await openDialog(["runtime.autostart_delay", "runtime.memory_ceiling_mb", "fleet.health.interval"]);
    await change("runtime.autostart_delay", "5");
    await change("runtime.memory_ceiling_mb", "2048");
    await change("fleet.health.interval", "30");
    await clickSave();

    expect(save).toHaveBeenCalledTimes(2);
    expect(save).toHaveBeenCalledWith({ "runtime.memory_ceiling_mb": 2048, "fleet.health.interval": 30 }, "host");
    expect(save).toHaveBeenCalledWith({ "runtime.autostart_delay": 5 }, "agent");
    expect(toastText()).toContain("Settings applied.");
    expect(dialogOpen()).toBe(false);
  });

  it("routes a lone host edit in a mixed dialog to the host layer (no agent fallback)", async () => {
    const save = vi.spyOn(api, "saveSettings").mockResolvedValue(OK);
    await openDialog(["runtime.autostart_delay", "runtime.memory_ceiling_mb"]);
    await change("runtime.memory_ceiling_mb", "4096");
    await clickSave();

    expect(save).toHaveBeenCalledTimes(1);
    expect(save).toHaveBeenCalledWith({ "runtime.memory_ceiling_mb": 4096 }, "host");
  });

  it("sends one request, unchanged, for a single-scope dialog", async () => {
    const save = vi.spyOn(api, "saveSettings").mockResolvedValue(OK);
    await openDialog(["runtime.memory_ceiling_mb", "fleet.health.interval"]);
    await change("runtime.memory_ceiling_mb", "2048");
    await change("fleet.health.interval", "30");
    await clickSave();
    expect(save.mock.calls).toEqual([[{ "runtime.memory_ceiling_mb": 2048, "fleet.health.interval": 30 }, "host"]]);

    save.mockClear();
    act(() => root.unmount());
    document.body.innerHTML = "";
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    await openDialog(["runtime.autostart_delay"]);
    await change("runtime.autostart_delay", "7");
    await clickSave();
    expect(save.mock.calls).toEqual([[{ "runtime.autostart_delay": 7 }, "agent"]]);
  });

  it.each(["host", "agent"] as const)("shows the error and no success when the %s layer fails", async (failing) => {
    vi.spyOn(api, "saveSettings").mockImplementation(async (_u, layer) =>
      layer === failing ? { ok: false, messages: [`${failing} rejected`], restart_required: [] } : OK,
    );
    await openDialog(["runtime.autostart_delay", "runtime.memory_ceiling_mb"]);
    await change("runtime.autostart_delay", "5");
    await change("runtime.memory_ceiling_mb", "2048");
    await clickSave();

    expect(toastText()).toContain(`${failing} rejected`);
    expect(toastText()).not.toContain("Settings applied.");
    expect(dialogOpen()).toBe(true);
  });

  it("shows the error and no success when a layer's request throws", async () => {
    vi.spyOn(api, "saveSettings").mockImplementation(async (_u, layer) => {
      if (layer === "host") throw new Error("network down");
      return OK;
    });
    await openDialog(["runtime.autostart_delay", "runtime.memory_ceiling_mb"]);
    await change("runtime.autostart_delay", "5");
    await change("runtime.memory_ceiling_mb", "2048");
    await clickSave();

    expect(toastText()).toContain("network down");
    expect(toastText()).not.toContain("Settings applied.");
    expect(dialogOpen()).toBe(true);
  });
});

// Child-only dialogs remain useful even when no schema fields match.
it.each([true, false])("renders an empty field set with children=%s", async (withChildren) => {
  await openDialog([], withChildren ? h("button", null, "Child action") : undefined);
  const dialog = document.querySelector(".quick-setting-dialog")!;
  expect(dialog.textContent?.includes("Nothing to configure here.")).toBe(!withChildren);
  expect(dialog.querySelector(".quick-setting-body")?.textContent ?? "").toBe(withChildren ? "Child action" : "");
});
