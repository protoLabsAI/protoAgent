// @vitest-environment node
import { describe, expect, it } from "vitest";

import {
  PUBLIC_CONSOLE_WARNING,
  publicConsoleUrl,
  reachKey,
  reachKindLabel,
  reachLabel,
  reachRequirement,
  waitForRestart,
} from "./deviceReach";

describe("reachLabel", () => {
  it("names each way in", () => {
    expect(reachLabel({ kind: "tailnet", via: "serve", host: "box.ts.net" })).toBe("Tailscale HTTPS · box.ts.net");
    expect(reachLabel({ kind: "tailnet", via: "magicdns", host: "box.ts.net" })).toBe("Tailscale name · box.ts.net");
    expect(reachLabel({ kind: "tailnet", via: "ip", host: "100.64.0.5" })).toBe("Tailscale · 100.64.0.5");
    expect(reachLabel({ kind: "tailnet", host: "100.64.0.5" })).toBe("Tailscale · 100.64.0.5"); // older server
    expect(reachLabel({ kind: "lan", host: "192.168.1.2" })).toBe("Wi-Fi · 192.168.1.2");
  });
});

describe("reachRequirement", () => {
  it("says a tailnet address needs Tailscale on the phone", () => {
    expect(reachRequirement({ kind: "tailnet", via: "ip" })).toMatch(/Tailscale app, signed in to the same Tailscale account/);
    expect(reachRequirement({ kind: "tailnet", via: "serve", secure: true })).toMatch(/HTTPS.*Tailscale app, signed in to the same Tailscale account/);
  });
  it("says LAN is same Wi-Fi only", () => {
    expect(reachRequirement({ kind: "lan" })).toMatch(/^Same Wi-Fi only/);
  });
  it("warns loudly about Funnel", () => {
    expect(reachRequirement({ kind: "tailnet", via: "serve", secure: true, funnel: true })).toMatch(/public on the internet/);
  });
});

describe("the public URL (ADR 0121 D2)", () => {
  it("is the 'Phone without Tailscale' option", () => {
    expect(reachLabel({ kind: "public", via: "public", host: "agent.example.com" })).toBe(
      "Phone without Tailscale · agent.example.com",
    );
  });
  it("says it needs no Tailscale and works from any network over HTTPS", () => {
    const req = reachRequirement({ kind: "public", via: "public", secure: true });
    expect(req).toMatch(/any network over HTTPS/);
    expect(req).toMatch(/no Tailscale needed/);
  });
  it("carries the exact warning wording", () => {
    expect(PUBLIC_CONSOLE_WARNING).toBe(
      "Anyone on the internet can reach this agent's sign-in. Put Cloudflare Access (or another identity-aware proxy) in front of it.",
    );
  });
  it("reads the server's value defensively", () => {
    expect(publicConsoleUrl(" https://agent.example.com ")).toBe("https://agent.example.com");
    expect(publicConsoleUrl("")).toBe("");
    expect(publicConsoleUrl(undefined)).toBe("");
    expect(publicConsoleUrl(42)).toBe("");
  });
});

describe("reachKey", () => {
  it("keys by origin so https and http forms of one name don't collide", () => {
    expect(reachKey({ host: "b", origin: "https://b" })).not.toBe(reachKey({ host: "b", origin: "http://b:7870" }));
  });
});

describe("waitForRestart", () => {
  const sleep = () => Promise.resolve();
  it("waits for down then up", async () => {
    const seq = [true, false, false, true];
    let i = 0;
    expect(await waitForRestart(async () => seq[i++] ?? true, { sleep, intervalMs: 100, downMs: 10000 })).toBe(true);
    expect(i).toBe(4);
  });
  it("accepts a restart too fast to observe once downMs has passed", async () => {
    let calls = 0;
    expect(await waitForRestart(async () => (calls++, true), { sleep, intervalMs: 1000, downMs: 3000 })).toBe(true);
    expect(calls).toBe(3);
  });
  it("gives up after the timeout", async () => {
    expect(await waitForRestart(async () => false, { sleep, intervalMs: 1000, timeoutMs: 5000 })).toBe(false);
  });
});

describe("reachKindLabel", () => {
  it("names the option's kind without the address", () => {
    expect(reachKindLabel({ kind: "tailnet", via: "serve" })).toBe("Tailscale HTTPS");
    expect(reachKindLabel({ kind: "tailnet", via: "magicdns" })).toBe("Tailscale name");
    expect(reachKindLabel({ kind: "tailnet" })).toBe("Tailscale");
    expect(reachKindLabel({ kind: "lan" })).toBe("Wi-Fi");
    expect(reachKindLabel({ kind: "public", via: "public" })).toBe("Phone without Tailscale");
  });
});
