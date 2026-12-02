// Settings readability, slice 5c: the agent-pair card speaks in plain steps ("the other
// computer", no "hub", no command line in the visible text — the CLI command sits in a
// focusable Info button), and the device-pair card keeps its address hidden until the
// operator presses "Show address". The panel is mounted for real; only the toast, the popover
// and fetch are stubbed.

import { act, cloneElement, createElement as h, type ReactElement, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("@protolabsai/ui/overlays", () => ({
  useToast: () => () => "t1",
  // Render open content inline so the explanation is inspectable without a portal.
  Popover: ({ trigger, children, open, onOpenChange }: {
    trigger: ReactElement<{ onClick: () => void }>;
    children: ReactNode;
    open: boolean;
    onOpenChange: (open: boolean) => void;
  }) => h("span", null, cloneElement(trigger, { onClick: () => onOpenChange(!open) }), open ? children : null),
}));

import { DevicesPanel } from "./DevicesPanel";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root;
let host: HTMLDivElement;
let extraHosts: Record<string, unknown>[] = [];

beforeEach(() => {
  localStorage.clear();
  extraHosts = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (url === "/api/devices") {
      return Response.json({ devices: [], caller: { scope: "full", device_id: null }, public_console_url: "" });
    }
    if (url === "/api/pairing/start") {
      const kind = JSON.parse(String(init?.body ?? "{}")).kind;
      const expires_at = Math.floor(Date.now() / 1000) + 300;
      if (kind === "agent") {
        return Response.json({
          ok: true, kind, code: "7KQ2M-X9D4P", expires_at, ttl: 300, name: "main",
          hosts: [{ host: "100.64.0.5", kind: "tailnet", url: "http://100.64.0.5:7871" }],
        });
      }
      return Response.json({
        ok: true, kind, code: "3HV8T-QW6RN", expires_at, ttl: 300,
        hosts: [{
          host: "100.64.0.5", kind: "tailnet", base_url: "http://100.64.0.5:7871/app/",
          url: "http://100.64.0.5:7871/app/#pair=3HV8T-QW6RN", qr: null,
        }, ...extraHosts],
      });
    }
    return Response.json({ ok: true });
  }));
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function flush() {
  for (let i = 0; i < 4; i++) await act(async () => { await Promise.resolve(); });
}
async function open(button: string, region: string) {
  await act(async () => root.render(h(DevicesPanel)));
  await flush();
  const b = [...host.querySelectorAll("button")].find((x) => x.textContent?.includes(button))!;
  await act(async () => b.click());
  await flush();
  return host.querySelector<HTMLElement>(`section[aria-label="${region}"]`)!;
}

it("the agent-pair card gives plain steps and keeps the command in a focusable Info button", async () => {
  const card = await open("Pair an agent", "Pair another agent");
  expect(card.querySelector('[data-testid="agent-pair-code"]')?.textContent).toBe("7KQ2M-X9D4P");
  const text = card.textContent!;
  expect(text).toContain("Enter this code on the other computer.");
  expect(text).toContain("On the other computer: Settings ▸ Agents ▸ Pair….");
  expect(text).not.toMatch(/hub/i);
  expect(text).not.toMatch(/protoagent/i);

  const info = card.querySelector<HTMLButtonElement>('button[aria-label="More about pairing from the command line"]')!;
  expect(info).not.toBeNull();
  expect(info.tabIndex).toBe(0);
  info.focus();
  expect(document.activeElement).toBe(info);
  await act(async () => info.click());
  expect(card.textContent).toContain("Or run: protoagent fleet pair <url> <code>");
});

it("the device-pair address stays hidden until Show address is pressed", async () => {
  const card = await open("Add a device", "Pair a new device");
  expect(card.querySelector('[data-testid="device-pair-url"]')).toBeNull();
  expect(card.textContent).not.toContain("http://100.64.0.5:7871/app/");

  const show = [...card.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.trim() === "Show address")!;
  // A native button: focusable, and Enter/Space activate it from the keyboard.
  expect(show.tagName).toBe("BUTTON");
  expect(show.tabIndex).toBe(0);
  show.focus();
  expect(document.activeElement).toBe(show);
  await act(async () => show.click());
  expect(card.querySelector('[data-testid="device-pair-url"]')?.textContent).toBe("http://100.64.0.5:7871/app/");
  expect([...card.querySelectorAll("button")].some((b) => b.textContent?.trim() === "Show address")).toBe(false);
});

it("with several addresses, the option buttons name only the kind until Show address is pressed", async () => {
  extraHosts = [
    { host: "100.64.0.6", kind: "tailnet", base_url: "http://100.64.0.6:7871/app/", url: "http://100.64.0.6:7871/app/#pair=3HV8T-QW6RN", qr: null },
    { host: "192.168.5.20", kind: "lan", base_url: "http://192.168.5.20:7871/app/", url: "http://192.168.5.20:7871/app/#pair=3HV8T-QW6RN", qr: null },
  ];
  const card = await open("Add a device", "Pair a new device");
  const options = () => [...card.querySelectorAll<HTMLButtonElement>("button.devices-host")];
  expect(options().map((b) => b.textContent)).toEqual(["Tailscale 1", "Tailscale 2", "Wi-Fi"]);
  for (const address of ["100.64.0.5", "100.64.0.6", "192.168.5.20"]) {
    expect(card.textContent).not.toContain(address);
    expect(card.innerHTML).not.toContain(address);
  }
  // Switching the option while hidden still reveals nothing.
  await act(async () => options()[2].click());
  expect(card.textContent).not.toContain("192.168.5.20");

  const show = [...card.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent?.trim() === "Show address")!;
  await act(async () => show.click());
  expect(options().map((b) => b.textContent)).toEqual(["Tailscale · 100.64.0.5", "Tailscale · 100.64.0.6", "Wi-Fi · 192.168.5.20"]);
  expect(card.querySelector('[data-testid="device-pair-url"]')?.textContent).toBe("http://192.168.5.20:7871/app/");
});
