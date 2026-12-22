import { expect, test } from "@playwright/test";

// Plugin-contributed console surfaces (ADR 0026): an enabled plugin that declares
// a `views` entry (surfaced via /api/runtime/status) gets a dynamic rail icon
// whose panel is an iframe of the page the plugin serves. The mock runtime-status
// includes a "boardy" plugin with one view.

test("a plugin view adds a rail icon that opens its page in an iframe", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });

  // The plugin's view label appears as a rail button (beyond the core surfaces).
  const railBtn = page.locator(".pl-rail").getByRole("button", { name: "Board", exact: true });
  await expect(railBtn).toBeVisible();

  // Clicking it hosts the plugin page in a same-origin iframe at the declared path.
  await railBtn.click();
  const frame = page.locator(".plugin-view-frame");
  await expect(frame).toBeVisible();
  await expect(frame).toBeFocused();
  await expect(frame).toHaveAttribute("src", /\/plugins\/boardy\/board/);
  await expect(frame).toHaveAttribute("sandbox", /allow-scripts/);

  // Switching back to a core surface (Chat) hides the plugin view.
  await page.locator(".pl-rail").getByRole("button", { name: "Chat", exact: true }).click();
  await expect(page.locator(".plugin-view-frame")).toHaveCount(0);
});

test("switches between two plugin views, each loading its own page", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  const rail = page.locator(".pl-rail");
  const frame = page.locator(".plugin-view-frame");

  await rail.getByRole("button", { name: "Board", exact: true }).click();
  await expect(frame).toHaveAttribute("src", /\/plugins\/boardy\/board/);

  await rail.getByRole("button", { name: "Stats", exact: true }).click();
  await expect(frame).toHaveAttribute("src", /\/plugins\/boardy\/stats/);

  // exactly one plugin view is shown at a time
  await expect(frame).toHaveCount(1);
});

test("view-tabs switch the hosted page", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await page.locator(".pl-rail").getByRole("button", { name: "Board", exact: true }).click();
  const subnav = page.locator(".pl-tabs");
  await expect(subnav.getByRole("tab", { name: "Open", exact: true })).toBeVisible();
  await expect(page.locator(".plugin-view-frame")).toHaveAttribute("src", /tab=open/);
  await subnav.getByRole("tab", { name: "Done", exact: true }).click();
  await expect(page.locator(".plugin-view-frame")).toHaveAttribute("src", /tab=done/);
});

test("console hands the plugin view a bearer + theme via postMessage", async ({ page }) => {
  // Seed an operator token so the console forwards it post-load.
  await page.addInitScript(() => window.localStorage.setItem("protoagent.authToken", "e2e-token"));
  await page.goto("/app/", { waitUntil: "load" });
  await page.locator(".pl-rail").getByRole("button", { name: "Stats", exact: true }).click();
  // The plugin page flips data-bridge on receiving protoagent:init with a token.
  const body = page.frameLocator(".plugin-view-frame").locator("body");
  await expect(body).toHaveAttribute("data-bridge", "authed");
});

test("subscribe with `since` replays missed bus events on reopen — no poll needed (#1640)", async ({ page }) => {
  // The mock plugin page subscribes `{patterns:["boardy.#"], since: 0}` and records every
  // delivered frame's seq into body[data-events]. The mock bus emits a seq'd boardy event
  // every 500ms. Replay is the ONLY way an already-emitted seq can reach a fresh iframe —
  // live relay never re-sends an old seq — so seq containment proves the ring catch-up.
  await page.goto("/app/", { waitUntil: "load" });
  const rail = page.locator(".pl-rail");
  await rail.getByRole("button", { name: "Board", exact: true }).click();
  const body = page.frameLocator(".plugin-view-frame").locator("body");
  await expect(body).toHaveAttribute("data-events", /\d/); // live delivery, each frame seq'd
  const firstSeqs = ((await body.getAttribute("data-events")) ?? "").split(",").map(Number);

  // Hide the view (unmounted — the pre-#1640 default) while the bus keeps emitting.
  await rail.getByRole("button", { name: "Chat", exact: true }).click();
  await expect(page.locator(".plugin-view-frame")).toHaveCount(0);
  // ≥2 mock ticks arrive while hidden. The Feed pill counts every bus frame it sees while
  // closed (3 per tick) in its aria-label, uncapped — so wait for it to move by two ticks.
  const feed = page.getByTestId("activity-widget");
  const feedCount = async () => Number(/(\d+) new/.exec((await feed.getAttribute("aria-label")) ?? "")?.[1] ?? 0);
  const hiddenAt = await feedCount();
  await expect.poll(feedCount).toBeGreaterThanOrEqual(hiddenAt + 6);

  // Reopen: a FRESH page subscribes with since:0 → the host immediately replays what the
  // console retains, including everything from before + during the hidden window.
  await rail.getByRole("button", { name: "Board", exact: true }).click();
  const body2 = page.frameLocator(".plugin-view-frame").locator("body");
  await expect
    .poll(async () => ((await body2.getAttribute("data-events")) ?? "").split(",").map(Number))
    .toEqual(expect.arrayContaining(firstSeqs));

  // Replay-then-live must not duplicate: wait for a live frame past the replay, then
  // check every recorded seq is unique and strictly increasing.
  const replayed = ((await body2.getAttribute("data-events")) ?? "").split(",").map(Number);
  await expect
    .poll(async () => ((await body2.getAttribute("data-events")) ?? "").split(",").length)
    .toBeGreaterThan(replayed.length);
  const seqs = ((await body2.getAttribute("data-events")) ?? "").split(",").map(Number);
  expect(new Set(seqs).size).toBe(seqs.length);
  expect([...seqs].sort((a, b) => a - b)).toEqual(seqs);
});

test("subscribe with background:true keeps the view mounted + receiving while hidden (#1640)", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  const rail = page.locator(".pl-rail");
  await rail.getByRole("button", { name: "Board", exact: true }).click();
  const frame = page.locator(".plugin-view-frame");
  await expect(frame).toBeVisible();

  // The page opts into hidden delivery (per-subscribe, plugin-declared) — posted from
  // INSIDE the iframe so the host's e.source check accepts it.
  await page.frameLocator(".plugin-view-frame").locator("body").evaluate(() => {
    window.parent.postMessage(
      { type: "protoagent:subscribe", patterns: ["boardy.#"], background: true },
      "*",
    );
  });

  // Switch away: unlike the default (unmount — see the first test), the view stays
  // mounted, just hidden.
  await rail.getByRole("button", { name: "Chat", exact: true }).click();
  await expect(frame).toHaveCount(1);
  await expect(frame).toBeHidden();

  // …and bus events keep landing in the hidden page (no dropped delivery off-screen).
  const body = page.frameLocator(".plugin-view-frame").locator("body");
  const before = ((await body.getAttribute("data-events")) ?? "").split(",").filter(Boolean).length;
  await expect
    .poll(async () => ((await body.getAttribute("data-events")) ?? "").split(",").filter(Boolean).length)
    .toBeGreaterThan(before);

  // Reopening never reloads a background view's iframe — same page, same recorded state.
  await rail.getByRole("button", { name: "Board", exact: true }).click();
  await expect(frame).toBeVisible();
  expect(((await body.getAttribute("data-events")) ?? "").split(",").filter(Boolean).length)
    .toBeGreaterThanOrEqual(before);
});

test("a background:true subscribe never reloads the open view's page (#4802)", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  const rail = page.locator(".pl-rail");
  await rail.getByRole("button", { name: "Board", exact: true }).click();
  const frame = page.locator(".plugin-view-frame");
  await expect(frame).toBeVisible();
  const body = page.frameLocator(".plugin-view-frame").locator("body");

  // Mark THIS document before subscribing: a reload (the iframe re-created when the view moved
  // into its background slot) would come back without the mark.
  await body.evaluate(() => {
    (window as unknown as { __mark?: number }).__mark = 1;
    window.parent.postMessage({ type: "protoagent:subscribe", patterns: ["boardy.#"], background: true }, "*");
  });
  const marked = () => body.evaluate(() => (window as unknown as { __mark?: number }).__mark ?? 0);
  // Give a remount every chance to happen before asserting it didn't.
  await page.waitForTimeout(500);
  expect(await marked()).toBe(1);
  await expect(frame).toHaveCount(1);

  // Hiding and reopening it keeps the same document too.
  await rail.getByRole("button", { name: "Chat", exact: true }).click();
  await expect(frame).toBeHidden();
  await rail.getByRole("button", { name: "Board", exact: true }).click();
  await expect(frame).toBeVisible();
  expect(await marked()).toBe(1);
});

test("a view placed on two docks mounts ONE copy; the other dock points at it (#4813)", async ({ page }) => {
  // A stale or hand-edited layout can list one plugin view on two rails and make it the active
  // surface of both. Two iframes of the same page double every import and every WebGL init, so
  // the console mounts it once and the second dock says where it is instead.
  await page.addInitScript(() => {
    localStorage.setItem(
      "protoagent.ui",
      JSON.stringify({
        state: {
          railOrder: {
            left: ["chat", "plugin:boardy:board"],
            right: ["work", "plugin:boardy:board"],
            bottom: [],
            hidden: [],
          },
          surface: "plugin:boardy:board",
          rightPanel: "plugin:boardy:board",
          rightCollapsed: false,
          leftCollapsed: false,
        },
        version: 14,
      }),
    );
  });
  await page.goto("/app/", { waitUntil: "load" });
  await expect(page.getByTestId("plugin-view-elsewhere")).toBeVisible();
  await expect(page.getByTestId("plugin-view-elsewhere")).toContainText("open in another panel");
  await expect(page.locator('iframe.plugin-view-frame[src*="/plugins/boardy/board"]')).toHaveCount(1);
});

test("a plugin bus event lights the rail notification dot, cleared on open", async ({ page }) => {
  // ADR 0039 — the mock pushes a `boardy.created` event on the /api/events stream; the
  // console routes it by topic and lights the boardy surface's rail icon until it's opened.
  await page.goto("/app/", { waitUntil: "load" });
  const board = page.locator(".pl-rail").getByRole("button", { name: "Board", exact: true });
  await expect(board).toBeVisible();
  await expect(board.locator(".pl-rail__dot")).toBeVisible(); // event arrived → dot

  await board.click(); // opening the surface clears its dot
  await expect(board.locator(".pl-rail__dot")).toHaveCount(0);
});

test("a COLLAPSED right panel still lights its plugin's dot (collapsed ≠ visible)", async ({ page }) => {
  // Regression: a right-placed plugin selected as the right panel but COLLAPSED must not count as
  // "visible" — otherwise its dot is suppressed + cleared forever (persisted), so it can never ping.
  await page.addInitScript(() => {
    localStorage.setItem(
      "protoagent.ui",
      JSON.stringify({ state: { rightCollapsed: true, rightPanel: "plugin:boardy:scratch" }, version: 2 }),
    );
  });
  await page.goto("/app/", { waitUntil: "load" });
  // The mock streams `boardy.created`; Scratch is selected but collapsed → its rail icon dots.
  const scratch = page.locator(".pl-rail--right").getByRole("button", { name: "Scratch", exact: true });
  await expect(scratch.locator(".pl-rail__dot")).toBeVisible();
});

test("a 404-ing plugin view shows an actionable error, not a blank panel", async ({ page }) => {
  // P0 regression: a same-origin 404 fires the iframe's onLoad (not onError), so trusting
  // onLoad rendered the server's bare {"detail":"Not Found"} as the "view" (the blank
  // "no details" panel). The host now status-PROBES the route and surfaces a real error.
  await page.route("**/plugins/boardy/stats", (route) =>
    route.fulfill({ status: 404, contentType: "application/json", body: '{"detail":"Not Found"}' }),
  );
  await page.goto("/app/", { waitUntil: "load" });
  await page.locator(".pl-rail").getByRole("button", { name: "Stats", exact: true }).click();

  // No iframe is mounted for an unreachable route; an actionable alert is shown instead.
  await expect(page.locator(".plugin-view [role=alert]")).toContainText("Couldn’t load");
  await expect(page.locator(".plugin-view-frame")).toHaveCount(0);
});

test("right-click a plugin view → Hide removes its rail icon, and it stays hidden across a reload", async ({ page }) => {
  // ADR 0035/0036 — "hidden but enabled": hiding a plugin view drops its rail icon WITHOUT
  // disabling the plugin, and the reconcile-on-load must NOT resurrect it (the layout-wipe trap).
  await page.goto("/app/", { waitUntil: "load" });
  const rail = page.locator(".pl-rail");
  await expect(rail.getByRole("button", { name: "Board", exact: true })).toBeVisible();

  await rail.getByRole("button", { name: "Board", exact: true }).click({ button: "right" });
  await page.locator(".pl-menu").getByText("Hide", { exact: true }).click();
  await expect(rail.getByRole("button", { name: "Board", exact: true })).toHaveCount(0);
  // Only Board is hidden — its sibling view (Stats) is untouched.
  await expect(rail.getByRole("button", { name: "Stats", exact: true })).toBeVisible();

  // Reload: boardy is still installed (the runtime status lists it), but Board stays hidden —
  // reconcilePluginViews keeps it in the hidden bucket rather than re-docking it.
  await page.reload({ waitUntil: "load" });
  await expect(page.locator(".pl-rail").getByRole("button", { name: "Stats", exact: true })).toBeVisible();
  await expect(page.locator(".pl-rail").getByRole("button", { name: "Board", exact: true })).toHaveCount(0);
});

test("right-click the empty rail → a 'Hidden views' menu restores a hidden surface", async ({ page }) => {
  // ADR 0035/0036 — the rail-background menu is the discoverable counterpart to ⌘K for un-hiding.
  await page.goto("/app/", { waitUntil: "load" });
  // The left rail aside (full-height grid column) — by aria-label, so it's unambiguous vs the
  // bottom rail (which also lacks the --right modifier).
  const rail = page.getByRole("complementary", { name: "Left surfaces" });
  await expect(rail.getByRole("button", { name: "Board", exact: true })).toBeVisible();

  // Hide Board first.
  await rail.getByRole("button", { name: "Board", exact: true }).click({ button: "right" });
  await page.locator(".pl-menu").getByText("Hide", { exact: true }).click();
  await expect(rail.getByRole("button", { name: "Board", exact: true })).toHaveCount(0);

  // Right-click the EMPTY rail area (near the bottom of the column, below the icons) → the
  // Hidden views menu lists Board. Compute the point from the rail's box so it's robust to height.
  const box = await rail.boundingBox();
  if (!box) throw new Error("left rail has no bounding box");
  await rail.click({ button: "right", position: { x: box.width / 2, y: box.height - 8 } });
  const menu = page.locator(".pl-menu");
  await expect(menu).toBeVisible();
  await menu.getByText("Board", { exact: true }).click();

  // Board is restored to the rail.
  await expect(rail.getByRole("button", { name: "Board", exact: true })).toBeVisible();
});

test("the Hidden views menu restores onto the rail it was opened on", async ({ page }) => {
  // ADR 0035/0036 — restoring from a rail's background drops the view on THAT dock, not its default.
  await page.goto("/app/", { waitUntil: "load" });
  const leftRail = page.getByRole("complementary", { name: "Left surfaces" });
  const rightRail = page.getByRole("complementary", { name: "Right surfaces" });
  await expect(leftRail.getByRole("button", { name: "Board", exact: true })).toBeVisible();

  // Hide Board (it lives on the left rail by default).
  await leftRail.getByRole("button", { name: "Board", exact: true }).click({ button: "right" });
  await page.locator(".pl-menu").getByText("Hide", { exact: true }).click();
  await expect(leftRail.getByRole("button", { name: "Board", exact: true })).toHaveCount(0);

  // Right-click the RIGHT rail's empty area → restore Board THERE, not back on the left.
  const box = await rightRail.boundingBox();
  if (!box) throw new Error("right rail has no bounding box");
  await rightRail.click({ button: "right", position: { x: box.width / 2, y: box.height - 8 } });
  await page.locator(".pl-menu").getByText("Board", { exact: true }).click();

  await expect(rightRail.getByRole("button", { name: "Board", exact: true })).toBeVisible();
  await expect(leftRail.getByRole("button", { name: "Board", exact: true })).toHaveCount(0);
});

test("right-click the empty rail → 'Manage plugins…' opens Settings ▸ Plugins", async ({ page }) => {
  // The rail-background menu also carries a rail-wide action (not tied to one surface) that opens
  // the plugin manager — Settings ▸ Plugins — via openGlobalSettings("plugins").
  await page.goto("/app/", { waitUntil: "load" });
  const rail = page.getByRole("complementary", { name: "Left surfaces" });
  await expect(rail.getByRole("button", { name: "Board", exact: true })).toBeVisible();

  // Right-click empty rail space (below the icons) → the menu offers "Manage plugins…".
  const box = await rail.boundingBox();
  if (!box) throw new Error("left rail has no bounding box");
  await rail.click({ button: "right", position: { x: box.width / 2, y: box.height - 8 } });
  await page.locator(".pl-menu").getByText("Manage plugins", { exact: false }).click();

  // The one settings dialog opens, deep-linked to the Plugins section.
  const overlay = page.locator(".settings-overlay");
  await expect(overlay).toBeVisible();
  await expect(overlay.locator(".pl-sidenav__item--active")).toHaveText(/Plugins/);
});

test("right-click a plugin view → Configure opens that plugin's settings pane", async ({ page }) => {
  // ADR 0036 + #4488 — a plugin view's rail menu offers "Configure…", which (while Settings is
  // closed) opens Settings directly on the owning plugin's Configure PANE (Settings ▸ Plugins ▸
  // <plugin>), crumbed with the plugin's display name "Boardy" — not a modal over Settings.
  await page.goto("/app/", { waitUntil: "load" });
  await page.locator(".pl-rail").getByRole("button", { name: "Board", exact: true }).click({ button: "right" });
  await page.locator(".pl-menu").getByText("Configure", { exact: false }).click();
  const overlay = page.locator(".settings-overlay");
  await expect(overlay).toBeVisible();
  await expect(overlay.locator(".pl-sidenav__item--active")).toHaveText(/Plugins/);
  await expect(overlay.locator(".plugin-settings-crumb-current")).toHaveText("Boardy");
  // It's a pane, not a stacked dialog — there is no per-plugin dialog named after the plugin.
  await expect(page.getByRole("dialog", { name: "Boardy" })).toHaveCount(0);
});

test("right-click a rail icon → 'Manage plugins…' opens Settings ▸ Plugins", async ({ page }) => {
  // The per-icon rail menu also carries the rail-wide "Manage plugins…" action (the all-plugins
  // counterpart to the per-plugin "Configure…"), opening Settings ▸ Plugins.
  await page.goto("/app/", { waitUntil: "load" });
  await page.locator(".pl-rail").getByRole("button", { name: "Board", exact: true }).click({ button: "right" });
  await page.locator(".pl-menu").getByText("Manage plugins", { exact: false }).click();
  const overlay = page.locator(".settings-overlay");
  await expect(overlay).toBeVisible();
  await expect(overlay.locator(".pl-sidenav__item--active")).toHaveText(/Plugins/);
});

test("right-click a plugin's util-bar widget → Configure opens its settings pane", async ({ page }) => {
  // ADR 0036 + #4488 — the util-bar widget context menu mirrors the rail-icon Configure, opening
  // Settings on the plugin's Configure pane.
  await page.goto("/app/", { waitUntil: "load" });
  await page.getByTestId("util-widget-snap").click({ button: "right" });
  await page.locator(".pl-menu").getByText("Configure", { exact: false }).click();
  const overlay = page.locator(".settings-overlay");
  await expect(overlay).toBeVisible();
  await expect(overlay.locator(".plugin-settings-crumb-current")).toHaveText("Boardy");
  await expect(page.getByRole("dialog", { name: "Boardy" })).toHaveCount(0);
});

test("a plugin view with placement:right becomes a right-sidebar panel", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });

  // The right-placed view is a right-rail tab (not a left-rail surface icon).
  const tab = page.locator(".pl-rail--right").getByRole("button", { name: "Scratch", exact: true });
  await expect(tab).toBeVisible();
  await tab.click();

  // It hosts the plugin page in the same iframe host, at the declared path.
  const frame = page.locator(".plugin-view-frame");
  await expect(frame).toBeVisible();
  await expect(frame).toHaveAttribute("src", /\/plugins\/boardy\/scratch/);
});

test("a plugin view with utility:{...} is a bottom-left widget (hover info + click dialog)", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });

  // It's a pill in the bottom-left widgets cluster — NOT a left-rail surface.
  const pill = page.getByTestId("util-widget-snap");
  await expect(pill).toBeVisible();
  await expect(page.locator(".pl-rail").getByRole("button", { name: "Boardy Snapshot" })).toHaveCount(0);

  // The hover info popover carries the manifest's `utility.info`. The DS Tooltip is
  // Radix-backed (ui 0.46.0): portaled + shown on hover, so assert the page-level
  // tooltip role after hovering, not a static child of the trigger wrap.
  await pill.hover();
  await expect(page.getByRole("tooltip")).toContainText("A quick board snapshot");

  // Click → the plugin opens in a dialog hosting its iframe at the declared path.
  await pill.click();
  const dialog = page.getByRole("dialog", { name: "Boardy Snapshot" });
  await expect(dialog).toBeVisible();
  await expect(dialog.locator(".plugin-view-frame")).toHaveAttribute("src", /\/plugins\/boardy\/snap/);
});

// ── Context menus inside a plugin view (#3030) ──────────────────────────────────────────
// The console's context-menu system (ADR 0036) stopped at the iframe edge: a right-click
// inside the frame fires in the frame's own document and never reaches the host. The mock
// plugin page does what a real view does — preventDefault, then post the click to the host
// with the items for whatever is under the cursor.

test("right-click inside a plugin view opens the console menu, and choosing an item fires back (#3030)", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await page.locator(".pl-rail").getByRole("button", { name: "Board", exact: true }).click();
  const frame = page.frameLocator(".plugin-view-frame");
  const card = frame.locator("#card");
  await expect(card).toBeVisible();

  await card.click({ button: "right" });

  // The console's own styled menu — not the browser's — carrying the page's items plus the
  // host-appended Configure… (a view that suppressed the native menu never leaves an empty one).
  const menu = page.locator(".pl-menu");
  await expect(menu).toBeVisible();
  await expect(menu.getByText("Copy ID", { exact: true })).toBeVisible();
  await expect(menu.getByText("Delete card", { exact: true })).toBeVisible();
  await expect(menu.getByText("Configure…", { exact: true })).toBeVisible();

  // Choosing it posts the action back with the id the PAGE knows (not the namespaced one),
  // which the page records — the round trip the whole bridge exists for.
  await menu.getByText("Copy ID", { exact: true }).click();
  await expect(frame.locator("body")).toHaveAttribute("data-menu-action", "copy-id");
});

test("the menu opens at the cursor — page coordinates translated through the iframe's rect", async ({ page }) => {
  // The page reports clientX/clientY in ITS viewport; the host adds the frame's offset. Get
  // that wrong and the menu lands in the wrong corner of the console.
  await page.goto("/app/", { waitUntil: "load" });
  await page.locator(".pl-rail").getByRole("button", { name: "Board", exact: true }).click();
  const frameEl = page.locator(".plugin-view-frame");
  const card = page.frameLocator(".plugin-view-frame").locator("#card");
  await expect(card).toBeVisible();

  const cardBox = (await card.boundingBox())!; // page-space, even for a frame locator
  const frameBox = (await frameEl.boundingBox())!;
  await card.click({ button: "right" });

  const menu = page.locator(".pl-menu");
  await expect(menu).toBeVisible();
  const menuBox = (await menu.boundingBox())!;
  const clickX = cardBox.x + cardBox.width / 2;
  const clickY = cardBox.y + cardBox.height / 2;
  // Anchored at the click point (the DS menu offsets a few px), and inside the view.
  expect(Math.abs(menuBox.x - clickX)).toBeLessThan(40);
  expect(Math.abs(menuBox.y - clickY)).toBeLessThan(40);
  expect(menuBox.x).toBeGreaterThanOrEqual(frameBox.x - 1);
});

test("a right-click with no items opens the set the page registered on load (#3030)", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await page.locator(".pl-rail").getByRole("button", { name: "Board", exact: true }).click();
  const plain = page.frameLocator(".plugin-view-frame").locator("#plain");
  await expect(plain).toBeVisible();

  await plain.click({ button: "right" });
  const menu = page.locator(".pl-menu");
  await expect(menu).toBeVisible();
  await expect(menu.getByText("Refresh board", { exact: true })).toBeVisible();
  await expect(menu.getByText("Copy ID", { exact: true })).toHaveCount(0); // the card's set, not this one
});

test("clicking back inside the frame dismisses the plugin menu", async ({ page }) => {
  // A click inside the iframe never reaches the host's dismiss listener (another document),
  // so without the focus watch the menu would hang there until Escape.
  await page.goto("/app/", { waitUntil: "load" });
  await page.locator(".pl-rail").getByRole("button", { name: "Board", exact: true }).click();
  const frame = page.frameLocator(".plugin-view-frame");
  await frame.locator("#card").click({ button: "right" });
  const menu = page.locator(".pl-menu");
  await expect(menu).toBeVisible();

  await frame.locator("#p").click();
  await expect(menu).toHaveCount(0);
});

// ── Manifest-declared palette commands (ADR 0057 §3, #3294) ──────────────────────
// The `boardy` fixture declares two `navigate` commands: one at a rail view, one at its
// utility WIDGET. Both are shipped raw on the status payload, so this is the console
// adapter's own mirror under test, not the backend parser's.

test("a declared navigate command opens the plugin's view", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await expect(page.locator(".app-shell-main")).toBeVisible();
  await page.keyboard.press("ControlOrMeta+Shift+k");
  await expect(page.locator(".pl-cmdk__panel")).toBeVisible();
  await page.locator(".pl-cmdk__panel .pl-cmdk-commands__input").fill("Boardy Board");
  await page.getByRole("option", { name: "Boardy Board" }).click();
  await expect(page.locator(".plugin-view-frame")).toHaveAttribute("src", /\/plugins\/boardy\/board/);
});

test("a declared navigate at a view with NO console surface makes no row at all", async ({ page }) => {
  // The regression: `snap` is a utility widget, so it is never reconciled onto a dock and
  // has no `plugin:boardy:snap` surface. The row used to compile anyway, hint "go to", set
  // that surface id, render nothing — and App's stale-surface fallback then dropped the
  // operator on Chat, off whatever they were looking at. Park on a real surface first so
  // "went to chat" is distinguishable from "did nothing".
  await page.goto("/app/", { waitUntil: "load" });
  await expect(page.locator(".app-shell-main")).toBeVisible();
  const stats = page.locator(".pl-rail").getByRole("button", { name: "Stats", exact: true });
  await stats.click();
  await expect(page.locator(".plugin-view-frame")).toHaveAttribute("src", /\/plugins\/boardy\/stats/);

  // Wait for the frame to take focus, then send the console shortcut from the rail.
  await expect(page.locator(".plugin-view-frame")).toBeFocused();
  await stats.press("ControlOrMeta+Shift+k");
  await expect(page.locator(".pl-cmdk__panel")).toBeVisible();
  await page.locator(".pl-cmdk__panel .pl-cmdk-commands__input").fill("Boardy Snapshot Go");
  await expect(page.getByRole("option")).toHaveCount(0);

  // The widget itself is still reachable where it actually lives — the utility bar…
  await page.keyboard.press("Escape");
  await expect(page.locator(".pl-cmdk__panel")).toHaveCount(0);
  await expect(page.locator('[data-testid="util-widget-snap"]')).toBeVisible();
  // …and the operator never left Stats.
  await expect(page.locator(".plugin-view-frame")).toHaveAttribute("src", /\/plugins\/boardy\/stats/);
});
