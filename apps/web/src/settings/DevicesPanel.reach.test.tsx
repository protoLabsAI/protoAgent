// The reach step (Settings readability, slice 5b): when this agent only listens on this
// computer, "Add a device" offers its network addresses. Each address button shows only its
// kind ("Tailscale" / "Wi-Fi"), keeps a UNIQUE accessible name with the host, and moves the
// address into a keyboard-focusable Info button. The copy is plain words: no localhost,
// 127.0.0.1, tailnet, console or Fleet panel. The panel is mounted for real; only the toast,
// the popover and fetch are stubbed.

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
let bindInterface: boolean;

beforeEach(() => {
  localStorage.clear();
  bindInterface = true;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url === "/api/devices") {
      return Response.json({ devices: [], caller: { scope: "full", device_id: null }, public_console_url: "" });
    }
    // Loopback-bound: two Tailscale addresses and one Wi-Fi address to pick from.
    return Response.json(
      {
        error: "This agent only listens on this computer, so a phone can't reach it.",
        available: [
          { host: "100.64.0.5", kind: "tailnet" },
          { host: "100.64.0.6", kind: "tailnet" },
          { host: "192.168.5.20", kind: "lan" },
        ],
        auth_configured: true,
        reach: { bind_interface: bindInterface, tailscale: { running: false }, restart: { supported: true, hint: "" } },
      },
      { status: 409 },
    );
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
async function openReachStep() {
  await act(async () => root.render(h(DevicesPanel)));
  await flush();
  const add = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes("Add a device"))!;
  await act(async () => add.click());
  await flush();
  return host.querySelector<HTMLElement>('section[aria-label="Make this agent reachable"]')!;
}

it("labels each address button by kind, with a unique accessible name and the address in an Info button", async () => {
  const step = await openReachStep();
  const names = [...step.querySelectorAll<HTMLButtonElement>(".devices-host-option > button[aria-label]")]
    .filter((b) => !b.getAttribute("aria-label")!.startsWith("More about"))
    .map((b) => [b.getAttribute("aria-label"), b.textContent?.trim()]);
  expect(names).toEqual([
    ["Tailscale · 100.64.0.5", "Tailscale"],
    ["Tailscale · 100.64.0.6", "Tailscale"],
    ["Wi-Fi · 192.168.5.20", "Wi-Fi"],
  ]);
  expect(new Set(names.map(([n]) => n)).size).toBe(3);

  const info = step.querySelector<HTMLButtonElement>('button[aria-label="More about the address 100.64.0.5"]')!;
  expect(info).not.toBeNull();
  expect(info.tabIndex).toBe(0);
  info.focus();
  expect(document.activeElement).toBe(info);
  await act(async () => info.click());
  expect(step.textContent).toContain("Address: 100.64.0.5");
});

it.each([true, false])("explains the reach step in plain words (bind_interface: %s)", async (supportsBindInterface) => {
  bindInterface = supportsBindInterface;
  const step = await openReachStep();
  const text = step.textContent!;
  if (supportsBindInterface) {
    expect(text).toContain("and on this computer so this app keeps working");
  }
  expect(text).toContain("To undo it, open Agents ▸ Network & ports, set Listening address to this computer's own address, then restart.");
  expect(text).toContain("A Tailscale address is the safer one to share");
  for (const word of [/localhost/i, /127\.0\.0\.1/, /tailnet/i, /console/i, /Fleet panel/i]) {
    expect(text).not.toMatch(word);
  }
  const info = step.querySelector<HTMLButtonElement>('button[aria-label="More about undoing network access"]')!;
  expect(info.tabIndex).toBe(0);
  await act(async () => info.click());
  expect(step.textContent).toContain("This computer's own address is 127.0.0.1. Type it into Listening address to stop other devices from reaching this agent.");
});

it("an older server: listens on all connections instead of only this computer, and keeps the token clause", async () => {
  bindInterface = false;
  const step = await openReachStep();
  expect(step.textContent).toContain(
    "This agent will start listening on all your network connections instead of only this computer. That keeps this app working while your phone or another agent connects. It will require a token; one is generated now",
  );
  expect(step.textContent).not.toMatch(/localhost/i);
});
