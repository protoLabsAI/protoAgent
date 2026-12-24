import { expect, test, type Locator, type Page } from "@playwright/test";

import { seedCurrentChat } from "./chat-helpers";
import { withArtifactPanel } from "./artifactPanel";
import { withCodePane } from "./codePane";

// Runs under the `mobile` Playwright project (iPhone 13 device profile) — see
// playwright.config.ts. The desktop project ignores this file: the chat-first shell
// only exists below 768px (ADR 0086), so these would fail at 1200px by design.
// Viewport is set by the device profile; no setViewportSize needed.

// ── Chat-first mobile shell (ADR 0035 D6 as amended) ────────────────────────────────
// Replaces the old "bottom quick-bar" spec: mobile is no longer a responsive collapse of
// the dual-rail IA, it's a distinct shell where chat is the root and surfaces push over it.
test("mobile shell: chat is the root, surfaces push over it", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });

  // Below the breakpoint the DS shell is gone entirely — rails AND the old bottom quick-bar.
  await expect(page.locator(".pl-rail")).toHaveCount(0);
  await expect(page.locator(".pl-mobilenav")).toHaveCount(0);
  await expect(page.locator(".mshell")).toBeVisible();

  // Chat is the root: no back affordance, and the session title doubles as the switcher
  // (the DS TabBar's <select> collapse is suppressed here).
  await expect(page.locator('button[aria-label="Back"]')).toHaveCount(0);
  await expect(page.locator(".chat-tabbar-wrap")).toHaveCount(0);
  await expect(page.locator(".pl-prompt")).toBeVisible();

  // Drawer → a surface pushes over chat, with a back affordance and the surface's label.
  await page.getByTestId("header-menu").click();
  const drawer = page.getByTestId("app-drawer");
  await expect(drawer).toBeVisible();
  await drawer.getByRole("button", { name: "Knowledge", exact: true }).click();
  await expect(drawer).toHaveCount(0); // picking a surface closes the drawer
  await expect(page.locator(".mshell-pushed")).toBeVisible();
  await expect(page.locator(".mshell-title-text")).toHaveText("Knowledge");
  await expect(page.getByRole("button", { name: "Open Work", exact: true })).toHaveCount(0);

  // The streaming-continuity contract (#613): chat is COVERED, never unmounted — a pushed
  // view must not tear down an in-flight turn.
  await expect(page.locator(".chat-stage")).toHaveCount(1);

  // Back returns to the chat root.
  await page.locator('button[aria-label="Back"]').click();
  await expect(page.locator(".mshell-pushed")).toHaveCount(0);
});

test("mobile: drawer and handle share the Work sheet and preserve its section", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  const handle = page.getByRole("button", { name: "Open Work", exact: true });
  await handle.tap();
  const sheet = page.getByRole("dialog", { name: "Work", exact: true });
  await expect(sheet).toBeVisible();
  await expect(sheet).toHaveClass(/pl-drawer--full/);
  await expect(page.locator(".mshell-pushed")).toHaveCount(0);
  await expect(page.locator(".chat-stage")).toHaveCount(1);
  await sheet.getByRole("button", { name: /Work sections/ }).click();
  await page.getByRole("menuitemradio", { name: "Doing now", exact: true }).click();
  await sheet.getByRole("button", { name: "Close", exact: true }).tap();
  await expect(sheet).toHaveCount(0);
  await expect(handle).toBeFocused();

  await page.getByTestId("header-menu").tap();
  const drawer = page.getByTestId("app-drawer");
  // The drawer entry reads "Work, N need you" while anything needs attention — the mock's
  // undelivered priority-now page counts through the shared workGroups selector.
  await drawer.getByRole("button", { name: /^Work(,|$)/ }).tap();
  await expect(drawer).toHaveCount(0);
  await expect(sheet).toBeVisible();
  await expect(sheet.getByRole("button", { name: /Work sections/ })).toContainText("Doing now");
  await expect(page.locator(".mshell-pushed")).toHaveCount(0);
  await sheet.getByRole("button", { name: "Close", exact: true }).tap();
  await expect(sheet).toHaveCount(0);

  await handle.focus();
  await page.keyboard.press("Enter");
  await expect(sheet).toBeVisible();
  await sheet.getByRole("button", { name: "Close", exact: true }).tap();
  await expect(sheet).toHaveCount(0);

  // Exercise real pointer capture with release outside the handle.
  for (const [dx, dy] of [[0, -30], [60, -60], [0, -60]]) {
    const box = (await handle.boundingBox())!;
    const x = box.x + box.width / 2;
    const y = box.y + box.height / 2;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x + dx, y + dy, { steps: 6 });
    await page.mouse.up();
    if (dx === 0 && dy === -60) await expect(sheet).toBeVisible();
    else await expect(sheet).toHaveCount(0);
  }
});

test("mobile shell: the session sheet replaces the tab strip", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });

  // The sheet is a DS `Drawer side="bottom"` (role=dialog, labelled by its "Chats" title).
  const sheet = page.getByRole("dialog", { name: "Chats" });

  // Tapping the title opens the sheet; it lists the sessions and can start a new one.
  await page.locator(".mshell-title").click();
  await expect(sheet).toBeVisible();
  await expect(page.locator(".session-sheet-row")).not.toHaveCount(0);

  // The current chat is a pristine blank, so "New" would just hand it back — both the
  // sheet's New and the header "+" are disabled rather than reading as a dead tap.
  await expect(page.locator(".session-sheet-new")).toBeDisabled();

  // Escape dismisses it (the DS Drawer owns Esc), and focus returns to the title trigger
  // that opened it — the Drawer traps focus but the consumer restores it on close.
  await page.keyboard.press("Escape");
  await expect(sheet).toHaveCount(0);
  await expect(page.locator(".mshell-title")).toBeFocused();
  await expect(page.locator('button[aria-label="New chat"]')).toBeDisabled();

  // Use the chat, and creating becomes available again.
  await seedCurrentChat(page);
  await expect(page.locator('button[aria-label="New chat"]')).toBeEnabled();
  await page.locator(".mshell-title").click();
  await page.locator(".session-sheet-new").click();
  await expect(sheet).toHaveCount(0); // creating closes the sheet

  await page.locator(".mshell-title").click();
  await expect(page.locator(".session-sheet-row")).toHaveCount(2);
  // A click on the DS Drawer overlay (outside the sheet panel) also dismisses it.
  await page.locator(".pl-overlay--drawer").click({ position: { x: 8, y: 8 } });
  await expect(sheet).toHaveCount(0);
});

// Safari does not focus tapped buttons. Keep the iPhone touch profile in both engines.
test("returns to its opener after touch and keyboard dismissal", async ({ page, browserName }) => {
  await page.goto("/app/", { waitUntil: "load" });
  const opener = page.locator("button.mshell-title");
  const composer = page.getByPlaceholder(/Message protoAgent/i);
  const sheet = page.getByRole("dialog", { name: "Chats", exact: true });
  await expect(opener).toHaveAccessibleName("New chat");
  await expect(opener).toHaveAttribute("aria-haspopup", "dialog");
  await expect(opener).toHaveAttribute("aria-expanded", "false");
  const box = await opener.boundingBox();
  expect(box && box.width >= 44 && box.height >= 44).toBe(true);

  for (const dismissal of ["Escape", "Close", "overlay"] as const) {
    // Start away from the opener so capturing stale focus cannot pass on iOS.
    await composer.focus();
    await expect(composer).toBeFocused();
    await opener.tap();
    await expect(sheet).toBeVisible();
    await expect(sheet).toHaveAttribute("aria-modal", "true");
    await expect(opener).toHaveAttribute("aria-expanded", "true");
    await expect.poll(() => sheet.evaluate((el) => el.contains(document.activeElement))).toBe(true);
    if (dismissal === "Escape") await page.keyboard.press("Escape");
    else if (dismissal === "Close") await sheet.getByRole("button", { name: "Close", exact: true }).tap();
    else await page.locator(".pl-overlay--drawer").tap({ position: { x: 8, y: 8 } });
    await expect(sheet).toHaveCount(0);
    await expect(opener, `focus after ${dismissal}`).toBeFocused();
    await expect(opener).toHaveAttribute("aria-expanded", "false");
  }

  for (const key of ["Enter", "Space"]) {
    // Reopen from restored focus without programmatically focusing the title.
    await page.keyboard.press(key);
    await expect(sheet).toBeVisible();
    // Safari's default keyboard setting uses Option+Tab to include buttons.
    const tabs = browserName === "webkit" ? ["Alt+Tab", "Alt+Shift+Tab"] : ["Tab", "Shift+Tab"];
    for (const tab of tabs) {
      await page.keyboard.press(tab);
      await expect.poll(() => sheet.evaluate((el) => el.contains(document.activeElement))).toBe(true);
    }
    await page.keyboard.press("Escape");
    await expect(sheet).toHaveCount(0);
    await expect(opener).toBeFocused();
  }
});

// Guards #2512: the sheet's Delete must run the SAME confirm lifecycle as the desktop
// tab strip — never a silent local removal that skips the dialog and the server purge.
test("mobile shell: deleting from the session sheet confirms first", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });

  const sheet = page.getByRole("dialog", { name: "Chats" });

  // Two sessions so a delete is offered (a lone session has no ✕ in the sheet).
  await seedCurrentChat(page);
  await page.locator(".mshell-title").click();
  await page.locator(".session-sheet-new").click();
  await expect(sheet).toHaveCount(0);

  // Tap a row's ✕ → the sheet yields to the confirm dialog; nothing deleted yet.
  await page.locator(".mshell-title").click();
  await expect(page.locator(".session-sheet-row")).toHaveCount(2);
  await page.locator(".session-sheet-del").first().click();
  await expect(sheet).toHaveCount(0);
  const dialog = page.getByRole("dialog", { name: "Delete this chat?" });
  await expect(dialog).toBeVisible();

  // Cancel keeps both sessions. (Scope to the dialog: the Work surface can render a work-row
  // whose status badge reads "Cancelled", which an unscoped name:"Cancel" would match.)
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  await page.locator(".mshell-title").click();
  await expect(page.locator(".session-sheet-row")).toHaveCount(2);

  // Confirm deletes — and the server purge rides along (the request the desktop
  // path also sends; its absence was the memory-retention leak in #2512).
  const purge = page.waitForRequest(
    (r) => r.url().includes("/api/chat/sessions/") && r.method() === "DELETE",
  );
  await page.locator(".session-sheet-del").first().click();
  await expect(dialog).toBeVisible();
  await page.getByRole("button", { name: "Delete chat" }).click();
  await purge;
  await page.locator(".mshell-title").click();
  await expect(page.locator(".session-sheet-row")).toHaveCount(1);
});

// Guards the actual complaint: "+" was trivially spammable into a pile of blank chats.
test("mobile shell: new-chat never piles up blanks", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });

  const newChat = page.locator('button[aria-label="New chat"]');
  await expect(newChat).toBeDisabled(); // pristine blank → nothing to create

  await seedCurrentChat(page);
  await newChat.click(); // now a real second chat
  await expect(newChat).toBeDisabled(); // …which is itself pristine, so no third

  await page.locator(".mshell-title").click();
  await expect(page.locator(".session-sheet-row")).toHaveCount(2); // never 3+
});

// Guards the two defect classes the mobile audit turned up — both silent, both the kind
// that creep back without a test pinning them.
test("mobile shell: no input zooms iOS, no touch target under 44px", async ({ page }) => {
  await withCodePane(page);
  await page.goto("/app/", { waitUntil: "load" });

  // iOS Safari zooms the viewport on focus of any control computing under 16px. Before the
  // touch-input pass EVERY control in the app was 13-14.4px, including the chat composer.
  const zoomers = await page.evaluate(() =>
    [...document.querySelectorAll("input,textarea,select")]
      .filter((el) => parseFloat(getComputedStyle(el).fontSize) < 16)
      .map((el) => el.className?.toString() || el.tagName),
  );
  expect(zoomers).toEqual([]);

  // The Work handle mounts after the first paint; measuring before it rendered is why this check
  // only caught its 22px bar some of the time (#5389). Wait for it, and prove its grown hit area
  // is real: a tap 20px above the bar lands on the handle, not the transcript.
  const handle = page.locator(".mshell-work-handle");
  await expect(handle).toBeVisible();
  expect(
    await handle.evaluate((el) => {
      const b = el.getBoundingClientRect();
      const hit = document.elementFromPoint(b.left + b.width / 2, b.top - 20);
      return !!hit && (hit === el || el.contains(hit));
    }),
  ).toBe(true);

  // 44px is the HIG minimum. Hit areas may be expanded via an ::after overlay rather than
  // the box itself (so the composer bar doesn't reflow), so measure both.
  const small = await page.evaluate(() => {
    const out: string[] = [];
    for (const el of document.querySelectorAll("button,a,[role=button]")) {
      const r = el.getBoundingClientRect();
      if (!r.width) continue;
      const after = getComputedStyle(el, "::after");
      const w = Math.max(r.width, parseFloat(after.minWidth) || 0);
      const h = Math.max(r.height, parseFloat(after.minHeight) || 0);
      if (w < 44 || h < 44) out.push(`${el.className?.toString() || el.tagName} ${w}x${h}`);
    }
    return out;
  });
  expect(small).toEqual([]);

  // The Preview text-edit field (§4.9) uses the 16px step: its own class must not pull it back
  // under the floor. Open Code so its stylesheet is live, then measure the field's real cascade.
  await page.getByTestId("header-menu").tap();
  await page.getByTestId("app-drawer").getByRole("button", { name: "Code", exact: true }).tap();
  await expect(page.getByTestId("code-pane")).toBeVisible();
  const textEditField = await page.evaluate(() => {
    const panel = document.createElement("div");
    panel.className = "preview-text-edit";
    panel.innerHTML = '<label class="preview-text-edit__label"><textarea class="pl-textarea preview-text-edit__field"></textarea></label>';
    document.querySelector("[data-testid=code-pane]")!.appendChild(panel);
    const size = parseFloat(getComputedStyle(panel.querySelector("textarea")!).fontSize);
    panel.remove();
    return size;
  });
  expect(textEditField).toBeGreaterThanOrEqual(16);
});

// ── The palette on the shell that needs it most (ADR 0057 finding 04) ─────────────────
// A phone has no keyboard to press `palette.toggle` with, so before this button the palette
// — and with it every Settings section, the chat's verbs, live knowledge search, and every
// surface behind the drawer — was simply unreachable on mobile. The shortcut was the only
// door, and this is the shell with no shortcuts.
test("mobile shell: the palette is reachable without a keyboard", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await expect(page.locator(".mshell")).toBeVisible();

  const btn = page.getByRole("button", { name: "Search commands" });
  await expect(btn).toBeVisible();
  // No chord rendered here — there is nothing to teach on a device that cannot press one.
  await expect(btn).toHaveText("");

  await expect(page.locator(".pl-cmdk__panel")).toHaveCount(0);
  await btn.tap();
  await expect(page.locator(".pl-cmdk__panel")).toBeVisible();

  // And it is a REAL palette, not just a panel: the root list renders and is searchable.
  // `memory` is the query the whole arc exists to answer — it returned "No matches" before.
  const input = page.locator(".pl-cmdk__panel .pl-cmdk-commands__input");
  await input.fill("memory");
  await expect(
    page.locator(".pl-cmdk__panel .pl-cmdk-commands__label", { hasText: /^Memory$/ }),
  ).toBeVisible();
});

// ── Code pane on a phone (ADR 0112 × ADR 0086) ──────────────────────────────────────────
// show_code never takes over the screen: the chip lands in chat and the pane stays closed;
// a tap on the chip pushes the Code surface over chat, with a back affordance.
test("mobile: show_code never auto-opens the pane; tapping the chip pushes it", async ({ page }) => {
  await withCodePane(page); // the code pane toolset is opt-in (default off)
  await page.goto("/app/", { waitUntil: "load" });
  const composer = page.getByPlaceholder(/Message protoAgent/i);
  await composer.waitFor({ state: "visible" });
  await composer.fill("SHOWCODE: on the phone");
  await composer.press("Enter");

  const chip = page.getByTestId("code-ref-chip");
  await expect(chip).toBeVisible();
  await page.waitForTimeout(300);
  await expect(page.locator(".mshell-pushed")).toHaveCount(0);

  await chip.click();
  await expect(page.locator(".mshell-pushed")).toBeVisible();
  await expect(page.locator(".mshell-title-text")).toHaveText("Code");
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/server.ts");
  await expect(page.getByTestId("code-pane-note")).toBeVisible();
  // Follow mode is desktop-only.
  await expect(page.getByTestId("code-follow")).toHaveCount(0);

  await page.locator('button[aria-label="Back"]').click();
  await expect(page.locator(".mshell-pushed")).toHaveCount(0);
});

test("mobile: Code explorer has separate 44px touch targets", async ({ page }) => {
  await withCodePane(page);
  const entries = ["index.ts", "server.ts", "config.ts"].map((path) => ({ kind: "file", path }));
  await page.route("**/api/fs/explore?*", (route) => route.fulfill({ json: {
    entries, write: true, truncated: false,
  } }));
  await page.goto("/app/", { waitUntil: "load" });
  await page.getByTestId("header-menu").tap();
  await page.getByTestId("app-drawer").getByRole("button", { name: "Code", exact: true }).tap();

  const explorer = page.getByRole("complementary", { name: "Project explorer" });
  const rows = explorer.locator(".ide-entries button");
  await expect(rows).toHaveCount(entries.length);

  // Measure the buttons themselves so an overlay cannot mask cramped rows.
  async function expectTouchTarget(target: Locator) {
    const box = (await target.boundingBox())!;
    expect(box.width, target.toString()).toBeGreaterThanOrEqual(44);
    expect(box.height, target.toString()).toBeGreaterThanOrEqual(44);
    return box;
  }

  await expectTouchTarget(explorer.getByRole("combobox", { name: "Work folder" }));
  await expectTouchTarget(explorer.getByRole("button", { name: "New file" }));
  await expectTouchTarget(explorer.getByRole("button", { name: "Refresh files" }));
  let previousBottom = 0;
  for (const row of await rows.all()) {
    const box = await expectTouchTarget(row);
    expect(box.y).toBeGreaterThanOrEqual(previousBottom);
    previousBottom = box.y + box.height;
  }
});

// ── Artifact chip on a phone (#3617 × ADR 0086) ─────────────────────────────────────────
// Same rule as code-ref: the agent writing an artifact never takes over the screen — the
// chip lands in chat, and a tap pushes the Artifact panel over it, on the chip's version.
test("mobile: an artifact-ref never auto-opens the panel; tapping the chip pushes it on that version", async ({ page }) => {
  await withArtifactPanel(page);
  await page.goto("/app/", { waitUntil: "load" });
  const composer = page.getByPlaceholder(/Message protoAgent/i);
  await composer.waitFor({ state: "visible" });
  await composer.fill("ARTIFACTREF V1 on the phone");
  await composer.press("Enter");

  const chip = page.getByTestId("artifact-ref-chip");
  await expect(chip).toBeVisible();
  await expect(chip).toContainText("v1 of 3");
  await page.waitForTimeout(400);
  await expect(page.locator(".mshell-pushed")).toHaveCount(0);

  await chip.click();
  await expect(page.locator(".mshell-pushed")).toBeVisible();
  await expect(page.locator(".mshell-title-text")).toHaveText("Artifact");
  const panel = page.frameLocator('iframe[title="Artifact"]');
  await expect(panel.locator("#vlabel")).toHaveText("v1 of 3");
  await expect(panel.frameLocator("#frame").locator("svg#v1")).toHaveCount(1);
});


// ── Pair this phone by typing a code (ADR 0087 D3 amendment, #4336 S2) ─────────────────
// A phone that can't scan the Devices QR opens the console, hits the AuthGate, and types the
// short code instead of an operator token. The mock isn't token-gated, so the gate is
// simulated by 401ing every /api/* request that lacks the device token the claim hands back.
test("mobile: AuthGate pairs this phone from a typed code (16px input, 44px targets)", async ({ page }) => {
  const DEVICE_TOKEN = "e2e-device-token";
  const claims: unknown[] = [];
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    if (req.url().endsWith("/api/pairing/claim")) {
      const body = req.postDataJSON();
      claims.push(body);
      // The real server folds case/dashes/look-alikes; the console sends the code as shown.
      if (body.code !== "3HV8T-QW6RN") {
        return route.fulfill({ status: 403, contentType: "application/json", body: JSON.stringify({ ok: false, error: "invalid or expired pairing code" }) });
      }
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ ok: true, token: DEVICE_TOKEN, device: { id: "ph1", name: "iPhone", kind: "device" } }),
      });
    }
    if ((req.headers()["authorization"] || "") === `Bearer ${DEVICE_TOKEN}`) return route.fallback();
    return route.fulfill({ status: 401, contentType: "application/json", body: JSON.stringify({ detail: "Unauthorized" }) });
  });

  await page.goto("/app/", { waitUntil: "load" });
  const dialog = page.getByRole("dialog", { name: "Authentication required" });
  await expect(dialog).toBeVisible({ timeout: 10_000 });
  await dialog.getByRole("button", { name: "Have a pairing code?" }).tap();

  const input = dialog.getByTestId("auth-pair-code");
  await expect(input).toBeVisible();
  // Touch floor inside the gate: no iOS focus-zoom, no undersized tap targets.
  expect(await input.evaluate((el) => parseFloat(getComputedStyle(el).fontSize))).toBeGreaterThanOrEqual(16);
  for (const name of ["Use a token instead", "Pair this device"]) {
    const box = await dialog.getByRole("button", { name }).boundingBox();
    expect(box && box.height >= 44 && box.width >= 44, `${name} ${JSON.stringify(box)}`).toBe(true);
  }

  // A wrong code reads as words, not "HTTP 403", and the gate stays up.
  await input.fill("zzzzzzzzzz");
  await dialog.getByRole("button", { name: "Pair this device" }).tap();
  await expect(dialog.getByRole("alert")).toContainText("didn't work");
  await expect(dialog).toBeVisible();

  // Typed the way a phone keyboard types it — lower-case, no dash — and formatted as shown.
  await input.fill("3hv8tqw6rn");
  await expect(input).toHaveValue("3HV8T-QW6RN");
  await dialog.getByRole("button", { name: "Pair this device" }).tap();
  await expect(dialog).not.toBeVisible();
  await expect(page.locator(".pl-prompt")).toBeVisible({ timeout: 15_000 });
  // The phone is TOLD it worked, under the name it now has in the operator's list (#4336 S3).
  await expect(page.getByText("Paired as iPhone")).toBeVisible();
  await expect(page.getByText(/Rename or remove it in Settings ▸ Devices/)).toBeVisible();
  // Its own key, not the operator's (#4336 S3).
  expect(await page.evaluate(() => window.localStorage.getItem("protoagent.deviceToken"))).toBe(DEVICE_TOKEN);
  expect(await page.evaluate(() => window.localStorage.getItem("protoagent.authToken"))).toBeNull();
  expect(claims.length).toBe(2);
});

// ── #4336 S7.5: the home origin's offline notice on the phone shell (ADR 0121 D1) ────────
test("mobile shell: a paired phone whose home stops answering is shown its other addresses", async ({ page }) => {
  // The notice probes the phone's other addresses for an "answering" hint. Those are fixture
  // origins here; under an enforced console CSP the probe only reaches the agent's configured
  // public URLs (connect-src), so this runs without the policy (the server reports it by default).
  await page.setExtraHTTPHeaders({ "x-e2e-csp": "off" });
  await page.addInitScript(() => {
    window.localStorage.setItem("protoagent.deviceToken", "e2e-device-token");
    window.localStorage.setItem("protoagent.deviceId", "dev-phone1");
    window.localStorage.setItem(
      "protoagent.deviceAddresses",
      JSON.stringify([
        { kind: "tailnet_https", origin: "https://box.tail1234.ts.net", requirement: "tailscale" },
        { kind: "lan", origin: window.location.origin, requirement: "same_network" },
      ]),
    );
  });
  await page.route("**/api/devices/self", (route) =>
    route.fulfill({ json: { device: { id: "dev-phone1", name: "iPhone", kind: "device", scope: "device", rotate_due: false, created_at: 1, last_seen_at: null } } }),
  );
  await page.goto("/app/", { waitUntil: "load" });
  await expect(page.locator(".mshell")).toBeVisible();
  await page.route("**/healthz", (route) => route.abort("internetdisconnected"));
  for (let i = 0; i < 2; i++) await page.evaluate(() => window.dispatchEvent(new Event("offline")));
  const notice = page.getByTestId("home-origin-notice");
  await expect(notice).toBeVisible();
  await expect(notice.getByRole("link")).toHaveText(["Tailnet HTTPS · box.tail1234.ts.net"]);
  await expect(notice).toContainText("Opening one means pairing this phone again there.");
});


// ── Phone Conversations tab (other conversations C5, docs/design/other-conversations.md §3.7) ──
// The pinned Conversations tab becomes an item at the top of the session sheet; its read-only list
// and thread fill the screen. Backed by the C1 store (GET /api/conversations) and the C2/C3
// pane/reader — both stubbed here on the mock backend, which has no outside A2A threads of its own.
// Titles deliberately avoid the words "session sheet" so these stay on the chromium `mobile`
// project and are not also pulled into the `mobile-webkit` grep.
const recentIso = () => new Date(Date.now() - 60 * 60 * 1000).toISOString();

function phoneConversationRows() {
  return [
    // A running "For you" thread → the item shows an info dot (no pulse on the tab itself).
    { session_id: "ctx-phone-1", title: "Weekly digest request", origin_label: "From Claude Code for Josh", group: "for_you", last_updated: recentIso(), turn_count: 2, active: true, last_state: "working" },
    { session_id: "ctx-phone-2", title: "Nightly summary", origin_label: "From the API", group: "automated", last_updated: recentIso(), turn_count: 1, active: false, last_state: "completed" },
  ];
}

async function stubPhoneConversations(page: Page, rows = phoneConversationRows()) {
  await page.route("**/api/conversations*", (route) => route.fulfill({ json: { conversations: rows } }));
  // The thread the reader opens: its summary (200 = still stored) and its turns body.
  await page.route("**/api/chat/sessions/ctx-phone-1", (route) =>
    route.fulfill({ json: { session_id: "ctx-phone-1", active: true, turn_count: 2, last_updated: recentIso(), last_state: "working" } }),
  );
  await page.route("**/api/chat/sessions/ctx-phone-1/turns*", (route) =>
    route.fulfill({
      json: {
        turns: [
          { task_id: "t1", state: "working", last_updated: recentIso(), text: "Here is your weekly digest.", history: [{ role: "user", parts: [{ text: "Can you put together the weekly digest?" }] }] },
        ],
      },
    }),
  );
}

test("mobile: Conversations pins above the chats, and its list and a thread fill the screen", async ({ page }, testInfo) => {
  await stubPhoneConversations(page);
  await page.goto("/app/", { waitUntil: "load" });
  await expect(page.locator(".mshell")).toBeVisible();

  // The Conversations item appears after Chats/New, with the count, a status dot and "Read-only",
  // and no delete control.
  await page.locator(".mshell-title").click();
  const sheet = page.getByRole("dialog", { name: "Chats" });
  await expect(sheet).toBeVisible();
  const item = page.locator(".session-sheet-convo");
  await expect(item).toBeVisible();
  await expect(item).toContainText("From others");
  await expect(item).toContainText("2"); // the 7-day count
  await expect(item).toContainText("Read-only");
  await expect(item.locator(".pl-dot")).toHaveCount(1);
  await expect(item.locator(".pl-dot--info")).toHaveCount(1);
  await expect(item.locator(".pl-dot--pulse")).toHaveCount(0);
  await expect(item.locator('[aria-label^="Delete"]')).toHaveCount(0);

  // Sheet order: New → the item → a divider → the chat rows. All four tops are read in ONE
  // pass: the sheet slides up as it opens, so two separate reads landed on different frames
  // and compared a later, higher position with an earlier, lower one.
  const order = [".session-sheet-new", ".session-sheet-convo", ".session-sheet-divider", ".session-sheet-row"];
  const tops = await page.evaluate(
    (selectors) => selectors.map((sel) => document.querySelector(sel)?.getBoundingClientRect().top ?? null),
    order,
  );
  expect(tops.every((top) => top !== null), `all four are in the sheet: ${JSON.stringify(tops)}`).toBe(true);
  expect([...tops].sort((a, b) => a! - b!), "New, item, divider, rows from top to bottom").toEqual(tops);
  expect(new Set(tops).size, "four distinct positions").toBe(4);

  // Tapping it closes the sheet and shows the list full screen under a "From others" header.
  await item.click();
  await expect(sheet).toHaveCount(0);
  await expect(page.locator(".mshell-title-text")).toHaveText("From others");
  const pane = page.locator(".mshell-conversations .conversations-pane");
  await expect(pane).toBeVisible();

  // Tapping a thread opens it full screen; the header gets ← List, which returns to the list.
  await pane.locator(".conversations-row__btn").first().click();
  await expect(page.locator(".mshell-conversations .conversation-reader")).toBeVisible();
  await expect(page.getByRole("heading", { level: 2 })).toBeFocused();
  await expect(page.getByRole("tooltip")).toHaveCount(0);
  await testInfo.attach("reader-title-on-open-390px", {
    body: await page.screenshot({ path: testInfo.outputPath("reader-title-on-open-390px.png") }),
    contentType: "image/png",
  });
  const back = page.locator(".mshell-back-list");
  await expect(back).toBeVisible();
  await expect(back).toContainText("List");
  // The footer is one row (revision 4): the lock + "Read-only" on the left, an icon-only Copy link
  // and Continue on the right (the reader's own in-band back is hidden; the app header owns ← List).
  const footer = page.locator(".mshell-conversations .conversation-reader__footer");
  await expect(footer.locator(".conversation-reader__footer-actions")).toBeVisible();
  await expect(footer.getByRole("button", { name: "Continue in a new chat" })).toBeVisible();
  await expect(footer.getByRole("button", { name: "Copy link" })).toBeVisible();
  // Copy link is icon-only here and the long clause is dropped — both hidden by the phone CSS.
  await expect(footer.locator(".conversation-reader__footer-copy-label")).toBeHidden();
  await expect(footer.locator(".conversation-reader__footer-note-rest")).toBeHidden();
  // Every phone footer target clears the 44px touch floor — Copy link included, even though its
  // Tooltip wraps it in a span.pl-tip-wrap that a direct-child CSS rule would have missed.
  const copyBtn = footer.getByRole("button", { name: "Copy link" });
  const continueBtn = footer.getByRole("button", { name: "Continue in a new chat" });
  const lock = footer.locator(".conversation-reader__footer-lock");
  for (const target of [copyBtn, continueBtn, lock]) {
    const box = (await target.boundingBox())!;
    expect(box.height).toBeGreaterThanOrEqual(44);
  }
  expect((await copyBtn.boundingBox())!.width).toBeGreaterThanOrEqual(44);
  await back.click();
  await expect(page.locator(".mshell-conversations .conversations-pane")).toBeVisible();
  await expect(page.locator(".mshell-conversations .conversation-reader")).toHaveCount(0);
});

test("mobile: no Conversations item when there are no conversations", async ({ page }) => {
  await stubPhoneConversations(page, []);
  await page.goto("/app/", { waitUntil: "load" });
  await page.locator(".mshell-title").click();
  await expect(page.getByRole("dialog", { name: "Chats" })).toBeVisible();
  await expect(page.locator(".session-sheet-row")).not.toHaveCount(0); // the chats are still listed
  await expect(page.locator(".session-sheet-convo")).toHaveCount(0);
  await expect(page.locator(".session-sheet-divider")).toHaveCount(0);
});

test("mobile: a long-press on the Conversations item offers Hide", async ({ page }) => {
  await stubPhoneConversations(page);
  await page.goto("/app/", { waitUntil: "load" });
  await page.locator(".mshell-title").click();
  const item = page.locator(".session-sheet-convo");
  await expect(item).toBeVisible();
  // A long-press is modelled as a contextmenu (the handler treats them the same, matching the
  // desktop tab's right-click); it opens the single Hide entry.
  await item.dispatchEvent("contextmenu", { clientX: 40, clientY: 400, bubbles: true });
  await expect(page.getByRole("menuitem", { name: "Hide “From others”" })).toBeVisible();
});

test("mobile: a device that hid the tab shows no Conversations item", async ({ page }) => {
  await stubPhoneConversations(page);
  // The per-device hide preference the long-press menu writes (lib/storage.ts registry key).
  await page.addInitScript(() => window.localStorage.setItem("protoagent.conversations.hidden", "1"));
  await page.goto("/app/", { waitUntil: "load" });
  await page.locator(".mshell-title").click();
  await expect(page.getByRole("dialog", { name: "Chats" })).toBeVisible();
  await expect(page.locator(".session-sheet-row")).not.toHaveCount(0);
  await expect(page.locator(".session-sheet-convo")).toHaveCount(0);
});

test("mobile: Work opens from the palette as a full-height sheet and restores focus", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  const opener = page.getByRole("button", { name: "Search commands" });
  await opener.tap();
  const palette = page.locator(".pl-cmdk__panel");
  await palette.locator(".pl-cmdk-commands__input").fill("Open Work");
  await palette.locator(".pl-cmdk-commands__label", { hasText: /^Open Work$/ }).click();
  const sheet = page.locator(".pl-drawer--bottom.pl-drawer--full");
  await expect(sheet).toBeVisible();
  await expect(sheet).toHaveAccessibleName("Work");
  await expect(sheet.locator(".pl-drawer__title")).toHaveText("Work");
  await expect(page.locator(".pl-dialog")).toHaveCount(0);
  await expect(sheet.getByRole("button", { name: /^(Expand|Dock to rail)$/ })).toHaveCount(0);
  await expect.poll(async () => sheet.evaluate((el) => {
    const rect = el.getBoundingClientRect();
    return Math.abs(rect.height - window.innerHeight) < 2 && Math.abs(rect.width - window.innerWidth) < 2
      && Math.abs(rect.top) < 2 && Math.abs(rect.left) < 2;
  })).toBe(true);
  await sheet.getByRole("button", { name: "Close", exact: true }).tap();
  await expect(sheet).toHaveCount(0);
  await expect(opener).toBeFocused();
});
