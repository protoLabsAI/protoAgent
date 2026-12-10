// Boot-gate phase resolution (ADR 0042 §I). The full-screen boot gate shows one of several
// recovery states for the focused agent; this pure function picks WHICH, in precedence order,
// from the already-computed booleans off App's runtime probe. Extracted so the decision table
// is unit-tested without rendering App (the gate covers the whole app, so its logic is
// high-blast-radius — worth testing in isolation).

// Elapsed-time thresholds for the two generic engine boot states (both measured from mount, in
// App.tsx). "stuck" (the gentle "taking longer than usual / Continue anyway" copy) shows first;
// "failed" (the harsh "isn't responding" gate) only after the longer budget — so a probe that
// errors early during a slow cold start never jumps straight to "failed". The gate's own copy
// promises first launch "can take up to a minute", so FAILED must comfortably outlast that.
export const BOOT_STUCK_MS = 45_000;
export const BOOT_FAILED_MS = 120_000;

/** Whether the focused member's probe failures mean it's DOWN (gate on a recovery screen) —
 *  after `failureCount >= 6` straight failures (~6s at the 1s retry delay):
 *   - a 409 (the hub says a LOCAL peer isn't running) → down ("notRunning");
 *   - an uncoded proxy 502 (the hub couldn't connect) → down ("unreachable") only for a known
 *     REMOTE member. A local peer whose process is alive but still booting (plugins load and
 *     the graph compiles before uvicorn binds — ~9s on warBoss) answers the very same 502;
 *     counting it flashed "the remote member didn't answer" for a few seconds on every cold
 *     open of a local agent. A local peer stays on the normal Starting → stuck → failed path.
 *  `isRemote` comes from the hub's fleet roster; unknown (roster not loaded) counts as local,
 *  so a remote's verdict waits for the roster rather than mislabeling a booting local peer. */
export function memberDown(s: {
  notRunning: boolean;
  proxy502: boolean;
  isRemote: boolean;
  failureCount: number;
}): { down: boolean; unreachable: boolean } {
  const unreachable = s.isRemote && s.proxy502;
  return { down: (s.notRunning || unreachable) && s.failureCount >= 6, unreachable };
}

export type BootGatePhase =
  | "memberAuth" // a focused REMOTE member's stored token is wrong/missing (its probe 401s)
  | "unreachable" // a focused REMOTE member's box is offline / URL wrong (its probe 502s)
  | "notRunning" // a focused LOCAL peer didn't start (its probe 409s)
  | "failed" // the engine probe gave up (generic "isn't responding")
  | "stuck" // still loading past the grace period — offer "Continue anyway"
  | "loading"; // the normal cold-start wait

/** Whether the app shows at all (the gate hides). Ready when the engine is up, the
 *  setup wizard is due (no graph expected pre-setup), the operator escaped via
 *  "Continue anyway", the instance is deliberately SIGNED OUT of its native
 *  OAuth provider (#2513): `graph_auth_error` under `setup_complete` means the
 *  graph can't build until reconnect, which is a first-class state the shell
 *  banners, not a startup failure to wait out — or the operator finished setup in
 *  "Explore without a model" (#4566): `setup_complete` with `model_configured === false`
 *  means the graph is intentionally uncompiled, so the console must open (chat degrades
 *  to a connect-a-model prompt) rather than hang on the full-screen loader. */
export function bootGateReady(s: {
  bootOverride: boolean;
  setupPending: boolean;
  engineReady: boolean;
  signedOut: boolean;
  exploreMode: boolean;
}): boolean {
  return s.bootOverride || s.setupPending || s.engineReady || s.signedOut || s.exploreMode;
}

export function bootGatePhase(s: {
  memberAuthFailed: boolean;
  agentDown: boolean;
  /** agentDown caused by a 502 (remote unreachable) vs a 409 (local peer not running). */
  unreachable: boolean;
  bootFailed: boolean;
  bootStuck: boolean;
}): BootGatePhase {
  // Focused-agent faults win over the generic engine states: a member that's down/mis-tokened
  // needs its OWN recovery (return-to-host / update-token), not the hub's "isn't responding".
  if (s.memberAuthFailed) return "memberAuth";
  if (s.agentDown) return s.unreachable ? "unreachable" : "notRunning";
  if (s.bootFailed) return "failed";
  if (s.bootStuck) return "stuck";
  return "loading";
}
