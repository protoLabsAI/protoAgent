import { expect, test } from "@playwright/test";

// Completion notifications and Work's live tool feed remain available without a utility pill.
const JOB_ID = "bg-visibility0001";
const DESC = "sweep the queue for stale PRs";

test("a completion for a session that isn't a local tab toasts the panel, not a dead 'open the chat'", async ({
  page,
}) => {
  await page.route("**/api/background", (route) => route.fulfill({ json: { enabled: true, jobs: [] } }));
  await page.route("**/api/events**", (route) =>
    route.fulfill({
      status: 200,
      headers: { "content-type": "text/event-stream", "cache-control": "no-cache" },
      body: `data: ${JSON.stringify({
        topic: "background.completed",
        data: {
          job_id: JOB_ID,
          origin_session: "session-never-opened-in-this-browser",
          status: "completed",
          description: DESC,
          result: "done",
        },
      })}\n\n`,
    }),
  );

  await page.goto("/app/", { waitUntil: "load" });

  const toast = page.locator(".pl-toast", { hasText: DESC });
  await expect(toast).toBeVisible({ timeout: 15_000 });
  await expect(toast).toContainText("see the Background agents panel");
  await expect(toast).not.toContainText("open the chat to read it");
});


test("Work background detail shows tool progress captured before opening Work", async ({ page }) => {
  await page.route("**/api/background", (route) => route.fulfill({ json: {
    enabled: true,
    jobs: [{ id: JOB_ID, status: "running", subagent_type: "coder", description: DESC }],
  } }));
  await page.route("**/api/events**", (route) => route.fulfill({
    status: 200,
    headers: { "content-type": "text/event-stream", "cache-control": "no-cache" },
    body: [
      { phase: "tool_end", tool: "read_file", tool_call_id: "read", output: "Captured tool output" },
      { phase: "tool_start", tool: "run_tests", tool_call_id: "tests" },
    ].map((data) => `data: ${JSON.stringify({ topic: "background.progress", data: { job_id: JOB_ID, ...data } })}\n\n`).join(""),
  }));
  await page.goto("/app/", { waitUntil: "load" });
  await expect(page.getByTestId("header-menu")).toBeVisible();
  await page.keyboard.press("ControlOrMeta+Shift+k");
  await page.locator(".pl-cmdk-commands__input").fill("Work: Background agents");
  await page.getByRole("option", { name: "Work: Background agents", exact: true }).click();
  // The running job is a Doing now row (v2 §1); opening it lands on the §2.9 detail.
  const work = page.locator('.work-view[data-frame="modal"]');
  await work.locator(".work-row", { hasText: DESC }).click();
  const feed = work.locator(".work-detail .bg-jobs-feed");
  await expect(feed).toContainText("run_tests");
  await feed.getByRole("button", { name: /read_file/ }).click();
  await expect(feed).toContainText("Captured tool output");
});
