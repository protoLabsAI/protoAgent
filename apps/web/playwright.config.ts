import { defineConfig, devices } from "@playwright/test";

// E2E smoke harness for the operator console. Drives the *built* SPA against
// the deterministic mock backend (e2e/mock-server.mjs) — no Python/model.
// `npm run test:e2e` builds the app first (see package.json), then this config
// boots the mock server and runs the specs against it.

const PORT = Number(process.env.E2E_PORT || 4319);
const BASE = process.env.FLOW_BASE_URL || `http://127.0.0.1:${PORT}`;

export default defineConfig({
  // The console CSP (bd-9ih.13): the mock server enforces it and logs any violation; the teardown
  // fails the run if anything was blocked. The same pair also fails the run, with the exit code
  // or signal and the last error, if the mock server process exited part-way (#5712); it calls
  // csp-teardown.mjs, which still does the CSP half.
  globalSetup: "./e2e/mock-server-setup.mjs",
  globalTeardown: "./e2e/mock-server-exit.mjs",
  testDir: "./e2e",
  testMatch: "**/*.spec.ts",
  fullyParallel: true,
  // Playwright defaults to half the cores — 2 on the 4-vCPU GitHub runner. The specs are
  // hermetic per worker (state keyed by parallelIndex), so use all four in CI.
  workers: process.env.CI ? 4 : undefined,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? "github" : "list",
  timeout: 30_000,
  expect: { timeout: 10_000 },
  use: {
    baseURL: BASE,
    trace: "on-first-retry",
    viewport: { width: 1200, height: 900 },
  },
  projects: [
    {
      name: "flows",
      use: { ...devices["Desktop Chrome"] },
      testMatch: /flows\/.*\.flow\.ts$/,
    },
    // Desktop drives everything EXCEPT the mobile specs — they'd fail at 1200px by design
    // (the chat-first shell only exists below 768px, ADR 0086).
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
      testIgnore: /(mobile|tablet)\.spec\.ts/,
    },
    // A real device profile, not just a narrow viewport: `isMobile` + `hasTouch` + DPR + UA
    // all differ, and touch is what the shell is built around. Mobile regressions went
    // unnoticed for months because the only coverage was a viewport override on a desktop
    // profile — this project is what keeps the touch floor (ADR 0086 D6) from eroding.
    //
    // Engine forced to chromium: the iPhone descriptor defaults to WebKit, and CI installs
    // chromium only (checks.yml) — pulling WebKit in would cost a browser download on every
    // run. The trade is explicit and acceptable because these specs assert COMPUTED VALUES
    // (font-size < 16px, hit-box < 44px), which every engine computes identically. What this
    // project cannot catch is iOS-specific *behaviour* — the focus zoom itself, real keyboard
    // geometry, safe-area insets. Those need a device pass; no headless engine simulates them.
    {
      name: "mobile",
      use: { ...devices["iPhone 13"], browserName: "chromium" },
      testMatch: /mobile\.spec\.ts/,
    },
    // Session-sheet focus restoration and model-menu opening depend on Safari touch behavior.
    {
      name: "mobile-webkit",
      use: { ...devices["iPhone 13"] },
      testMatch: /mobile\.spec\.ts/,
      grep: /session sheet|returns to its opener after touch|no input zooms|composer model menu|Code explorer/,
    },
    // Tablet band of the DESKTOP shell (#4336 S5). The spec sets a device profile per describe
    // block (iPad Mini / iPad Pro 11 / Galaxy Tab S4, both orientations), so this project only
    // pins the engine — chromium, for the same CI-install reason as the mobile project above.
    {
      name: "tablet",
      use: { browserName: "chromium" },
      testMatch: /tablet\.spec\.ts/,
    },
    // WebKit covers the WKWebView plugin-preview harness and the mobile Work handle
    // layout, progressive Work panes, terminal decision states, Knowledge history, and storage reload recovery.
    // Chromium also discovers these specs; other suites are not duplicated.
    // The Playwright container (checks.yml web-e2e) ships WebKit, so no extra install is needed.
    {
      name: "webkit",
      use: { ...devices["Desktop Safari"] },
      testMatch: [
        /(?:plugin-preview-.*|work-handle-layout|decision-needed|knowledge-collections|storage-quota)\.spec\.ts$/,
        /work-mobile-layout\.spec\.ts$/,
      ],
    },
  ],
  webServer: process.env.FLOW_BASE_URL ? undefined : {
    // The supervisor runs mock-server.mjs and reports it if that process exits mid-run (#5712).
    command: `node e2e/mock-server-run.mjs ${PORT}`,
    url: `${BASE}/app/`,
    reuseExistingServer: !process.env.CI,
    timeout: 30_000,
  },
});
