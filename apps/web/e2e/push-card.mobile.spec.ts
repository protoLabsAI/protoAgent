import { expect, test } from "@playwright/test";

// Settings ▸ Devices ▸ "Notifications on this device" at phone width (ADR 0135 W2e, first
// card). The `mobile` projects are an iPhone in a browser tab, where iOS has no Web Push, so
// the card must send the operator to the Home Screen instead of offering a button that can't
// work, leave out "What leaves this computer" (nothing can be turned on here), and fit the phone.

const scope = (testInfo) => `push-card-mobile-${testInfo.parallelIndex}`;

test.beforeEach(async ({ page }, testInfo) => {
  await page.setExtraHTTPHeaders({ "x-e2e-fleet": scope(testInfo) });
  await page.request.post("/api/__test__/fleet/reset", { headers: { "x-e2e-fleet": scope(testInfo) } });
});

test("mobile: a paired iPhone browser tab is sent to the Home Screen, with no dead button", async ({ page }) => {
  await page.addInitScript(() => window.localStorage.setItem("protoagent.deviceToken", "paired-phone-token"));
  await page.goto("/app/", { waitUntil: "load" });
  await page.getByTestId("header-menu").click();
  await page.getByTestId("app-drawer").getByRole("button", { name: "Settings", exact: true }).click();
  await page.getByRole("button", { name: /Settings sections/ }).tap();
  await page.getByRole("menuitemradio", { name: "Paired devices", exact: true }).tap();

  const card = page.getByTestId("push-card");
  await card.scrollIntoViewIfNeeded();
  await expect(card.getByRole("heading", { name: "Notifications on this device" })).toBeVisible();
  await expect(card.getByTestId("push-state")).toContainText("On iPhone, notifications work only from the Home Screen app.");
  await expect(card.getByRole("listitem")).toHaveCount(4);
  await expect(card.getByRole("button")).toHaveCount(0);
  // Shown only where notifications can be turned on or renewed, which a browser tab can't.
  await expect(card.getByText(/What leaves this/)).toHaveCount(0);
  await expect(card.locator("details.devices-push-disclosure")).toHaveCount(0);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(0);
});

// Settings readability, slice 2d — on a real phone profile the section picker reads exactly like
// the desktop rail: the same five headings, the same sections in the same order, the same labels,
// and Copy & move last under no heading. Its Paired devices entry still opens that pane.
test("mobile: the Settings picker matches the desktop menu, and Paired devices opens its pane", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await page.getByTestId("header-menu").click();
  await page.getByTestId("app-drawer").getByRole("button", { name: "Settings", exact: true }).click();
  const picker = page.getByRole("button", { name: /Settings sections/ });
  await picker.tap();
  const menu = page.locator(".pl-menu");
  await expect(menu.locator(".pl-menu__group-label")).toHaveText([
    "This agent",
    "What it can use",
    "Access",
    "This computer",
    "This device",
  ]);
  await expect(menu.getByRole("menuitemradio")).toHaveText([
    "Model",
    "Personality",
    "Behavior",
    "Knowledge",
    "Tracing",
    "Plugins",
    "Theme",
    "Tools",
    "Skills",
    "Connectors",
    "Helper agents",
    "Outside agents",
    "Owner & access",
    "Paired devices",
    "Secrets",
    "Agents",
    "Status",
    "Usage & cost",
    "Chat",
    "Keyboard shortcuts",
    "Storage",
    "Developer",
    "Copy & move",
  ]);

  await menu.getByRole("menuitemradio", { name: "Paired devices", exact: true }).tap();
  await expect(picker).toContainText("Paired devices");
  await expect(page.getByRole("heading", { name: "Paired devices", exact: true })).toBeVisible();
  await expect(page.getByTestId("push-card")).toBeAttached();
});
