// @vitest-environment node
import { describe, it, expect } from "vitest";

import { bootGatePhase, bootGateReady, memberDown, BOOT_STUCK_MS, BOOT_FAILED_MS } from "./bootGate";

const NONE = {
  memberAuthFailed: false,
  agentDown: false,
  unreachable: false,
  bootFailed: false,
  bootStuck: false,
};

describe("boot-gate elapsed-time thresholds", () => {
  it("failed outlasts stuck, so the gentle path always shows first", () => {
    // "stuck" (taking longer than usual) must precede "failed" (isn't responding); if these ever
    // crossed, a slow cold start would flash the harsh gate before the reassuring one.
    expect(BOOT_STUCK_MS).toBe(45_000);
    expect(BOOT_FAILED_MS).toBe(120_000);
    expect(BOOT_FAILED_MS).toBeGreaterThan(BOOT_STUCK_MS);
  });
});

describe("bootGatePhase — focused-agent recovery precedence (ADR 0042 §I)", () => {
  it("no faults → the normal cold-start wait", () => {
    expect(bootGatePhase(NONE)).toBe("loading");
  });

  it("a member's bad token (401) wins over everything", () => {
    // memberAuthFailed must beat agentDown/failed/stuck so the operator gets the
    // "update its token" recovery, not a generic "isn't responding".
    expect(bootGatePhase({ ...NONE, memberAuthFailed: true })).toBe("memberAuth");
    expect(
      bootGatePhase({ memberAuthFailed: true, agentDown: true, unreachable: true, bootFailed: true, bootStuck: true }),
    ).toBe("memberAuth");
  });

  it("agentDown splits on reachability: 502 → unreachable, 409 → notRunning", () => {
    expect(bootGatePhase({ ...NONE, agentDown: true, unreachable: true })).toBe("unreachable");
    expect(bootGatePhase({ ...NONE, agentDown: true, unreachable: false })).toBe("notRunning");
  });

  it("agentDown beats the generic engine states", () => {
    expect(bootGatePhase({ ...NONE, agentDown: true, unreachable: true, bootFailed: true, bootStuck: true })).toBe(
      "unreachable",
    );
    expect(bootGatePhase({ ...NONE, agentDown: true, bootFailed: true, bootStuck: true })).toBe("notRunning");
  });

  it("failed beats stuck; stuck beats loading", () => {
    expect(bootGatePhase({ ...NONE, bootFailed: true, bootStuck: true })).toBe("failed");
    expect(bootGatePhase({ ...NONE, bootStuck: true })).toBe("stuck");
  });

  it("unreachable is ignored unless agentDown is set (a stray 502 mid-boot doesn't jump the gun)", () => {
    // agentDown already encodes the failureCount>=6 guard; `unreachable` alone must not
    // short-circuit the normal loading state.
    expect(bootGatePhase({ ...NONE, unreachable: true })).toBe("loading");
  });
});

describe("bootGateReady — when the shell shows instead of the gate", () => {
  const DOWN = {
    bootOverride: false,
    setupPending: false,
    engineReady: false,
    signedOut: false,
    exploreMode: false,
  };

  it("nothing resolved → gate stays up (cold start)", () => {
    expect(bootGateReady(DOWN)).toBe(false);
  });

  it("each ready condition independently shows the shell", () => {
    expect(bootGateReady({ ...DOWN, engineReady: true })).toBe(true);
    expect(bootGateReady({ ...DOWN, setupPending: true })).toBe(true);
    expect(bootGateReady({ ...DOWN, bootOverride: true })).toBe(true);
  });

  it("a deliberate OAuth signed-out state is READY, not a failed boot (#2513)", () => {
    // graph_auth_error under setup_complete used to fall through every ready
    // condition, so the operator waited out the 45s "stuck" gate and read an
    // intentional disconnect as a broken startup.
    expect(bootGateReady({ ...DOWN, signedOut: true })).toBe(true);
  });

  it("explore-without-a-model is READY, not a hung boot (#4566)", () => {
    // setup_complete with model_configured=false leaves graph_loaded=false and no
    // graph_auth_error, so it fell through every other ready condition and stranded the
    // visitor on the full-screen loader. It's an intentional state: open the console.
    expect(bootGateReady({ ...DOWN, exploreMode: true })).toBe(true);
  });
});

describe("memberDown — when a focused member's probe failures gate the console", () => {
  const BASE = { notRunning: false, proxy502: false, isRemote: false, failureCount: 6 };

  it("a booting LOCAL peer's proxy 502 is not 'unreachable' — it stays on Starting", () => {
    // warBoss: pid alive, port not bound for ~9s while the graph compiles → hub answers 502.
    expect(memberDown({ ...BASE, proxy502: true, failureCount: 9 })).toEqual({ down: false, unreachable: false });
  });

  it("a REMOTE member's persistent proxy 502 is unreachable", () => {
    expect(memberDown({ ...BASE, proxy502: true, isRemote: true })).toEqual({ down: true, unreachable: true });
  });

  it("a local peer's 409 is down (notRunning), never unreachable", () => {
    expect(memberDown({ ...BASE, notRunning: true })).toEqual({ down: true, unreachable: false });
  });

  it("nothing is down before six straight failures", () => {
    expect(memberDown({ ...BASE, proxy502: true, isRemote: true, failureCount: 5 }).down).toBe(false);
    expect(memberDown({ ...BASE, notRunning: true, failureCount: 5 }).down).toBe(false);
  });
});
