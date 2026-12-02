import { expect, test } from "@playwright/test";

import { requiresToolsNotice } from "../src/lib/archetypeConfig";
import { HARD_GATE_HINT, SETUP_REQUIRED_HELP, SOFT_GATE_HINT_COLLAPSED } from "../src/lib/pickerCopy";
import { ARCHETYPES } from "./fixtures.mjs";
import { routeSnapshot } from "./routeSnapshot";

// Fleet manager + archetype picker (Settings → Agents, ADR 0042). Drives the live
// control-plane endpoints (mocked): list, create from an archetype, stop. Assert by
// presence (not exact counts).

// This spec MUTATES the mock fleet (create / stop / rename / add-remote). Claim a
// private fleet scope (the mock keys state on x-e2e-fleet) and reset it to baseline
// before every test — including retries — so a write can never leak into the next
// test, a retry, or another spec. The scope is keyed on the parallel worker (unique
// among the workers running at once, and a worker runs one test at a time), which is
// what lets these tests run fully parallel instead of as one serial group.
const fleetScope = (testInfo) => `fleet-spec-${testInfo.parallelIndex}`;

test.beforeEach(async ({ page }, testInfo) => {
  const scope = fleetScope(testInfo);
  await page.setExtraHTTPHeaders({ "x-e2e-fleet": scope }); // app fetches carry it
  await page.request.post("/api/__test__/fleet/reset", { headers: { "x-e2e-fleet": scope } });
});

async function openFleet(page) {
  // Fleet lives in the Box group of the consolidated settings dialog (host console), opened
  // from the header hamburger → app drawer → Settings (folded in from the old Box rail surface).
  await page.getByTestId("header-menu").click();
  await page.getByTestId("app-drawer").getByRole("button", { name: "Settings", exact: true }).click();
  await page.locator(".settings-overlay .pl-sidenav").getByRole("tab", { name: "Agents", exact: true }).click();
}

async function openAgents(page) {
  await page.goto("/app/", { waitUntil: "load" });
  await openFleet(page);
}

// Fleet lives in the consolidated settings dialog (a modal) now, so its backdrop intercepts
// the topbar switcher — close it before interacting with the top bar.
async function closeOverlay(page) {
  await page.locator(".settings-overlay .pl-dialog__close").click();
  await expect(page.locator(".settings-overlay")).toHaveCount(0);
}

test("Fleet tab lists the host (Main) + peers, host active by default", async ({ page }) => {
  await openAgents(page);
  // The pane title matches its nav entry.
  await expect(page.getByRole("heading", { name: "Agents", exact: true })).toBeVisible();
  await expect(page.getByText(/^Agents on this computer and the ones you've paired · \d+$/)).toBeVisible();
  // The host self-registers — it's always present + badged "Main", and focused
  // (active) when no peer is — so the panel is never "0 agents".
  const hostRow = page.locator(".fleet-row.active");
  await expect(hostRow.locator(".fleet-name")).toContainText("main");
  await expect(hostRow.locator(".pl-badge")).toHaveText(["Main"]); // DS Badge (#832) — no "active" badge
  // Port and process id are in the name's hover text, never on the row; nor is any internal name.
  await expect(hostRow.getByTestId("fleet-name-tip")).toHaveAttribute("title", /Port \d+/);
  const rows = page.locator(".fleet-list").first();
  await expect(rows).not.toContainText(/pid|delegate_to|this instance|Box runtime/);
  for (const row of await page.locator(".fleet-row:not(.fleet-row--found)").all()) {
    expect(await row.locator(".pl-badge").count()).toBeLessThanOrEqual(2);
  }
  // The header chip names what it holds.
  await page.getByRole("button", { name: "Network & ports" }).click();
  await expect(page.getByRole("dialog", { name: "Network & ports" })).toBeVisible();
  await page.keyboard.press("Escape");
  // Closing hands focus back to the opener; the sibling Computer settings button opens from the keyboard.
  await expect(page.getByRole("button", { name: "Network & ports" })).toBeFocused();
  const computer = page.getByRole("button", { name: "Computer settings" });
  await computer.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("dialog", { name: "Computer settings" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(computer).toBeFocused();
  await expect(page.locator(".fleet-row", { hasText: "ava" })).toBeVisible();
  await expect(page.locator(".fleet-row", { hasText: "roxy" })).toBeVisible();
  // The host row has no stop/remove (can't act on itself); peers do.
  await expect(page.locator(".fleet-row", { hasText: "main" }).getByRole("button")).toHaveCount(0);
});

// ── Manual roster reordering (#3197) ─────────────────────────────────────────────────────
// The ordering math is unit-tested pure (FleetManagerPanel.test.ts); what only a rendered
// browser can prove is that the wiring holds end to end — a real drag, a real key press, the
// PUT the server accepts, and the order surviving a reload rather than living in a React cache.
const rosterNames = (page) => page.locator(".fleet-row .fleet-name");
const reorderHandle = (page, name) =>
  page.locator(".fleet-row", { hasText: name }).getByRole("button", { name: new RegExp(`^Reorder ${name}\\b`) });

test("Fleet Config: the arrow keys reorder from the handle, and the order survives a reload (#3197)", async ({ page }) => {
  await openAgents(page);
  await expect(rosterNames(page)).toHaveText([/main/, /ava/, /roxy/]);

  // A member row carries exactly ONE reorder control now — the grip. The always-visible
  // move-up / move-down button pair is retired; the row's width went back to the roster, and
  // the keys travel on the handle (its accessible name, aria-keyshortcuts, and its tooltip).
  const roxy = page.locator(".fleet-row", { hasText: "roxy" });
  await expect(roxy.getByRole("button", { name: /^Move roxy/ })).toHaveCount(0);
  const handle = reorderHandle(page, "roxy");
  await expect(handle).toHaveAttribute("aria-keyshortcuts", "ArrowUp ArrowDown");
  await expect(handle).toHaveAttribute("draggable", "true");

  // ↑ on the focused handle moves the row one slot — the accessible, non-pointer path.
  await handle.focus();
  await page.keyboard.press("ArrowUp");
  await expect(rosterNames(page)).toHaveText([/main/, /roxy/, /ava/]);
  // …and it is ANNOUNCED. With no move buttons on screen there is no other feedback that the
  // press did anything: a silent live region is the one failure a visual review never catches.
  await expect(page.locator(".fleet-reorder-status")).toHaveText("Moved roxy to position 2 of 3.");
  // Focus rides the moved row, so a second press keeps reordering the same member.
  await expect(handle).toBeFocused();

  // A press at the boundary is a no-op that SAYS so rather than going quiet.
  await reorderHandle(page, "ava").focus();
  await page.keyboard.press("ArrowDown");
  await expect(page.locator(".fleet-reorder-status")).toHaveText("ava is already last.");
  await expect(rosterNames(page)).toHaveText([/main/, /roxy/, /ava/]);

  // The order is the SERVER's now: a reload re-reads GET /api/fleet and gets it back.
  await page.reload({ waitUntil: "load" });
  await openFleet(page);
  await expect(rosterNames(page)).toHaveText([/main/, /roxy/, /ava/]);
});

test("Fleet Config: dragging a member's handle onto another row reorders the roster (#3197)", async ({ page }) => {
  await openAgents(page);
  await expect(rosterNames(page)).toHaveText([/main/, /ava/, /roxy/]);

  // Drive the pointer directly rather than locator.dragTo(): dragTo goes through Playwright's own
  // drag helper, so it can pass over an interaction a real mouse would not start. These are plain
  // mouse events — the browser's native HTML5 drag machinery does the rest, or nothing does.
  const host = page.locator(".fleet-row", { has: page.getByTestId("fleet-badge-main") });
  const from = (await reorderHandle(page, "roxy").boundingBox())!;
  const to = (await host.boundingBox())!;
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2);
  await page.mouse.down();
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2 - 12, { steps: 5 });
  await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, { steps: 15 });

  // Mid-drag: the row under the pointer marks the slot the drop lands in, and the dragged row
  // dims. This is the ONLY feedback a drag has besides the ghost — a drag with neither reads as
  // broken even when it works, which is how this arrived as a bug report.
  await expect(host).toHaveClass(/drop-target/);
  await expect(page.locator(".fleet-row", { hasText: "roxy" })).toHaveClass(/dragging/);

  // One more move before releasing. Asserting mid-drag idles the pointer, and a drag session that
  // idles then gets a bare mouseup does not deliver a drop in WebKit — a test artefact, not a
  // product bug (the no-pause path drops fine there), but it makes the release deterministic.
  await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2 + 3, { steps: 3 });
  await page.mouse.up();
  await expect(rosterNames(page)).toHaveText([/roxy/, /main/, /ava/]);
  await expect(page.locator(".fleet-row.drop-target")).toHaveCount(0); // the marker clears on drop

  await page.reload({ waitUntil: "load" });
  await openFleet(page);
  await expect(rosterNames(page)).toHaveText([/roxy/, /main/, /ava/]);
});

// ── New agent: the two-step archetype flow (pick → set up) ─────────────────────────
// Step 1 is the card picker only (no name, no config); Next opens the set-up DIALOG —
// name first (pre-filled from the archetype), the bundle's config_inputs as real fields
// (short label + help line, the Settings folder picker for `path`, a labelled switch for
// booleans), Advanced collapsed. Back returns to the picker keeping every choice.

const setupDialog = (page) => page.locator(".archetype-setup-dialog");
const nextButton = (page) => page.getByRole("button", { name: /^Next/ });
const createButton = (page) => setupDialog(page).getByRole("button", { name: /^Create/ });

// Pick a card on step 1, then Next → the set-up dialog.
async function pickAndNext(page, label) {
  await page.locator(".pl-radiocard", { hasText: label }).click();
  await nextButton(page).click();
  await expect(setupDialog(page)).toBeVisible();
}

test("New agent → pick → set up → create navigates into the new agent", async ({ page }) => {
  await openAgents(page);
  await page.getByRole("button", { name: "New agent" }).click();
  await expect(page.getByRole("heading", { name: "New agent" })).toBeVisible();
  await expect(page.locator(".pl-radiocard")).toHaveCount(2); // DS RadioCard, from GET /api/archetypes (Custom filtered out)
  // Step 1 is cards only — the name lives on step 2.
  await expect(page.getByLabel("Agent name")).toHaveCount(0);
  await pickAndNext(page, "Product Manager");
  // The name is pre-filled from the archetype label.
  await expect(setupDialog(page).getByLabel("Agent name")).toHaveValue("product-manager");
  await setupDialog(page).getByLabel("Agent name").fill("newbot");
  await createButton(page).click();
  // Create lands the operator IN the new agent's console — the id is the URL slug
  // (ADR 0042, the same navigation the FleetSwitcher uses).
  await expect(page).toHaveURL(/\/app\/agent\/newbot-ab12\//);
  await expect(page.getByTestId("fleet-switcher")).toContainText("newbot");
});

test("New agent → a bundle's MCP inputs sit under Advanced and ride the create (#2041)", async ({ page }) => {
  await openAgents(page);
  let posted = null;
  await page.route("**/api/fleet", async (route) => {
    if (route.request().method() === "POST") posted = route.request().postDataJSON();
    return route.continue();
  });
  await page.getByRole("button", { name: "New agent" }).click();
  await pickAndNext(page, "Product Manager");

  // The GitHub token (MCP input) + the Brave secret are env-fallback plumbing → Advanced,
  // collapsed; the collapsed section still says a connection wants a value.
  const dialog = setupDialog(page);
  await expect(dialog.getByLabel("GitHub token")).toHaveCount(0);
  await expect(dialog.getByText(SOFT_GATE_HINT_COLLAPSED, { exact: true })).toBeVisible();
  await dialog.getByRole("button", { name: "Advanced" }).click();
  await expect(dialog.getByLabel("Brave API key")).toBeVisible();
  await dialog.getByLabel("GitHub token").fill("ghp_secret");

  await dialog.getByLabel("Agent name").fill("ghbot");
  await createButton(page).click();
  await expect(page).toHaveURL(/\/app\/agent\/ghbot-ab12\//);
  expect(posted?.inputs).toEqual({ github_token: "ghp_secret" });
  // The Brave secret was left blank → dropped (env-only fallback), not sent as an empty value.
  expect(posted?.secrets ?? []).toEqual([]);
});

test("New agent: every card has its own 'What's included' preview (#2041)", async ({ page }) => {
  await openAgents(page);
  await page.getByRole("button", { name: "New agent" }).click();
  await page.getByRole("button", { name: "What's included in Product Manager" }).click();
  const dialog = page.locator(".pl-dialog", { hasText: "What's included" });
  await expect(dialog.getByText("MCP servers: GitHub (needs token)")).toBeVisible();
  await expect(dialog.getByText("Secrets: Brave API key")).toBeVisible();
});

// ── New agent: "From a bundle URL" + opt-in preview archetypes ───────────────────────
// The third source: paste a bundle's git URL (+ ref) → the read-only peek shows what it
// installs and asks for an explicit trust ack on a non-official source → the SAME set-up
// dialog → Create posts `bundle` + `ref`. Held catalog archetypes appear only behind
// Advanced ▸ "Show preview archetypes", badged "Preview", and the choice sticks per console.

test("New agent → From a bundle URL → preview + trust → set up → create posts bundle + ref", async ({ page }) => {
  await openAgents(page);
  let posted = null;
  await page.route("**/api/fleet", async (route) => {
    if (route.request().method() === "POST") posted = route.request().postDataJSON();
    return route.continue();
  });
  await page.getByRole("button", { name: "New agent" }).click();
  await page.getByRole("tab", { name: "From a bundle URL" }).click();

  // A non-git URL is refused before anything is fetched.
  const urlField = page.getByLabel("Repository URL");
  await urlField.fill("not a repo");
  await page.getByRole("button", { name: "Look up" }).click();
  await expect(page.locator(".bundle-url-source").getByRole("alert")).toContainText("isn't a git repository URL");

  // A GitHub /tree/<ref> page URL folds to repo + ref.
  await urlField.fill("https://github.com/acme/analyst-archetype/tree/v0.1.0");
  await page.getByRole("button", { name: "Look up" }).click();
  const preview = page.locator(".bundle-url-preview");
  await expect(preview).toContainText("github.com/acme/analyst-archetype@v0.1.0");
  await expect(page.getByLabel("Ref (optional)")).toHaveValue("v0.1.0");
  await expect(preview).toContainText("What it installs");
  await expect(preview.locator(".archetype-preview-member")).toHaveCount(3);
  await expect(preview).toContainText("built-in");
  await expect(preview).toContainText("It will ask for: Data folders");
  await expect(preview).toContainText("isn't an official source");

  // Next waits for the trust ack.
  const next = page.getByRole("button", { name: /^Next/ });
  await expect(next).toBeDisabled();
  await preview.getByText("I trust this repository").click();
  await expect(next).toBeEnabled();
  await next.click();

  const dialog = setupDialog(page);
  await expect(dialog).toContainText("Set up Analyst");
  await expect(dialog).toContainText("installs 3 plugins");
  await expect(dialog.getByLabel("Agent name")).toHaveValue("analyst");
  await dialog.getByLabel("Agent name").fill("databot");
  // The bundle's required config_inputs answer hard-gates Create, exactly like a catalog card.
  await expect(createButton(page)).toBeDisabled();
  await dialog.getByLabel("Data folders").fill("/Users/me/data");
  await createButton(page).click();
  await expect(page).toHaveURL(/\/app\/agent\/databot-ab12\//);
  expect(posted?.bundle).toBe("https://github.com/acme/analyst-archetype");
  expect(posted?.ref).toBe("v0.1.0");
  expect(posted?.requires_tools).toEqual(["data_query", "data_chart"]);
  expect(posted?.config_inputs).toEqual({ "data.data_dirs": "/Users/me/data" });
});

test("New agent → From a bundle URL: an unreadable repo shows the server's reason", async ({ page }) => {
  await openAgents(page);
  await page.getByRole("button", { name: "New agent" }).click();
  await page.getByRole("tab", { name: "From a bundle URL" }).click();
  await page.getByLabel("Repository URL").fill("https://github.com/acme/missing-archetype");
  await page.getByRole("button", { name: "Look up" }).click();
  await expect(page.locator(".bundle-url-source").getByRole("alert")).toContainText("repository not found");
  await expect(page.getByRole("button", { name: /^Next/ })).toBeDisabled();
});

test("New agent: held archetypes stay hidden until 'Show preview archetypes', then carry a Preview badge", async ({ page }) => {
  await openAgents(page);
  await page.getByRole("button", { name: "New agent" }).click();
  await expect(page.locator(".pl-radiocard", { hasText: "Analyst" })).toHaveCount(0);
  await page.getByRole("button", { name: /^Advanced \(1\)/ }).click();
  await expect(page.locator(".pl-radiocard", { hasText: "Analyst" })).toHaveCount(0);

  await page.getByText("Show preview archetypes").click();
  const held = page.locator(".pl-radiocard", { hasText: "Analyst" });
  await expect(held).toBeVisible();
  await expect(held.locator(".pl-badge")).toHaveText("Preview");

  // Persisted per console: a reload keeps the opt-in.
  await page.reload({ waitUntil: "load" });
  await openFleet(page);
  await page.getByRole("button", { name: "New agent" }).click();
  await page.getByRole("button", { name: /^Advanced \(2\)/ }).click();
  await expect(page.locator(".pl-radiocard", { hasText: "Analyst" })).toBeVisible();
});

// ── The set-up step's hard gate (#2977/#2979/#2984) ────────────────────────────────
// A required bundle `config_inputs` answer has no env fallback — the server refuses the
// create — so Create must not be offered until it's answered. The Project Manager
// fixture is the contract-carrying, advanced archetype with two such answers, a `path`
// and a `boolean` that both carry a `help` line.

async function pickProjectManager(page) {
  await page.getByRole("button", { name: "New agent" }).click();
  await page.getByRole("button", { name: /^Advanced \(1\)/ }).click();
  await pickAndNext(page, "Project Manager");
  await expect(setupDialog(page).getByLabel("Repository path")).toBeVisible();
}

// The DS DropdownSelect trigger carries the field id (origin:key — escape the colon/dot).
const coderTrigger = (page) => page.locator('[id="config:project_board.coder"]');
const PM = ARCHETYPES.find((a) => a.id === "project-manager");
const PM_CONTRACT_NOTICE = requiresToolsNotice(PM.label, PM.requires_tools);

test("picking Project Manager shows its capability contract on the picker (#2979)", async ({ page }) => {
  await openAgents(page);
  await page.getByRole("button", { name: "New agent" }).click();
  await page.getByRole("button", { name: /^Advanced \(1\)/ }).click();
  await page.locator(".pl-radiocard", { hasText: "Project Manager" }).click();
  await expect(page.getByRole("note").filter({ hasText: PM_CONTRACT_NOTICE })).toBeVisible();
});

test("set-up renders config_inputs as real fields: short label, help line, folder picker, switch", async ({ page }) => {
  await openAgents(page);
  await pickProjectManager(page);
  const dialog = setupDialog(page);
  await expect(dialog.getByText(SETUP_REQUIRED_HELP, { exact: true })).toBeVisible();
  // Required fields are starred; the optional string and the defaulted boolean are not.
  await expect(dialog.locator(".pl-field__label", { hasText: "Repository path *" })).toBeVisible();
  await expect(dialog.locator(".pl-field__label", { hasText: "Coding delegate *" })).toBeVisible();
  await expect(dialog.locator(".pl-field__label", { hasText: "Default branch" })).not.toContainText("*");
  // The help lines render under their fields.
  await expect(dialog.getByText("The local checkout this board manages — registered as a project.")).toBeVisible();
  await expect(dialog.getByText("Off = the board stops at review; you merge.")).toBeVisible();
  // boolean → a labelled switch.
  await expect(dialog.locator(".pl-switch", { hasText: "Auto-merge green PRs" })).toBeVisible();
  // path → the Settings folder picker: Browse… opens the server-side browser ON TOP of the
  // set-up dialog, and picking a folder fills the field.
  await dialog.getByRole("button", { name: /Browse/ }).click();
  const browser = page.getByRole("dialog", { name: "Choose a folder" });
  await expect(browser).toBeVisible();
  await browser.getByRole("option", { name: "dev" }).click();
  await expect(browser.locator(".path-browser-cwd")).toHaveText("/home/op/dev");
  await browser.getByRole("button", { name: "Use this folder" }).click();
  await expect(browser).toHaveCount(0);
  await expect(dialog.getByLabel("Repository path")).toHaveValue("/home/op/dev");
});

test("Escape in the folder picker closes only the picker, not the set-up dialog or Settings", async ({ page }) => {
  await openAgents(page);
  await pickProjectManager(page);
  await setupDialog(page).getByRole("button", { name: /Browse/ }).click();
  const browser = page.getByRole("dialog", { name: "Choose a folder" });
  await expect(browser).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(browser).toHaveCount(0);
  await expect(setupDialog(page)).toBeVisible();
  // A second Escape is the set-up dialog's own → Back to the picker, Settings stays open.
  await page.keyboard.press("Escape");
  await expect(setupDialog(page)).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "New agent" })).toBeVisible();
});

test("Create stays disabled while a required bundle answer is blank; the hint says why (#2977)", async ({ page }) => {
  await openAgents(page);
  await pickProjectManager(page);
  await setupDialog(page).getByLabel("Agent name").fill("pmbot");
  await expect(createButton(page)).toBeDisabled();
  await expect(setupDialog(page).getByText(HARD_GATE_HINT, { exact: true })).toBeVisible();
  await setupDialog(page).getByLabel("Repository path").fill("/Users/me/dev/repo");
  await expect(createButton(page)).toBeDisabled();
});

test("the coding-delegate dropdown lists ONLY acp delegates (#2934)", async ({ page }) => {
  await openAgents(page);
  await pickProjectManager(page);
  await coderTrigger(page).click();
  await expect(page.getByRole("menuitemradio", { name: "coder", exact: true })).toBeVisible();
  await expect(page.getByRole("menuitemradio", { name: "opus", exact: true })).toHaveCount(0);
  await expect(page.getByRole("menuitemradio", { name: "peer-pm", exact: true })).toHaveCount(0);
  await page.keyboard.press("Escape");
  // That Escape closed the dropdown only — the set-up dialog stays.
  await expect(setupDialog(page)).toBeVisible();
});

test("Back keeps every answer; Enter in Name submits once ungated (#2979)", async ({ page }) => {
  await openAgents(page);
  const posted = [];
  await page.route("**/api/fleet", async (route) => {
    if (route.request().method() === "POST") posted.push(route.request().postDataJSON());
    return route.continue();
  });
  await pickProjectManager(page);
  const dialog = setupDialog(page);
  const name = dialog.getByLabel("Agent name");
  await name.fill("pmbot");
  // Gated: Enter does nothing.
  await name.press("Enter");
  await expect(createButton(page)).toBeDisabled();

  await dialog.getByLabel("Repository path").fill("/Users/me/dev/repo");
  await coderTrigger(page).click();
  await page.getByRole("menuitemradio", { name: "coder", exact: true }).click();
  await dialog.locator(".pl-switch", { hasText: "Auto-merge green PRs" }).click();

  // Back → the picker with Project Manager still selected; Next → everything still there.
  await dialog.getByRole("button", { name: /^Back/ }).click();
  await expect(setupDialog(page)).toHaveCount(0);
  await expect(page.locator(".pl-radiocard--selected", { hasText: "Project Manager" })).toBeVisible();
  await nextButton(page).click();
  await expect(setupDialog(page).getByLabel("Agent name")).toHaveValue("pmbot");
  await expect(setupDialog(page).getByLabel("Repository path")).toHaveValue("/Users/me/dev/repo");

  await expect(createButton(page)).toBeEnabled();
  await setupDialog(page).getByLabel("Agent name").press("Enter");
  await expect(page).toHaveURL(/\/app\/agent\/pmbot-ab12\//);
  expect(posted).toHaveLength(1);
  expect(posted[0].config_inputs).toEqual({
    "project_board.repo": "/Users/me/dev/repo",
    "project_board.coder": "coder",
    "project_board.auto_merge": true,
  });
  // The contract rides along so the member's workspace.yaml records it (ADR 0100).
  expect(posted[0].requires_tools).toEqual(["github_create_issue"]);
  expect(posted[0].bundle).toBe("https://github.com/protoLabsAI/project-manager-archetype");
});

test("stop a running agent flips its status dot", async ({ page }) => {
  await openAgents(page);
  const ava = page.locator(".fleet-row", { hasText: "ava" });
  // ava starts running; if a prior test already stopped it, the Start button is shown instead.
  const stop = ava.getByRole("button", { name: "Stop" });
  if (await stop.count()) {
    await stop.click();
    // Stopped agents drop the success dot and surface a Start button.
    await expect(ava.getByRole("button", { name: "Start" })).toBeVisible();
    await expect(ava.locator(".pl-dot--success")).toHaveCount(0);
  }
});

test("topbar switcher navigates to an agent by slug", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  const trigger = page.getByTestId("fleet-switcher");
  await expect(trigger).toBeVisible(); // present because the mock fleet has agents
  await trigger.click();
  const roxy = page.getByRole("menuitem", { name: /roxy/ });
  await expect(roxy).toBeVisible();
  await roxy.click();
  // Slug routing (ADR 0042): picking an agent navigates to its own URL — each window is its
  // own agent. After the nav, the console is focused on roxy.
  await expect(page).toHaveURL(/\/app\/agent\/roxy\//);
  await expect(page.getByTestId("fleet-switcher")).toContainText("roxy");
});

test("a fleet row's name links to that agent's own window (#2240)", async ({ page }) => {
  await openAgents(page);
  // A peer's name is the click-through — a real <a href> (so cmd/middle-click opens it in a
  // new window), pointing at the SLUG: the stable id, never the editable display name.
  const roxy = page.locator(".fleet-row", { hasText: "roxy" }).locator(".fleet-name-link");
  await expect(roxy).toHaveAttribute("href", /\/agent\/roxy\/$/);
  // The focused agent's own row stays plain text — a link there is just a reload.
  await expect(page.locator(".fleet-row.active .fleet-name-link")).toHaveCount(0);
  await roxy.click();
  await expect(page).toHaveURL(/\/app\/agent\/roxy\//);
});

test("a member that IS a delegate can be unlinked from its row (#2266)", async ({ page }) => {
  // Stub the slug-scoped registry so ava reads as an existing delegate, and capture the
  // removal. Stateful on purpose: after the DELETE the list comes back empty, and the row
  // flipping to the add button is the ONLY success feedback the panel gives (no toast).
  let delegates = [{ name: "ava", type: "a2a", url: "http://127.0.0.1:7890/a2a" }];
  let deleted = null;
  await page.route("**/api/delegates", async (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    return route.fulfill({ json: { delegates } });
  });
  await page.route("**/api/delegates/*", async (route) => {
    if (route.request().method() !== "DELETE") return route.fallback();
    deleted = decodeURIComponent(new URL(route.request().url()).pathname.split("/").pop());
    delegates = [];
    return route.fulfill({ json: { ok: true, message: "Removed.", delegates } });
  });

  await openAgents(page);
  const ava = page.locator(".fleet-row", { hasText: "ava" });
  await expect(ava.getByTestId("fleet-badge-delegate")).toHaveText("Delegate"); // the state badge
  await ava.getByRole("button", { name: "Stop handing work to ava" }).click();

  await expect.poll(() => deleted).toBe("ava"); // removal lands on the FOCUSED agent's registry
  await expect(ava.getByTestId("fleet-badge-delegate")).toHaveCount(0);
  // ...and the add button is back, so the gesture is symmetric rather than one-way.
  await expect(ava.getByRole("button", { name: "Let this agent hand work to ava" })).toBeVisible();
});

test("host without delegates: add → 404 → Enable delegates → retried add succeeds (#797)", async ({ page }, testInfo) => {
  // The focused agent (host) doesn't serve /api/delegates until the plugin is enabled;
  // enabling goes through the dedicated /api/plugins/{id}/enabled endpoint and the reload
  // hot-mounts the routes, so the retry lands without a restart.
  let enabled = false;
  let delegatePosts = 0;
  let enablePosts = 0;
  // A snapshot, not a per-request route.fetch() proxy: the switcher polls /api/fleet every 3s,
  // so a poll is routinely in flight at teardown (see routeSnapshot.ts). Nothing here changes
  // the fleet itself, and the snapshot reads this test's private scope.
  await routeSnapshot(
    page,
    "/api/fleet",
    (json) => {
      for (const a of json.agents) if (!a.host) a.a2a = `http://127.0.0.1:${a.port}/a2a`;
    },
    { headers: { "x-e2e-fleet": fleetScope(testInfo) } },
  );
  await page.route("**/api/delegates", async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    delegatePosts += 1;
    if (!enabled) return route.fulfill({ status: 404, json: { detail: "Not Found" } });
    return route.fulfill({ json: { ok: true } });
  });
  await page.route("**/api/plugins/*/enabled", async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    enablePosts += 1;
    enabled = true;
    return route.fulfill({ json: { ok: true, enabled: true, reloaded: true, restart_recommended: false } });
  });

  await openAgents(page);
  await page
    .locator(".fleet-row", { hasText: "ava" })
    .getByRole("button", { name: "Let this agent hand work to ava" })
    .click();

  const error = page.locator(".pl-alert--error");
  await expect(error).toContainText("can't hold delegates");
  await page.getByTestId("enable-delegates").click();

  await expect.poll(() => enablePosts).toBe(1); // delegates enabled via the dedicated endpoint
  await expect.poll(() => delegatePosts).toBe(2); // the 404'd attempt + the post-enable retry
  await expect(error).toHaveCount(0); // retry succeeded -> error cleared
});

test("rename edits the display name; the id/slug stays", async ({ page }) => {
  await openAgents(page);
  const row = page.locator(".fleet-row", { hasText: "ava" });
  await row.getByRole("button", { name: /Rename/ }).click();
  const input = page.getByLabel("New agent name");
  await input.fill("nova");
  await input.press("Enter");

  const renamed = page.locator(".fleet-row", { hasText: "nova" });
  await expect(renamed).toBeVisible();
  // The slug (stable id) is untouched: switching to the renamed agent still
  // navigates to its original id URL.
  await closeOverlay(page);
  await page.getByTestId("fleet-switcher").click();
  await page.getByRole("menuitem", { name: /nova/ }).click();
  await expect(page).toHaveURL(/\/app\/agent\/ava\//);
});

test("discover → add to fleet → switch into the remote member (ADR 0042 §I)", async ({ page }) => {
  await openAgents(page);
  await page.getByRole("button", { name: /Discover agents/ }).click();
  // Address the two lists by their OWN selectors: a discovery result is `--found`, a member
  // is not. They share the row shape, so a bare `.fleet-row` matched both the instant the
  // add landed and strict-mode-flaked under load.
  const found = page.locator(".fleet-row--found", { hasText: "remy" });
  await expect(found).toBeVisible();

  await found.getByRole("button", { name: "Add to this fleet without a token (a switchable remote member — for an open remote)" }).click();

  // …and it leaves the found list: an agent that's already a member must not keep offering
  // "Add to this fleet", which would 400. (The re-scan satisfies this too — the point of the
  // contract is the end state, not which of the two paths got there first.)
  await expect(page.locator(".fleet-row--found", { hasText: "remy" })).toHaveCount(0);

  // Now a fleet member: remote tag + its URL, no start/stop controls.
  const member = page.locator(".fleet-row:not(.fleet-row--found)", { hasText: "http://192.168.5.50:7871" });
  await expect(member).toBeVisible();
  await expect(member.getByText("Remote", { exact: true })).toBeVisible();
  await expect(member.getByRole("button", { name: "Stop" })).toHaveCount(0);

  // And switchable: the topbar switcher navigates to its slug window, where the hub
  // proxies the console (the mock strips /agents/<slug>/ — the app boots normally).
  await closeOverlay(page);
  await page.getByTestId("fleet-switcher").click();
  await page.getByRole("menuitem", { name: /remy/ }).click();
  await expect(page).toHaveURL(/\/app\/agent\/remy-re01\//);
  await expect(page.getByTestId("fleet-switcher")).toContainText("remy");

  // Unregister from the fleet manager (the remote agent itself is untouched). Fleet is a
  // host-console-only Box section now (2026-06 settings consolidation), so return to the host
  // console first — the member window we navigated into doesn't carry the Box group.
  await openAgents(page);
  await page.locator(".fleet-row", { hasText: "remy" })
    .getByRole("button", { name: /Remove from this fleet/ }).click();
  await expect(page.locator(".fleet-row", { hasText: "remy" })).toHaveCount(0);
});

// ── Agent pairing (ADR 0113) — Pair… / Re-pair and the auth badge ─────────────────────

test("discovered row: Pair… is primary; the code formats as typed; pairing adds a paired member", async ({ page }) => {
  let pairBody = null;
  page.on("request", (r) => {
    if (r.url().endsWith("/api/fleet/remotes/pair")) pairBody = r.postDataJSON();
  });
  await openAgents(page);
  await page.getByRole("button", { name: /Discover agents/ }).click();
  const found = page.locator(".fleet-row--found", { hasText: "remy" });
  await found.getByRole("button", { name: "Pair…" }).click();

  const dialog = page.getByRole("dialog", { name: "Pair with remy" });
  await expect(dialog).toBeVisible();
  // The URL is prefilled from discovery and editable; focus starts in the code field.
  await expect(dialog.getByLabel("URL")).toHaveValue("http://192.168.5.50:7871");
  const code = dialog.getByTestId("fleet-pair-code");
  await expect(code).toBeFocused();
  await expect(dialog.getByRole("button", { name: "Pair", exact: true })).toBeDisabled();
  await expect(dialog.locator(".setting-desc")).toContainText("Settings ▸ Paired devices ▸ Pair an agent and type the code it shows. It expires in 5 minutes.");
  const command = page.getByText("Or run protoagent pair on that computer.");
  await expect(command).not.toBeVisible();
  const info = dialog.getByRole("button", { name: "More about pairing an agent" });
  // Reach help through the keyboard, past the network checkbox and URL field.
  await code.press("Shift+Tab");
  await page.keyboard.press("Shift+Tab");
  await page.keyboard.press("Shift+Tab");
  await expect(info).toBeFocused();
  await info.press("Enter");
  await expect(command).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(command).not.toBeVisible();
  await expect(info).toBeFocused();
  await expect(dialog).toBeVisible();
  // Lower-case with a space in it — the field upper-cases and re-dashes as it goes.
  await code.pressSequentially("7kq2m x9d4p");
  await expect(code).toHaveValue("7KQ2M-X9D4P");
  // A plain-http LAN address (ADR 0113 D10): the warning and its REQUIRED opt-in gate Pair.
  await expect(dialog.getByRole("alert")).toContainText("unencrypted on your network");
  await expect(dialog.getByRole("button", { name: "Pair", exact: true })).toBeDisabled();
  await dialog.getByText("I trust this network — send it unencrypted").click();
  await dialog.getByRole("button", { name: "Pair", exact: true }).click();

  await expect(dialog).toHaveCount(0);
  await expect(page.getByText("remy is now one of your agents.")).toBeVisible();
  expect(pairBody).toEqual({ url: "http://192.168.5.50:7871", code: "7KQ2M-X9D4P", allow_insecure: true });
  await expect(page.locator(".fleet-row--found", { hasText: "remy" })).toHaveCount(0);
  const member = page.locator(".fleet-row:not(.fleet-row--found)", { hasText: "http://192.168.5.50:7871" });
  await expect(member.getByTestId("fleet-auth-badge")).toHaveText("paired");
});

test("Pair…: an expired code toasts the server's detail verbatim and keeps the dialog open", async ({ page }) => {
  await openAgents(page);
  await page.getByRole("button", { name: /Discover agents/ }).click();
  await page.locator(".fleet-row--found", { hasText: "remy" }).getByRole("button", { name: "Pair…" }).click();
  const dialog = page.getByRole("dialog", { name: "Pair with remy" });
  await dialog.getByTestId("fleet-pair-code").fill("expir-ed000");
  await dialog.getByText("I trust this network — send it unencrypted").click();
  await dialog.getByRole("button", { name: "Pair", exact: true }).click();
  await expect(page.getByText("that code is invalid or expired — generate a new one on the remote")).toBeVisible();
  await expect(dialog).toBeVisible(); // the operator fixes the code, not re-opens the dialog
});

test("Pair by URL: an http NAME the hub resolves to a LAN address reveals the opt-in after its 400", async ({ page }) => {
  await openAgents(page);
  await page.getByRole("button", { name: "Pair by URL…" }).click();
  const dialog = page.getByRole("dialog", { name: "Pair with a remote agent" });
  await expect(dialog.getByLabel("URL")).toBeFocused(); // nothing prefilled — start at the URL
  await dialog.getByLabel("URL").fill("http://studio.local:7870");
  await dialog.getByTestId("fleet-pair-code").fill("7KQ2M-X9D4P");
  // A name can't be classified in the browser — no warning up front…
  await expect(dialog.getByRole("alert")).toHaveCount(0);
  await dialog.getByRole("button", { name: "Pair", exact: true }).click();
  // …the hub's refusal is shown verbatim, and the opt-in appears.
  await expect(page.getByText(/plain http to studio\.local would send the pairing code and token in cleartext/)).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Pair", exact: true })).toBeDisabled();
  await dialog.getByText("I trust this network — send it unencrypted").click();
  await dialog.getByRole("button", { name: "Pair", exact: true }).click();
  await expect(dialog).toHaveCount(0);
});

test("Add a remote by URL: a token to a plain-http LAN address needs the same opt-in", async ({ page }) => {
  await openAgents(page);
  await page.getByRole("button", { name: "Add a remote by URL" }).click();
  const form = page.locator(".fleet-add-remote");
  await form.getByLabel("Name").fill("lanny");
  await form.getByLabel("URL").fill("http://192.168.7.7:7870");
  // No token → nothing to protect → no warning.
  await expect(form.getByRole("alert")).toHaveCount(0);
  await form.getByLabel(/Token/).fill("s3cret");
  await expect(form.getByRole("alert")).toContainText("unencrypted on your network");
  await expect(form.getByRole("button", { name: "Add to fleet" })).toBeDisabled();
  await form.getByText("I trust this network — send it unencrypted").click();
  await expect(form.getByRole("button", { name: "Add to fleet" })).toBeEnabled();
  // A tailnet URL clears the question (and the consent — it was for another host).
  await form.getByLabel("URL").fill("http://100.64.1.2:7870");
  await expect(form.getByRole("alert")).toHaveCount(0);
});

test("remote rows show the auth verdict; Re-pair re-tokens a rejected member in place", async ({ page }, testInfo) => {
  await page.request.post("/api/__test__/fleet/seed-remotes", { headers: { "x-e2e-fleet": fleetScope(testInfo) } });
  await openAgents(page);
  const rex = page.locator(".fleet-row", { hasText: "rex" });
  const nova = page.locator(".fleet-row", { hasText: "nova" });
  const orbit = page.locator(".fleet-row", { hasText: "orbit" });
  await expect(rex.getByTestId("fleet-auth-badge")).toHaveText("token rejected — re-pair");
  await expect(nova.getByTestId("fleet-auth-badge")).toHaveText("not paired");
  await expect(orbit.getByTestId("fleet-auth-badge")).toHaveText("paired");
  await expect(page.locator(".fleet-row", { hasText: "opal" }).getByTestId("fleet-auth-badge")).toHaveText("open — no token needed");
  await expect(nova.getByRole("button", { name: "Pair…" })).toBeVisible();

  await rex.getByRole("button", { name: "Re-pair" }).click();
  const dialog = page.getByRole("dialog", { name: "Re-pair rex" });
  // Re-pair targets THIS member's URL — editing it would add a second member instead.
  await expect(dialog.getByLabel("URL")).toHaveValue("http://100.64.0.21:7870");
  await expect(dialog.getByLabel("URL")).toHaveAttribute("readonly", "");
  // A tailnet address is WireGuard underneath — no plaintext warning (ADR 0113 D10).
  await expect(dialog.getByRole("alert")).toHaveCount(0);
  await dialog.getByTestId("fleet-pair-code").fill("ABCDE-FGHIJ");
  await dialog.getByRole("button", { name: "Re-pair", exact: true }).click();
  await expect(page.getByText("Its new access token is saved on this computer.")).toBeVisible();
  await expect(rex.getByTestId("fleet-auth-badge")).toHaveText("paired");
});

test("discovered row: the delegate link pairs first, then links the hub's proxy URL (ADR 0113 D4)", async ({ page }) => {
  let delegateBody = null;
  await page.route("**/api/delegates", async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    delegateBody = route.request().postDataJSON();
    return route.fulfill({ json: { ok: true } });
  });
  await openAgents(page);
  await page.getByRole("button", { name: /Discover agents/ }).click();
  await page
    .locator(".fleet-row--found", { hasText: "remy" })
    .getByRole("button", { name: "Pair, then let this agent hand work to remy" })
    .click();
  const dialog = page.getByRole("dialog", { name: "Pair with remy" });
  await expect(dialog.getByLabel("Also add it as a delegate of this agent")).toBeChecked();
  await dialog.getByTestId("fleet-pair-code").fill("7KQ2M-X9D4P");
  await dialog.getByText("I trust this network — send it unencrypted").click();
  await dialog.getByRole("button", { name: "Pair", exact: true }).click();
  // The hub-loopback proxy (carries the paired token) — never the remote's raw <url>/a2a.
  await expect.poll(() => delegateBody).toMatchObject({ name: "remy", type: "a2a", url: "http://127.0.0.1:7871/agents/remy-pr01/a2a" });
});

test("a REMOTE member's window can't write hub-box delegate URLs; the link is disabled with a reason", async ({ page }, testInfo) => {
  await page.request.post("/api/__test__/fleet/seed-remotes", { headers: { "x-e2e-fleet": fleetScope(testInfo) } });
  // Give every member an a2a so the only thing disabling the button is the focus rule.
  await routeSnapshot(
    page,
    "/api/fleet",
    (json) => {
      for (const a of json.agents) if (!a.a2a) a.a2a = `http://127.0.0.1:${a.port}/a2a`;
    },
    { headers: { "x-e2e-fleet": fleetScope(testInfo) } },
  );
  await page.goto("/app/agent/orbit-re04/", { waitUntil: "load" });
  await page.getByTestId("header-menu").click();
  await page.getByTestId("app-drawer").getByRole("button", { name: "Settings", exact: true }).click();
  const fleetTab = page.locator(".settings-overlay .pl-sidenav").getByRole("tab", { name: "Agents", exact: true });
  // Fleet is a host-console Box section; if this remote window doesn't carry it, there is no
  // gesture to guard — the pure rule is unit-tested in agentPairing.test.ts.
  if ((await fleetTab.count()) === 0) test.skip(true, "no Fleet section in a remote member window");
  await fleetTab.click();
  const link = page.locator(".fleet-row", { hasText: "ava" }).getByRole("button", { name: /remote agent on another machine/ });
  await expect(link).toBeDisabled();
});

// ── Folded-in fleet controls (#1733 quick-chat + #1769 toggle → the Fleet Room) ─────
// The per-member root commands and the `Toggle Fleet Agent ▸` submorph are gone: member
// names ride the Fleet Room command's keywords, and the roster row carries DM / open /
// start / stop. These tests pin the fold — the old flows keep working, one hop away.

test("⌘K root: member names surface the Fleet Room; the old per-member commands are gone", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await expect(page.locator(".app-shell-main")).toBeVisible();
  await page.keyboard.press("ControlOrMeta+Shift+k");
  await expect(page.locator(".pl-cmdk__panel")).toBeVisible();
  const input = page.locator(".pl-cmdk__panel .pl-cmdk-commands__input");
  // The toggle submorph is folded away.
  await input.fill("Toggle Fleet Agent");
  await expect(page.getByRole("option", { name: "Toggle Fleet Agent" })).toHaveCount(0);
  // Typing a member's name routes to the room (roster keywords), not a per-member row.
  await input.fill("ava");
  await expect(page.getByRole("option", { name: "Fleet Room" })).toBeVisible();
  await expect(page.getByRole("option", { name: /^ava\b/ })).toHaveCount(0);
  await page.getByRole("option", { name: "Fleet Room" }).click();
  await expect(page.locator(".flr")).toBeVisible();
});

test("Fleet Room roster: stop a running member, start a stopped one (folded #1769)", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await openFleetRoom(page);
  const room = page.locator(".flr");

  // Stop ava (running in baseline) straight from her roster row; the dot flips on the
  // invalidated poll. The host (main) never gets a toggle — it serves this console.
  await expect(room.locator(".flr__member", { hasText: "main" }).getByRole("button", { name: /^(Stop|Start) main$/ })).toHaveCount(0);
  await room.locator(".flr__member", { hasText: "ava" }).getByRole("button", { name: "Stop ava" }).click();
  await expect(page.locator(".pl-toast", { hasText: "Stopping ava" })).toBeVisible();
  await expect(room.locator(".flr__member", { hasText: "ava" }).locator(".flr__dot--stopped")).toBeVisible();

  // Start roxy (stopped in baseline).
  await room.locator(".flr__member", { hasText: "roxy" }).getByRole("button", { name: "Start roxy" }).click();
  await expect(page.locator(".pl-toast", { hasText: "Starting roxy" })).toBeVisible();
  await expect(room.locator(".flr__member", { hasText: "roxy" }).locator(".flr__dot--online")).toBeVisible();
});

test("Fleet Room: a parked member turn shows 'needs approval', then hands back (#2132)", async ({ page }, testInfo) => {
  // setExtraHTTPHeaders REPLACES the set — re-carry the fleet scope alongside the HITL gate.
  await page.setExtraHTTPHeaders({
    "x-e2e-fleet": `fleet-spec-${testInfo.parallelIndex}`,
    "x-e2e-hitl": "ava",
  });
  await page.goto("/app/", { waitUntil: "load" });
  await openFleetRoom(page);
  const room = page.locator(".flr");
  const ava = room.locator(".flr__member", { hasText: "ava" });

  // ava's stream emits turn.input_required → attention pill + the actionable feed row.
  await expect(ava.locator(".flr__pill--attn")).toBeVisible();
  await expect(room.locator(".flr-feed__event", { hasText: "needs your approval" }).first()).toBeVisible();

  // The answer lands (turn.resumed) — needs-approval hands back to a live "running" pill…
  await expect(ava.locator(".flr__pill--run")).toBeVisible();
  await expect(room.locator(".flr-feed__event", { hasText: "resumed — input received" }).first()).toBeVisible();

  // …and the terminal turn.usage clears it.
  await expect(ava.locator(".flr__pill--run")).toHaveCount(0, { timeout: 6000 });
  await expect(ava.locator(".flr__pill--attn")).toHaveCount(0);
});

test("Fleet Room: a member working on delegated turns shows busy with who asked, then idles (#4290)", async ({ page }, testInfo) => {
  // setExtraHTTPHeaders REPLACES the set — re-carry the fleet scope alongside the gate.
  await page.setExtraHTTPHeaders({
    "x-e2e-fleet": `fleet-spec-${testInfo.parallelIndex}`,
    "x-e2e-delegated": "ava",
  });
  await page.goto("/app/", { waitUntil: "load" });
  await openFleetRoom(page);
  const room = page.locator(".flr");
  const ava = room.locator(".flr__member", { hasText: "ava" });

  // Two delegations land at once: busy, naming the caller and the newest ask, "+1 more".
  await expect(ava.locator(".flr__pill--run")).toBeVisible();
  const line = ava.getByTestId("flr-work");
  await expect(line).toContainText("for main");
  await expect(line).toContainText("Check the release notes");
  await expect(line).toContainText("+1 more");
  await expect(room.locator(".flr-feed__event", { hasText: "is working for main" }).first()).toBeVisible();

  // One ends (its turn.usage), then the other (turn.finished alone) — back to idle.
  await expect(line).not.toContainText("+1 more", { timeout: 6000 });
  await expect(ava.locator(".flr__pill--run")).toHaveCount(0, { timeout: 6000 });
  await expect(ava.getByTestId("flr-work")).toHaveCount(0);
});

test("Fleet Room on a token-gated hub: member feeds connect and the busy state shows (#4292)", async ({ page }, testInfo) => {
  // A REAL bearer gate (`?gated=1`, mock-server.mjs mirrors auth.py): every proxied
  // /agents/<slug>/api/events must carry a token the HUB minted — a member-minted one 401s.
  const unauthorized: string[] = [];
  page.on("response", (r) => {
    if (r.status() === 401) unauthorized.push(new URL(r.url()).pathname);
  });
  await page.setExtraHTTPHeaders({
    "x-e2e-fleet": `fleet-spec-${testInfo.parallelIndex}`,
    "x-e2e-delegated": "ava",
  });
  await page.addInitScript(() => localStorage.setItem("protoagent.authToken", "e2e-operator-token"));
  await page.goto("/app/?gated=1", { waitUntil: "load" });
  await openFleetRoom(page);
  const ava = page.locator(".flr .flr__member", { hasText: "ava" });

  await expect(ava.locator(".flr__pill--run")).toBeVisible();
  await expect(ava.getByTestId("flr-work")).toContainText("for main");
  await expect(ava.locator(".flr__pill--run")).toHaveCount(0, { timeout: 6000 });
  expect(unauthorized.filter((p) => p.endsWith("/api/events"))).toEqual([]);
});

async function openFleetRoom(page) {
  // Boot readiness is asynchronous; wait until the workspace has mounted its keybindings.
  await expect(page.locator(".app-shell-main")).toBeVisible();
  await page.keyboard.press("ControlOrMeta+Shift+k");
  await expect(page.locator(".pl-cmdk__panel")).toBeVisible();
  await page.locator(".pl-cmdk__panel .pl-cmdk-commands__input").fill("Fleet Room");
  await page.getByRole("option", { name: "Fleet Room" }).click();
  await expect(page.locator(".pl-cmdk__title")).toHaveText("Fleet"); // morphed into the room
}

test("⌘K → Fleet Room: presence, DM a member (the wired chat), broadcast", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await openFleetRoom(page);
  const room = page.locator(".flr");

  // Roster with presence: the host is tagged "this instance"; a running member and a
  // stopped one both appear, encoded in the dot class (success vs the stopped default).
  await expect(room.locator(".flr__member", { hasText: "main" }).locator(".flr__tag--host")).toBeVisible();
  await expect(room.locator(".flr__member", { hasText: "ava" }).locator(".flr__dot--online")).toBeVisible();
  await expect(room.locator(".flr__member", { hasText: "roxy" }).locator(".flr__dot--stopped")).toBeVisible();

  // DM a running member — clicking it morphs into the wired chat, pointed at that member
  // (placeholder names them). Back returns to the roster.
  await room.locator(".flr__member", { hasText: "ava" }).locator(".flr__who").click();
  await expect(page.getByPlaceholder(/Message ava/i)).toBeVisible();
  // The DM header names the member (DmTitle store) — not the old generic "Direct message".
  await expect(page.locator(".pl-cmdk__title")).toHaveText("@ava");
  await page.locator(".pl-cmdk__back").click();
  await expect(room.locator(".flr__composer")).toBeVisible();

  // The bottom bar broadcasts to everyone online → a success toast.
  const composer = room.locator(".flr__composer");
  await composer.getByRole("textbox").fill("standup in 5");
  await composer.getByRole("button", { name: "Send" }).click();
  await expect(page.locator(".pl-toast", { hasText: /Broadcast to \d+ member/ })).toBeVisible();
});

test("⌘K → Fleet Room shows the roster + live activity feed side by side", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await openFleetRoom(page);
  const room = page.locator(".flr");
  // Two columns inside the dialog: roster on the left, the activity feed on the right.
  await expect(room.locator(".flr__roster")).toBeVisible();
  await expect(room.locator(".flr__activity")).toBeVisible();
  await expect(room.getByText("Fleet activity", { exact: true })).toBeVisible();
  // The feed streams each online member's event bus (/agents/<slug>/api/events) — the mock
  // pushes activity/inbox/goal frames, so a mapped event lands in the column.
  await expect(room.locator(".flr-feed__event").first()).toBeVisible({ timeout: 6000 });
});

test("⌘K → Fleet Room: @-address a member in the composer, then send opens its DM", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await openFleetRoom(page);
  const room = page.locator(".flr");
  const composer = room.locator(".flr__composer");
  // Typing "@" opens a member picker; picking sets the address chip (a PromptInput attachment).
  await composer.getByRole("textbox").fill("@ava");
  await room.locator(".flr__mention", { hasText: "ava" }).click();
  await expect(composer.locator(".pl-prompt__chip")).toContainText("@ava");
  // Type a message and send → morphs into ava's DM (the wired chat), message pre-sent.
  await composer.getByRole("textbox").fill("ship it");
  await composer.getByRole("button", { name: "Send" }).click();
  await expect(page.getByPlaceholder(/Message ava/i)).toBeVisible();
});

test("⌘K → Fleet Room: removing the @-address chip clears the target back to broadcast", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await openFleetRoom(page);
  const room = page.locator(".flr");
  const composer = room.locator(".flr__composer");
  // Address ava → a removable attachment chip.
  await composer.getByRole("textbox").fill("@ava");
  await room.locator(".flr__mention", { hasText: "ava" }).click();
  await expect(composer.locator(".pl-prompt__chip")).toContainText("@ava");
  // Removing the chip drops the target back to the read-only broadcast chip.
  await composer.getByRole("button", { name: "Remove @ava" }).click();
  await expect(composer.locator(".pl-prompt__chip")).toContainText("Everyone else");
  await expect(composer.locator(".pl-prompt__chip")).not.toContainText("@ava");
});

test("⌘K → Fleet Room: a TYPED @name addresses that member without using the picker", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await openFleetRoom(page);
  const room = page.locator(".flr");
  const composer = room.locator(".flr__composer");
  // Never touch the picker — just type "@ava <message>" and send, the way people actually
  // type. It must address ava (open its DM), NOT broadcast the literal text.
  await composer.getByRole("textbox").fill("@ava ship it");
  await composer.getByRole("button", { name: "Send" }).click();
  await expect(page.getByPlaceholder(/Message ava/i)).toBeVisible();
  await expect(page.locator(".pl-toast", { hasText: /Broadcast to/ })).toHaveCount(0);
});

// ── Sister agents get the fleet surfaces too (#1708/#1999 revisited) ───────────────────
// The three affordances used to be host-console-only, on the theory that a member window
// would be managing a fleet-of-one and could only nest. That's false for a slug window:
// /api/fleet + /api/archetypes are HUB paths (lib/api.ts `isHubPath`), so a sister agent's
// console drives the SAME fleet the host does. These pin that it stays reachable there —
// and that the window can't act on the agent serving it.

// Assert by ACTING, not by reading an aria-disabled attribute: a disabled DS MenuItem is
// pointer-events:none, so a click that lands is proof the item is live — and it also proves
// the deep-link RESOLVES, which is the half that was actually broken (the Box group was
// dropped wholesale off the host, so "Fleet settings" fell back to some other section).
test("a sister agent's window: Fleet settings opens the fleet panel from the switcher", async ({ page }) => {
  await page.goto("/app/agent/ava/", { waitUntil: "load" });
  await page.getByTestId("fleet-switcher").click();
  await page.getByRole("button", { name: "Fleet settings", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Agents", exact: true })).toBeVisible();
});

test("a sister agent's window: New agent opens the archetype picker from the switcher", async ({ page }) => {
  await page.goto("/app/agent/ava/", { waitUntil: "load" });
  await page.getByTestId("fleet-switcher").click();
  await page.getByRole("button", { name: "New agent", exact: true }).click();
  await expect(page.getByRole("heading", { name: "New agent" })).toBeVisible();
});

test("a sister agent's window: the ⌘K Fleet Room opens on the hub's roster", async ({ page }) => {
  await page.goto("/app/agent/ava/", { waitUntil: "load" });
  await openFleetRoom(page);
  const room = page.locator(".flr");
  // The hub's real roster — its siblings are here, not an empty fleet-of-one.
  await expect(room.locator(".flr__member", { hasText: "main" })).toBeVisible();
  await expect(room.locator(".flr__member", { hasText: "roxy" })).toBeVisible();
  // But no Stop on its OWN row: that button would kill the agent serving this window.
  await expect(
    room.locator(".flr__member", { hasText: "ava" }).getByRole("button", { name: /^(Stop|Start) ava$/ }),
  ).toHaveCount(0);
  // A sibling still toggles normally.
  await expect(room.locator(".flr__member", { hasText: "roxy" }).getByRole("button", { name: "Start roxy" })).toBeVisible();
});

test("a sister agent's window: the fleet panel won't stop or remove the agent serving it", async ({ page }) => {
  await page.goto("/app/agent/ava/", { waitUntil: "load" });
  await page.getByTestId("header-menu").click();
  await page.getByTestId("app-drawer").getByRole("button", { name: "Settings", exact: true }).click();
  await page.locator(".settings-overlay .pl-sidenav").getByRole("tab", { name: "Agents", exact: true }).click();
  const self = page.locator(".fleet-row", { hasText: "ava" });
  await expect(self).toBeVisible();
  await expect(self.getByRole("button", { name: "Stop" })).toHaveCount(0);
  await expect(self.getByRole("button", { name: "Remove" })).toHaveCount(0);
  // A sibling keeps its controls — the guard is about SELF, not about being a member window.
  await expect(page.locator(".fleet-row", { hasText: "roxy" }).getByRole("button", { name: "Start" })).toBeVisible();
});

// ── Fleet Room member diagnostics drawer (#3169, consuming #3168) ───────────────────────
// The diagnostics reads are served on EVERY member under /api/diagnostics/*, reached for an
// arbitrary member through the hub's /agents/<slug>/* proxy. Stub them per-slug at the network
// edge (the mock backend doesn't model them) so the drawer's snapshot rendering, member
// binding, and failure states are exercised deterministically. `host` reaches /api/diagnostics/*
// with no /agents prefix (memberPath(host) is un-prefixed), so the glob matches both shapes.
async function stubDiagnostics(page) {
  await page.route("**/api/diagnostics/logs**", async (route) => {
    const slug = (new URL(route.request().url()).pathname.match(/\/agents\/([^/]+)\//) || [])[1] || "host";
    // A stopped local member is the hub proxy's 409 — the drawer must render it as "stopped".
    if (slug === "roxy") {
      return route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail: "agent 'roxy' is not running" }) });
    }
    return route.fulfill({ json: { enabled: true, capacity: 2000, returned: 2, lines: [`[${slug}] boot ok`, `[${slug}] ready`] } });
  });
  // Per-id fetch counter — a "live" task evolves between snapshots so a re-inspect of the SAME
  // id observes an updated state, proving Inspect refetches rather than pinning the first read.
  const taskHits = new Map();
  await page.route("**/api/diagnostics/tasks/**", async (route) => {
    const taskId = decodeURIComponent(new URL(route.request().url()).pathname.split("/").pop());
    if (taskId.includes("missing")) {
      return route.fulfill({ status: 404, contentType: "application/json", body: JSON.stringify({ detail: "no such task on this member", task_id: taskId }) });
    }
    const n = (taskHits.get(taskId) ?? 0) + 1;
    taskHits.set(taskId, n);
    const settling = taskId.includes("live") && n < 2;
    const body = settling ? "still working…" : "diagnostics summary body";
    return route.fulfill({
      json: {
        task_id: taskId,
        context_id: "s-diag",
        state: settling ? "TASK_STATE_WORKING" : "TASK_STATE_COMPLETED",
        status_message: "",
        last_updated: "2026-08-30T10:00:00Z",
        history: [{ role: "ROLE_USER", message_id: "m1", text: "diagnose me" }],
        artifacts: [{ artifact_id: "a1", name: "answer", text: body }],
        accumulated_text: body,
        truncated: taskId.includes("live") ? [] : ["history"],
        malformed: [],
      },
    });
  });
}

test("Fleet Room diagnostics: view a member's bounded logs and inspect an exact task (#3169)", async ({ page }) => {
  await stubDiagnostics(page);
  await page.goto("/app/", { waitUntil: "load" });
  await openFleetRoom(page);
  const room = page.locator(".flr");

  // Open diagnostics on ava straight from her roster row — the drawer replaces the activity
  // feed and names the inspected member.
  await room.locator(".flr__member", { hasText: "ava" }).getByRole("button", { name: "Diagnostics for ava" }).click();
  const drawer = page.getByTestId("fleet-diagnostics");
  await expect(drawer).toBeVisible();
  await expect(page.getByTestId("diag-member")).toHaveText("ava");

  // Bounded logs land as a snapshot — a reachable member's log tail is viewable in-console.
  await expect(page.getByTestId("diag-logs")).toContainText("[ava] boot ok");

  // Inspect an exact task id → the #3168 summary, with the server's truncation note surfaced.
  await page.getByLabel("Task id").fill("t-42");
  await page.getByRole("button", { name: "Inspect" }).click();
  await expect(page.getByTestId("diag-task")).toContainText("TASK_STATE_COMPLETED");
  await expect(page.getByTestId("diag-task")).toContainText("diagnostics summary body");
  await expect(page.getByTestId("diag-task-notes")).toContainText("history");

  // Re-inspecting the SAME id refetches: a task still settling on the first read shows its updated
  // state on a second Inspect (snapshot refresh — the pane never pins a stale first snapshot).
  await page.getByLabel("Task id").fill("t-live");
  await page.getByRole("button", { name: "Inspect" }).click();
  await expect(page.getByTestId("diag-task")).toContainText("TASK_STATE_WORKING");
  await page.getByRole("button", { name: "Inspect" }).click();
  await expect(page.getByTestId("diag-task")).toContainText("TASK_STATE_COMPLETED");

  // Returning from task B to a previously inspected task A also refetches A instead of reviving
  // its cached first snapshot.
  await page.getByLabel("Task id").fill("a-live");
  await page.getByRole("button", { name: "Inspect" }).click();
  await expect(page.getByTestId("diag-task")).toContainText("TASK_STATE_WORKING");
  await page.getByLabel("Task id").fill("b-42");
  await page.getByRole("button", { name: "Inspect" }).click();
  await expect(page.getByTestId("diag-task")).toContainText("TASK_STATE_COMPLETED");
  await page.getByLabel("Task id").fill("a-live");
  await page.getByRole("button", { name: "Inspect" }).click();
  await expect(page.getByTestId("diag-task")).toContainText("TASK_STATE_COMPLETED");
  await expect(page.getByTestId("diag-task")).toContainText("diagnostics summary body");

  // A missing task id is an actionable inline state, not a blank panel.
  await page.getByLabel("Task id").fill("missing-999");
  await page.getByRole("button", { name: "Inspect" }).click();
  await expect(page.getByTestId("diag-error-missing")).toBeVisible();
});

test("Fleet Room diagnostics: switching members retargets the drawer; a fleet-selection change does not (#3169)", async ({ page }) => {
  await stubDiagnostics(page);
  await page.goto("/app/", { waitUntil: "load" });
  await openFleetRoom(page);
  const room = page.locator(".flr");

  // Inspect ava.
  await room.locator(".flr__member", { hasText: "ava" }).getByRole("button", { name: "Diagnostics for ava" }).click();
  await expect(page.getByTestId("diag-member")).toHaveText("ava");
  await expect(page.getByTestId("diag-logs")).toContainText("[ava]");

  // Change the ACTIVE FLEET SELECTION (the composer address) to a different member — the drawer
  // is drawer-local and authoritative (ADR 0042), so it must NOT retarget to follow it.
  await room.locator(".flr__composer").getByRole("textbox").fill("@ro");
  await room.locator(".flr__mention", { hasText: "roxy" }).click();
  await expect(room.locator(".flr__composer").locator(".pl-prompt__chip")).toContainText("@roxy");
  await expect(page.getByTestId("diag-member")).toHaveText("ava");
  await expect(page.getByTestId("diag-logs")).toContainText("[ava]");

  // Explicitly picking a DIFFERENT member's Diagnostics DOES retarget — and diagnostics works
  // on the host member too (reached without the /agents proxy prefix).
  await room.locator(".flr__member", { hasText: "main" }).getByRole("button", { name: "Diagnostics for main" }).click();
  await expect(page.getByTestId("diag-member")).toHaveText("main");
  await expect(page.getByTestId("diag-logs")).toContainText("[host]");

  // And a stopped member surfaces the actionable stopped state rather than empty logs.
  await room.locator(".flr__member", { hasText: "roxy" }).getByRole("button", { name: "Diagnostics for roxy" }).click();
  await expect(page.getByTestId("diag-member")).toHaveText("roxy");
  await expect(page.getByTestId("diag-error-stopped")).toBeVisible();
});

for (const mobile of [false, true]) {
  test(`switcher header stays visible while its once-only agent list scrolls (mobile=${mobile})`, async ({ page }) => {
    if (mobile) await page.setViewportSize({ width: 390, height: 844 });
    await page.route("**/api/fleet", (route) => route.fulfill({
      json: {
        groups: [{ id: "team", name: "Team" }],
        agents: Array.from({ length: 35 }, (_, i) => ({
          id: i === 0 ? "host" : `agent-${i}`, name: `Agent ${i}`,
          host: i === 0, pinned: i < 3, pinned_at: `2026-11-0${i + 1}`,
          group: "team", running: true, port: 7800, pid: 1, bundle: "",
        })),
      },
    }));
    await page.goto("/app/", { waitUntil: "load" });
    if (mobile) await page.getByTestId("header-menu").click();
    await page.getByTestId("fleet-switcher").click();
    const menu = page.locator(mobile ? ".fleet-sheet-list" : ".fleet-switcher-menu");
    await expect(menu.locator(".fleet-switcher-name-text")).toHaveCount(35);
    const header = page.locator(mobile ? ".fleet-sheet .pl-drawer__head" : ".fleet-switcher-header");
    const filter = page.locator(mobile ? ".fleet-sheet .pl-menu__filter" : ".fleet-switcher-header .pl-menu__filter");
    // Finish the sheet entrance before comparing scroll geometry.
    if (mobile) await page.locator(".fleet-sheet").evaluate(async (el) => {
      await Promise.all(el.getAnimations().map((animation) => animation.finished));
    });
    const filterBefore = await filter.boundingBox();
    const before = await header.boundingBox();
    await menu.evaluate((el) => { el.scrollTop = el.scrollHeight; });
    const after = await header.boundingBox();
    const filterAfter = await filter.boundingBox();
    expect(Math.abs(filterAfter!.y - filterBefore!.y)).toBeLessThanOrEqual(1);
    expect(Math.abs(after!.y - before!.y)).toBeLessThanOrEqual(1);
    await expect(header.getByRole("button", { name: "New agent", exact: true })).toBeVisible();
    await expect(header.getByRole("button", { name: "Fleet settings", exact: true })).toBeVisible();
    const icon = filter.locator(".pl-input-affix__icon svg");
    await expect(icon).toBeVisible();
    const bounds = await icon.boundingBox();
    expect(bounds!.width).toBe(16);
    expect(bounds!.height).toBe(16);
    await filter.getByRole("textbox").fill("Agent 1");
    await expect(menu.locator(".fleet-switcher-name-text")).toHaveCount(11);
  });
}
