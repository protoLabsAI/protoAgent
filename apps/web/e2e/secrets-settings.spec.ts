import { expect, test } from "@playwright/test";

// Settings ▸ Secrets (ADR 0080): the schema-driven secrets_manager fields render with
// the status card beneath them; Test connection and Sync now hit /api/secrets/* and
// toast the outcome, and the card reflects the post-sync reconcile.

test.beforeEach(async ({ page }) => {
  // Per-spec hermeticity: undo a prior Sync-now flip in the mock (order-independence).
  await page.request.post("/api/__test__/secrets/reset");
});

test("Secrets panel shows manager status and drives test/sync", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await page.getByTestId("settings-widget").click();
  await expect(page.locator(".settings-overlay")).toBeVisible();

  await page.locator(".settings-overlay .pl-sidenav").getByRole("tab", { name: "Secrets", exact: true }).click();

  // Schema-driven fields (generic form) — the enable toggle and a dependent field.
  await expect(page.getByText("Pull secrets from a manager")).toBeVisible();
  await expect(page.getByText("Machine identity client secret")).toBeVisible();

  // Status card: connected badge + a plain-words count; variable names live behind
  // the "Keys from the manager" Info button, not in the card's visible text.
  const card = page.getByTestId("secrets-status");
  await expect(card).toBeVisible();
  await expect(card.getByText("connected")).toBeVisible();
  await expect(card).toContainText("2 keys from the manager");
  await expect(card).toContainText("checks every 300 seconds");
  await expect(card).not.toContainText("OPENAI_API_KEY");
  const keysInfo = card.getByRole("button", { name: "More about Keys from the manager" });
  await keysInfo.click();
  await expect(page.getByText("OPENAI_API_KEY")).toBeVisible();
  await expect(page.getByText("ROTATED_KEY")).toHaveCount(0);
  await page.keyboard.press("Escape");

  // Test connection → success toast with the scope count.
  await card.getByRole("button", { name: "Test connection" }).click();
  await expect(page.locator(".pl-toast", { hasText: "3 keys found." })).toBeVisible();

  // Sync now → success toast; the refetched status shows the reconciled var set.
  await card.getByRole("button", { name: "Sync now" }).click();
  await expect(page.locator(".pl-toast", { hasText: "3 keys loaded from infisical." })).toBeVisible();
  await expect(card).toContainText("3 keys from the manager");
  await keysInfo.click();
  await expect(page.getByText("ROTATED_KEY")).toBeVisible();
});
