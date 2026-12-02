import { expect, test } from "@playwright/test";

// One Settings surface: five named groups and an unnamed final Copy & move group.

// Open the consolidated settings dialog from the utility-bar pill.
async function openSettings(page, url = "/app/") {
  await page.goto(url, { waitUntil: "load" });
  await page.getByTestId("settings-widget").click();
  await expect(page.locator(".settings-overlay")).toBeVisible();
}

// Open the same dialog from the header drawer's "Settings" item (the former "Global settings").
async function openFromDrawer(page, item = "Settings") {
  await page.goto("/app/", { waitUntil: "load" });
  await page.getByTestId("header-menu").click();
  const drawer = page.getByTestId("app-drawer");
  await expect(drawer).toBeVisible();
  await drawer.getByRole("button", { name: item, exact: true }).click();
  await expect(page.locator(".settings-overlay")).toBeVisible();
}

// Click a section in the dialog's sidenav (the dialog is wide enough that the DS SideNav is
// NOT responsive-collapsed, so role="tab" works).
async function section(page, name, scope = ".settings-overlay .pl-sidenav") {
  await page.locator(scope).getByRole("tab", { name, exact: true }).click();
}

// Field groups are collapsed by default — open every group so the fields are visible.
async function expandAllGroups(page) {
  await expect(page.locator(".pl-accordion__trigger").first()).toBeVisible();
  const triggers = page.locator(".pl-accordion__trigger");
  for (let i = 0; i < (await triggers.count()); i++) {
    const t = triggers.nth(i);
    if ((await t.getAttribute("aria-expanded")) !== "true") await t.click();
  }
}

test("the settings dialog lists the domain groups (host, no scope toggle)", async ({ page }) => {
  await openSettings(page);
  // One consolidated surface — no Global/Workspace segmented toggle (ADR 0048: scope is a
  // per-field badge, not a nav axis).
  await expect(page.locator(".settings-overlay .pl-tabs--segmented")).toHaveCount(0);
  const sidenav = page.locator(".settings-overlay .pl-sidenav");
  await expect(sidenav.locator(".pl-sidenav__group-label")).toHaveText(["This agent", "What it can use", "Access", "This computer", "This device"]);
  await expect(sidenav.getByRole("tab")).toHaveText([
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
  const transfer = sidenav.locator(".pl-sidenav__group").last();
  await expect(transfer.locator(".pl-sidenav__group-label")).toHaveCount(0);
  await expect(transfer.getByRole("tab")).toHaveText(["Copy & move"]);
  await section(page, "Chat");
  await expect(page.getByTestId("starter-prompts-editor")).toHaveCount(0);
  await section(page, "Behavior");
  await expandAllGroups(page);
  await expect(page.getByTestId("starter-prompts-editor")).toHaveCount(1);
  await expect(page.getByTestId("starter-save")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Save & apply", exact: true })).toBeVisible();
  await expect(page.locator(".pl-accordion__title").first()).toBeVisible();
  expect(await page.locator(".pl-accordion__title").allTextContents()).toEqual(["Starter prompts", "Compaction", "Runtime"]);
});

// Settings readability, slice 2d — the regrouped menu, read GROUP BY GROUP: each named heading
// owns exactly its sections, in order, and Copy & move closes the rail in a group with no heading.
test("each named group holds its own sections, in order, and Copy & move sits last with no heading", async ({ page }) => {
  await openSettings(page);
  const groups = page.locator(".settings-overlay .pl-sidenav .pl-sidenav__group");
  await expect(groups).toHaveCount(6);
  const expected: [string | null, string[]][] = [
    ["This agent", ["Model", "Personality", "Behavior", "Knowledge", "Tracing", "Plugins", "Theme"]],
    ["What it can use", ["Tools", "Skills", "Connectors", "Helper agents", "Outside agents"]],
    ["Access", ["Owner & access", "Paired devices", "Secrets"]],
    ["This computer", ["Agents", "Status", "Usage & cost"]],
    ["This device", ["Chat", "Keyboard shortcuts", "Storage", "Developer"]],
    [null, ["Copy & move"]],
  ];
  for (const [i, [heading, tabs]] of expected.entries()) {
    const group = groups.nth(i);
    if (heading) await expect(group.locator(".pl-sidenav__group-label")).toHaveText(heading);
    else await expect(group.locator(".pl-sidenav__group-label")).toHaveCount(0);
    await expect(group.getByRole("tab")).toHaveText(tabs);
  }
});

// Every pane's title is its menu label, so the operator can tell they opened the right pane.
// Plugins is the one exception today: its pane is tabbed (Installed · Discover) and the header
// names the active tab, not the section — pinned as-is so a change there is a deliberate one.
test("every pane's title matches its nav label", async ({ page }) => {
  await openSettings(page);
  const tabs = page.locator(".settings-overlay .pl-sidenav").getByRole("tab");
  const labels = await tabs.allInnerTexts();
  expect(labels.length).toBeGreaterThan(20);
  const title = page.locator(".settings-overlay .pl-panel-header__title").first();
  for (const raw of labels) {
    const label = raw.trim();
    await section(page, label);
    await expect(page.locator(".settings-overlay .pl-sidenav__item--active .pl-sidenav__label")).toHaveText(label);
    await expect(title).toHaveText(label === "Plugins" ? "Installed" : label);
  }
});

// The five form-built panes say what they are for in one exact line above the title.
const PURPOSE_LINES: [string, string][] = [
  ["Owner & access", "Choose who can use and manage this agent."],
  ["Model", "Choose the models this agent uses."],
  ["Behavior", "Choose how this agent works and responds."],
  ["Knowledge", "Choose what this agent remembers and recalls."],
  ["Tracing", "Record detailed activity for this agent in Langfuse."],
];

test("the five form-built panes show their exact purpose lines", async ({ page }) => {
  await openSettings(page);
  const header = page.locator(".settings-overlay .pl-panel-header").first();
  for (const [label, purpose] of PURPOSE_LINES) {
    await section(page, label);
    await expect(header.locator(".pl-panel-header__title")).toHaveText(label);
    await expect(header.locator(".pl-panel-header__kicker")).toHaveText(purpose);
  }
});

test("editing a field updates the save-state status beside the buttons, not the purpose line", async ({ page }) => {
  await openSettings(page);
  await section(page, "Model");
  const header = page.locator(".settings-overlay .pl-panel-header").first();
  const purpose = header.locator(".pl-panel-header__kicker");
  const actions = header.locator(".pl-panel-header__actions");
  const status = actions.getByRole("status");
  await expect(purpose).toHaveText("Choose the models this agent uses.");
  await expect(status).toHaveText("All changes saved");
  await expect(actions.getByRole("button", { name: /Save & apply/ })).toBeDisabled();
  await expect(actions.getByRole("button", { name: /Discard/ })).toBeDisabled();

  await expandAllGroups(page);
  await page.locator('.setting-row[data-key="routing.aux_model"] input').fill("protolabs/turbo");
  await expect(status).toHaveText("1 unsaved change");
  await expect(actions.getByRole("button", { name: /Save & apply/ })).toBeEnabled();
  await expect(purpose).toHaveText("Choose the models this agent uses.");

  await actions.getByRole("button", { name: /Discard/ }).click();
  await expect(status).toHaveText("All changes saved");
  await expect(purpose).toHaveText("Choose the models this agent uses.");
});

test("the host scope badge marks box defaults", async ({ page }) => {
  await openSettings(page);
  await expect(page.locator(".settings-overlay .settings-scope-badge")).toContainText("Host · box defaults");
});

test("opening from the header drawer's Settings item shows the same dialog + the This computer sections", async ({ page }) => {
  await openFromDrawer(page);
  const sidenav = page.locator(".settings-overlay .pl-sidenav");
  // The This computer group (host console) — Configuration is GONE (host fields are inline in the Agent group).
  await expect(sidenav.getByRole("tab", { name: "Status", exact: true })).toBeVisible();
  await expect(sidenav.getByRole("tab", { name: "Configuration", exact: true })).toHaveCount(0);
  // The pane's title matches its menu label (Settings readability, slice 2b2).
  await sidenav.getByRole("tab", { name: "Status", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Status", exact: true })).toBeVisible();
  // Fleet section shows the agents panel; Telemetry renders the dashboard.
  await sidenav.getByRole("tab", { name: "Agents", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Agents", exact: true })).toBeVisible();
  await sidenav.getByRole("tab", { name: "Usage & cost", exact: true }).click();
  await expect(page.getByTestId("telemetry-surface")).toBeVisible();
});

// The drawer no longer has a Telemetry shortcut (ADR 0048 §2.4 — one Settings door); Telemetry
// is reachable via the This computer group in the dialog or a ⌘K deep-link.
test("the drawer has a single Settings door, no Usage & cost shortcut", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await page.getByTestId("header-menu").click();
  const drawer = page.getByTestId("app-drawer");
  await expect(drawer).toBeVisible();
  await expect(drawer.getByRole("button", { name: "Usage & cost", exact: true })).toHaveCount(0);
});

test("Model shows the agent's Model + Routing fields", async ({ page }) => {
  await openSettings(page);
  await section(page, "Model");
  await expect(page.locator(".pl-accordion__title").first()).toBeVisible();
  expect(await page.locator(".pl-accordion__title").allTextContents()).toEqual([
    "Connections",
    "Model",
    "Favorite models",
    "Routing",
  ]);
  await expandAllGroups(page);
  await expect(page.locator('.setting-row[data-key="routing.aux_model"] input')).toHaveValue("protolabs/fast");
  // The endpoint/key/provider triple is no longer part of this form (ADR 0106) —
  // Settings ▸ Model ▸ Connections owns it, and two editors for one value is the
  // contradiction that panel resolved. Secret-field rendering is covered by
  // secrets-settings.spec.ts, which exercises a secret this form still owns.
  for (const retired of ["model.api_key", "model.api_base", "model.provider"]) {
    await expect(page.locator(`.setting-row[data-key="${retired}"]`)).toHaveCount(0);
  }
});

test("editing an Agent setting enables save and round-trips", async ({ page }) => {
  await openSettings(page);
  await section(page, "Model");
  await expandAllGroups(page);
  const save = page.getByRole("button", { name: /Save & apply/ });
  await expect(save).toBeDisabled();
  await page.locator('.setting-row[data-key="routing.aux_model"] input').fill("protolabs/turbo");
  await expect(save).toBeEnabled();
  await save.click();
  await expect(page.locator(".pl-toast", { hasText: "config saved" })).toBeVisible();
});

test("a restart-flagged Behavior field shows the restart banner", async ({ page }) => {
  await openSettings(page);
  await section(page, "Behavior");
  await expect(page.locator(".settings-banner")).toHaveCount(0);
  await expandAllGroups(page);
  await page.locator('.setting-row[data-key="runtime.autostart_on_boot"] .pl-switch').click();
  await expect(page.locator(".settings-banner")).toContainText("restart");
});

// On the HOST console the host-scoped fields ARE the box defaults — a set one says it
// reaches every agent on this computer (#5812; editing these writes the host layer).
// model.name / routing.aux_model are host-scoped.
test("host-scoped fields say they reach every agent on this computer", async ({ page }) => {
  await openSettings(page);
  await section(page, "Model");
  await expandAllGroups(page);
  await expect(page.locator('.setting-row[data-key="model.name"] .setting-inheritance')).toContainText(
    "Every agent on this computer",
  );
  await expect(page.locator('.setting-row[data-key="routing.aux_model"] .setting-inheritance')).toContainText(
    "Every agent on this computer",
  );
  // An agent-scoped field (no host layer) carries no inheritance badge on the host.
  await expect(page.locator('.setting-row[data-key="routing.fallback_models"] .setting-inheritance')).toHaveCount(0);
  // A host-scoped field the agent leaf ALSO sets (model.temperature, source=agent) is shadowed:
  // the host console warns instead of claiming it reaches every agent, and offers reset (issue #1459).
  const temp = page.locator('.setting-row[data-key="model.temperature"]');
  await expect(temp.locator(".setting-inheritance")).toContainText("Set for this agent only");
  await expect(temp.getByRole("button", { name: /Use this computer's value/ })).toBeVisible();
});

// On the host these same host-scoped edits save to the host layer (ADR 0047): the mock echoes
// "config saved (host)". The host-scoped subset edits inline in the Model domain, writing the
// box-shared host layer.
test("a host-scoped edit on the host console saves to the host layer", async ({ page }) => {
  await openSettings(page);
  await section(page, "Model");
  await expandAllGroups(page);
  await page.locator('.setting-row[data-key="routing.aux_model"] input').fill("protolabs/host-fast");
  await page.getByRole("button", { name: /Save & apply/ }).click();
  await expect(page.locator(".pl-toast", { hasText: "(host)" })).toBeVisible();
});

// On a FLEET MEMBER console (/agent/<slug>/) the same fields show the ADR 0047 inheritance
// view instead — from-this-computer / set-for-this-agent badges + reset. The This computer group
// narrows to Fleet there (see the next test).
test("per-agent (fleet member) settings say where each value comes from + reset", async ({ page }) => {
  await openSettings(page, "/app/agent/ava/");
  await section(page, "Model");
  await expandAllGroups(page);
  await expect(page.locator('.setting-row[data-key="model.name"] .setting-inheritance')).toContainText(
    "From this computer",
  );
  await expect(page.locator('.setting-row[data-key="routing.aux_model"] .setting-inheritance')).toContainText(
    "Built-in",
  );
  const temp = page.locator('.setting-row[data-key="model.temperature"]');
  await expect(temp.locator(".setting-inheritance")).toContainText("Set for this agent");
  await expect(temp.locator(".setting-inheritance")).toContainText("This computer doesn't set this.");
  await temp.getByRole("button", { name: /Use this computer's value/ }).click();
  await expect(page.locator(".pl-toast", { hasText: /inherited/i })).toBeVisible();
  await expect(page.locator('.setting-row[data-key="routing.fallback_models"] .setting-inheritance')).toHaveCount(0);
});

// The This computer group NARROWS on a sister agent's console, it doesn't vanish: Fleet stays (it names
// the hub's fleet from any window — /api/fleet is a hub path), while Overview + Telemetry read
// the focused agent's own endpoints and remain host-console-only.
test("a sister agent's console keeps This computer ▸ Agents, without the agent-scoped Box sections", async ({ page }) => {
  await openSettings(page, "/app/agent/ava/");
  const sidenav = page.locator(".settings-overlay .pl-sidenav");
  await expect(sidenav.getByRole("tab", { name: "Agents", exact: true })).toBeVisible();
  await expect(sidenav.getByRole("tab", { name: "Status", exact: true })).toHaveCount(0);
  await expect(sidenav.getByRole("tab", { name: "Usage & cost", exact: true })).toHaveCount(0);
  await expect(sidenav.getByRole("tab", { name: "Tracing", exact: true })).toBeVisible();
  // And it's the real panel — the hub's roster, reachable from here.
  await sidenav.getByRole("tab", { name: "Agents", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Agents", exact: true })).toBeVisible();
  await expect(page.locator(".fleet-row", { hasText: "roxy" })).toBeVisible();
});

// #3017 — the acceptance the issue is actually about. A fleet member started by the desktop
// app runs `--ui none`, so it serves no /app of its own: the ONLY console that sees it is this
// slug-scoped member window, and every `hostOnly` section (This computer ▸ Usage & cost included) is dropped
// here. Tracing therefore lives in the This agent group, and this is the DOM proof that a member's
// Langfuse credentials can be set from a console at all — the thing that was impossible before.
test("a fleet member's console can turn tracing on (Settings ▸ Tracing, #3017)", async ({ page }) => {
  await openSettings(page, "/app/agent/ava/");
  const sidenav = page.locator(".settings-overlay .pl-sidenav");
  await expect(sidenav.getByRole("tab", { name: "Usage & cost", exact: true })).toHaveCount(0);

  await sidenav.getByRole("tab", { name: "Tracing", exact: true }).click();
  await expandAllGroups(page);

  // The toggle renders; the host + key pair stay folded until it's on (depends_on, #963).
  const toggle = page.locator('.setting-row[data-key="tracing.enabled"]');
  await expect(toggle).toBeVisible();
  await expect(page.locator('.setting-row[data-key="tracing.host"]')).toHaveCount(0);
  await toggle.locator(".pl-switch").click();
  await expect(page.locator('.setting-row[data-key="tracing.host"]')).toBeVisible();
  await expect(page.locator('.setting-row[data-key="tracing.public_key"] input')).toBeVisible();
  await expect(page.locator('.setting-row[data-key="tracing.secret_key"] input')).toBeVisible();
  // Built once at boot — the restart banner has to say so before the operator walks away.
  await expect(page.locator(".settings-banner")).toContainText("restart");

  // And the save lands on the MEMBER, through the hub's per-agent proxy (ADR 0042 slug
  // routing): agent-scoped fields write the agent leaf, which is this member's own config.
  const req = page.waitForRequest(
    (r) => r.method() === "POST" && new URL(r.url()).pathname.endsWith("/api/settings"),
  );
  await page.locator('.setting-row[data-key="tracing.host"] input').fill("https://cloud.langfuse.com");
  await page.getByRole("button", { name: /Save & apply/ }).click();
  const posted = await req;
  expect(new URL(posted.url()).pathname).toContain("/agents/ava/");
  expect(posted.postDataJSON()?.updates?.["tracing.host"]).toBe("https://cloud.langfuse.com");
});

test("Identity: a name change saves via /api/settings, not /api/config (no operator clobber)", async ({ page }) => {
  // The Identity panel routes the name through the canonical settings cascade; SOUL (unchanged
  // here) is what goes via /api/config. The old code ALWAYS POSTed /api/config echoing a cached
  // operator, which could clobber a fresh Operator & access edit — assert that's gone: a name-only
  // save POSTs /api/settings with identity.name and never touches /api/config.
  await openSettings(page);
  await section(page, "Personality");
  const nameInput = page.getByTestId("identity-name");
  await expect(nameInput).toBeVisible();

  let configPosted = false;
  page.on("request", (r) => {
    if (r.method() === "POST" && new URL(r.url()).pathname.endsWith("/api/config")) configPosted = true;
  });

  await nameInput.fill("renamed-agent");
  const settingsReq = page.waitForRequest(
    (r) => r.method() === "POST" && new URL(r.url()).pathname.endsWith("/api/settings"),
  );
  await page.getByTestId("identity-save").click();
  const req = await settingsReq;
  expect(req.postDataJSON()?.updates?.["identity.name"]).toBe("renamed-agent");
  await expect(page.locator(".pl-toast", { hasText: /Identity saved/i })).toBeVisible();
  expect(configPosted).toBe(false);
});

test("Identity: a REFUSED save reports the failure instead of 'Identity saved'", async ({ page }) => {
  // /api/settings answers a refused write with 200 + {ok:false, messages} — the server rolls the
  // YAML back so disk and the running agent stay on the old identity. This panel used to ignore
  // `ok` and toast success either way, so a rolled-back rename looked like a console bug: the
  // name reverted on the next render and nothing said why. Every other settings panel checks
  // `ok`; assert this one does, and that it surfaces the server's reason.
  await page.route("**/api/settings", async (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ ok: false, messages: ["graph rebuild failed: boom", "rolled back"], restart_required: [] }),
    });
  });

  await openSettings(page);
  await section(page, "Personality");
  await page.getByTestId("identity-name").fill("doomed-agent");
  await page.getByTestId("identity-save").click();

  await expect(page.locator(".pl-toast", { hasText: /Save failed/i })).toBeVisible();
  await expect(page.locator(".pl-toast", { hasText: /graph rebuild failed: boom/i })).toBeVisible();
  await expect(page.locator(".pl-toast", { hasText: /Identity saved/i })).toHaveCount(0);
});

test("the mobile section picker keeps the full navigation order", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openFromDrawer(page);
  const picker = page.getByRole("button", { name: /Settings sections/ });
  await picker.click();
  await expect(page.locator(".pl-menu__group-label")).toHaveText(["This agent", "What it can use", "Access", "This computer", "This device"]);
  await expect(page.getByRole("menuitemradio")).toHaveText([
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
  await page.getByRole("menuitemradio", { name: "Copy & move", exact: true }).click();
  await expect(picker).toContainText("Copy & move");
  await expect(page.getByRole("heading", { name: "Copy & move", exact: true })).toBeVisible();
  await picker.click();
  await page.keyboard.press("Escape");
  await expect(picker).toBeFocused();
});
