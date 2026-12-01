import { expect, test } from "@playwright/test";

import { routeSnapshot } from "./routeSnapshot";

// The two-step archetype flow at phone width (the `mobile` Playwright project, iPhone 13).
// The set-up dialog must fit the viewport — no sideways scroll — with its Back/Create foot
// reachable, and the picker's cards + Next usable by touch. Same fleet scoping as
// fleet.spec.ts: creating mutates the mock fleet, so claim a private scope and reset it.
const fleetScope = (testInfo) => `new-agent-mobile-${testInfo.parallelIndex}`;

test.beforeEach(async ({ page }, testInfo) => {
  const scope = fleetScope(testInfo);
  await page.setExtraHTTPHeaders({ "x-e2e-fleet": scope });
  await page.request.post("/api/__test__/fleet/reset", { headers: { "x-e2e-fleet": scope } });
});

async function noSidewaysScroll(page) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(0);
}

test("mobile: New agent → pick → set-up dialog fits the phone and creates", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await page.getByTestId("header-menu").click();
  await page.getByTestId("app-drawer").getByRole("button", { name: "Settings", exact: true }).click();
  // The side nav collapses to a DS Menu switcher on a phone (ds-o0k): open the ghost trigger
  // (named "<active section> Settings sections" via aria-labelledby) and pick the Fleet radio row.
  await page.getByRole("button", { name: /Settings sections/ }).tap();
  await expect(page.getByRole("menuitemradio", { name: "Agents", exact: true })).toBeVisible();
  await page.getByRole("menuitemradio", { name: "Agents", exact: true }).tap();
  await expect(page.getByRole("menuitemradio", { name: "Agents", exact: true })).toBeHidden();
  await page.getByRole("button", { name: "New agent" }).click();

  await page.locator(".pl-radiocard", { hasText: "Product Manager" }).tap();
  await page.getByRole("button", { name: /^Next/ }).tap();
  const dialog = page.locator(".archetype-setup-dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog.getByLabel("Agent name")).toHaveValue("product-manager");

  // The dialog stays inside the viewport and its foot (Back / Create) is on screen.
  const vw = page.viewportSize()!.width;
  const box = (await dialog.boundingBox())!;
  expect(box.x).toBeGreaterThanOrEqual(0);
  expect(box.x + box.width).toBeLessThanOrEqual(vw + 0.5);
  await expect(dialog.getByRole("button", { name: /^Create/ })).toBeInViewport();
  await expect(dialog.getByRole("button", { name: /^Back/ })).toBeInViewport();
  await noSidewaysScroll(page);

  await dialog.getByLabel("Agent name").fill("phonebot");
  await dialog.getByRole("button", { name: /^Create/ }).tap();
  await expect(page).toHaveURL(/\/app\/agent\/phonebot-ab12\//);
});

test("mobile: Setup Wizard — model first, then agent configuration with the folder picker", async ({ page }) => {
  await routeSnapshot(page, "/api/runtime/status", (json) => {
    json.setup_complete = false;
  });
  await page.goto("/app/", { waitUntil: "load" });
  const wizard = page.getByRole("dialog", { name: "Setup" });
  await wizard.getByRole("button", { name: "Next" }).tap();
  await wizard.getByRole("button", { name: "Test connection", exact: true }).tap();
  await expect(wizard.getByRole("button", { name: "Next" })).toBeEnabled();
  await wizard.getByRole("button", { name: "Next" }).tap();
  await expect(wizard.locator(".setup-progress span")).toHaveCount(4);
  await expect(wizard.getByLabel("Agent name")).toHaveValue("mock-agent");
  await expect(wizard.locator(".pl-radiocard--selected", { hasText: "Basic" })).toBeVisible();
  await expect(wizard.locator(".pl-radiocard", { hasText: "Project Manager" })).toHaveCount(0);
  await wizard.getByRole("button", { name: "More archetypes…" }).tap();
  await wizard.getByRole("button", { name: /^Advanced \(1\)/ }).tap();
  await wizard.locator(".pl-radiocard", { hasText: "Project Manager" }).tap();
  await expect(wizard.getByLabel("Agent name")).toHaveValue("project-manager");
  await expect(wizard.getByLabel("Repository path")).toBeVisible();
  await expect(wizard.getByRole("button", { name: "Next" })).toBeDisabled();
  await expect(wizard.getByRole("button", { name: /Browse/ })).toBeVisible();
  await noSidewaysScroll(page);
});

test("mobile: From a bundle URL — the form and the bundle preview fit the phone", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await page.getByTestId("header-menu").click();
  await page.getByTestId("app-drawer").getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: /Settings sections/ }).click();
  await page.getByRole("menuitemradio", { name: "Agents", exact: true }).click();
  await page.getByRole("button", { name: "New agent" }).click();
  await page.getByRole("tab", { name: "From a bundle URL" }).tap();
  await page.getByLabel("Repository URL").fill("https://github.com/acme/analyst-archetype");
  await page.getByLabel("Ref (optional)").fill("v0.1.0");
  await page.getByRole("button", { name: "Look up" }).tap();
  await expect(page.locator(".bundle-url-preview")).toContainText("What it installs");
  await noSidewaysScroll(page);
  await page.getByText("I trust this repository").tap();
  await page.getByRole("button", { name: /^Next/ }).tap();
  await expect(page.locator(".archetype-setup-dialog").getByLabel("Agent name")).toHaveValue("analyst");
  await noSidewaysScroll(page);
});
