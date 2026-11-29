import { expect, test } from "@playwright/test";

test("a running background job does not add a utility-bar pill", async ({ page }) => {
  await page.route("**/api/background", (route) => route.fulfill({ json: {
    enabled: true,
    jobs: [{
      id: "bg-pill00000001", status: "running", subagent_type: "delegate",
      description: "A running background job",
    }],
  } }));
  const background = page.waitForResponse("**/api/background");
  await page.goto("/app/", { waitUntil: "load" });
  await background;
  await expect(page.getByTestId("header-menu")).toBeVisible();
  await expect(page.getByTestId("background-jobs-pill")).toHaveCount(0);
});
