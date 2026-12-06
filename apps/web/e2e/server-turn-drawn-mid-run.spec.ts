import { expect, test, type Page } from "@playwright/test";

// A server-fired turn the console DREW from the durable store while it was still running
// must not grow a second, live copy when its bus frames arrive (warBoss, 2026-12-05). The
// background report was drained into the chat, the console read the session's turns before
// the turn's first model output (the primary 400'd and fell back, ~2s), so hydration drew the
// running turn as `durable-<task>-assistant` — and the first `chat.progress` frame, finding no
// `server-turn-<task>` preview, opened one beside it. One turn, two answers, two tool sets.
//
// The bus is scripted one phase per connection (server-turn-while-away.spec's pattern) so the
// order is deterministic: turns read first, frames after.

const SLOT = ".chat-session-slot:not([hidden])";
// Message rows, not the "responding to background reports…" activity row a running
// server turn shows (ChatTranscript's serverTurnLabel row).
const ROWS = (page: Page) =>
  page.locator(`${SLOT} .pl-message--assistant`).filter({ hasNot: page.locator(".chat-server-turn") });
const SESSION = "chat-drawn";
const TASK = "task-drawn-1";
const LIVE_TEXT = "Checking the errata against the core rules…";
const ANSWER = "Found it: the Hidden rule was amended in the errata.";

type Frame = { topic: string; data: Record<string, unknown> };

async function until(ready: () => boolean, budgetMs = 15_000): Promise<void> {
  const deadline = Date.now() + budgetMs;
  while (!ready() && Date.now() < deadline) await new Promise((r) => setTimeout(r, 25));
}

async function scriptBus(page: Page): Promise<(frames: Frame[]) => void> {
  const phases: Frame[][] = [];
  let served = 0;
  await page.route("**/api/events**", async (route) => {
    await until(() => phases.length > served, 20_000);
    const frames = phases.length > served ? phases[served++] : [];
    await route
      .fulfill({
        status: 200,
        headers: { "content-type": "text/event-stream", "cache-control": "no-cache" },
        body: frames.length ? frames.map((f) => `data: ${JSON.stringify(f)}\n\n`).join("") : ": idle\n\n",
      })
      .catch(() => {});
  });
  return (frames) => {
    phases.push(frames);
  };
}

test("a running server turn drawn from the store renders once when its live frames arrive", async ({ page }) => {
  const release = await scriptBus(page);
  await page.addInitScript(([id]) => {
    window.localStorage.setItem(
      "protoagent.chat.sessions",
      JSON.stringify({
        version: 1,
        currentSessionId: id,
        sessions: [{
          id,
          title: "Research the errata",
          createdAt: 1,
          updatedAt: 2,
          messages: [
            { id: "u-drawn-0", role: "user", content: "Research the errata", status: "done" },
            { id: "a-drawn-0", role: "assistant", content: "On it, researching in the background.", status: "done", taskId: "task-drawn-0" },
          ],
        }],
      }),
    );
  }, [SESSION]);

  let finished = false;
  let turnReads = 0;
  const done = { state: "TASK_STATE_COMPLETED", status: { state: "TASK_STATE_COMPLETED" }, last_updated: "2026-12-05T21:57:31Z" };
  const working = { state: "TASK_STATE_WORKING", status: { state: "TASK_STATE_WORKING" }, last_updated: "2026-12-05T21:59:20Z" };
  await page.route("**/api/chat/sessions**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/chat/sessions") {
      return route.fulfill({ json: { sessions: [{
        session_id: SESSION, last_updated: "2026-12-05T21:59:20Z", turn_count: 2, last_task_id: TASK,
        live_task_id: finished ? null : TASK,
      }] } });
    }
    if (path !== `/api/chat/sessions/${SESSION}/turns`) return route.fallback();
    turnReads += 1;
    return route.fulfill({ json: {
      live_task_id: finished ? null : TASK,
      turns: [
        { ...done, task_id: "task-drawn-0", text: "On it, researching in the background.",
          artifacts: [{ parts: [{ text: "On it, researching in the background." }] }],
          history: [{ role: "ROLE_USER", parts: [{ text: "Research the errata" }] }] },
        { ...(finished ? done : working), task_id: TASK, text: finished ? ANSWER : "",
          artifacts: finished ? [{ parts: [{ text: ANSWER }] }] : [],
          history: [{ role: "ROLE_USER", parts: [{ text: "[background report] research finished" }], metadata: { origin: "background-resume" } }] },
      ],
    } });
  });

  await page.goto("/app/", { waitUntil: "load" });
  await page.locator(`${SLOT} .pl-prompt__field`).waitFor({ state: "visible" });
  // Boot hydration read the turns while TASK was running: it is drawn from the store.
  await expect.poll(() => turnReads, { timeout: 20_000 }).toBeGreaterThan(0);

  // Now the turn's first live output arrives on the bus — after it was drawn.
  // `turn.started` goes LAST in the batch: the frames are folded in order, so once its
  // activity row shows, the progress frames before it have landed (and, before the fix,
  // opened a second bubble — which also hides that row, so the wait fails there too).
  release([
    { topic: "chat.progress", data: { session_id: SESSION, task_id: TASK, phase: "tool_start", tool: "fetch_url", tool_call_id: "tc-1" } },
    { topic: "chat.progress", data: { session_id: SESSION, task_id: TASK, phase: "text", text: LIVE_TEXT } },
    { topic: "turn.started", data: { session_id: SESSION, task_id: TASK, origin: "background-resume" } },
  ]);
  await expect(page.locator(`${SLOT} .chat-server-turn`)).toBeVisible();
  await expect(ROWS(page)).toHaveCount(2);
  expect(await page.locator(SLOT).getByText(LIVE_TEXT).count()).toBeLessThanOrEqual(1);

  // The turn finishes: its answer settles the drawn row.
  finished = true;
  release([
    { topic: "chat.resumed", data: { session_id: SESSION, task_id: TASK, text: ANSWER, state: "completed", origin: "background-resume" } },
    { topic: "turn.finished", data: { session_id: SESSION, task_id: TASK } },
  ]);
  await expect(page.locator(SLOT).getByText(ANSWER)).toHaveCount(1);
  await expect(page.locator(`${SLOT} .pl-message--assistant`)).toHaveCount(2);
  await expect(page.locator(`${SLOT} .chat-server-turn`)).toHaveCount(0);

  // And a reload draws the same single turn.
  await page.reload({ waitUntil: "load" });
  await page.locator(`${SLOT} .pl-prompt__field`).waitFor({ state: "visible" });
  await expect(page.locator(SLOT).getByText(ANSWER)).toHaveCount(1);
  await expect(page.locator(`${SLOT} .pl-message--assistant`)).toHaveCount(2);
});
