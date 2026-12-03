import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { persistedChat } from "./persistedChat";

// Contextual quick-settings + the topbar Settings overlay (ADR 0048): a gear icon
// opens a dialog editing fields via the same /api/settings path, and the central
// two-home one-stop-shop is also openable as an overlay from the topbar.

// The header hamburger opens the app drawer (2026-06-18 IA pass): global actions
// (Settings, Telemetry) + the Docs/Changelog/GitHub links. "Settings" opens the one consolidated
// settings dialog (the same dialog the utility-bar pill opens — Global is no longer a
// separate home).
test("the header hamburger opens the app drawer → Settings dialog", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  await page.getByTestId("header-menu").click();
  // The whole sheet (head/body/FOOTER) — the DS Drawer dialog, named by its title
  // (#2222). The `app-drawer` testid now rides the body wrapper only, so footer
  // assertions below need the dialog scope; using the role also pins the a11y name.
  const drawer = page.getByRole("dialog", { name: "Menu" });
  await expect(drawer).toBeVisible();
  await expect(drawer.getByRole("button", { name: "Settings", exact: true })).toBeVisible();
  // The drawer is a single Settings door now (ADR 0048) — no separate Telemetry shortcut.
  await expect(drawer.getByRole("button", { name: "Usage & cost", exact: true })).toHaveCount(0);
  await expect(drawer.getByRole("link", { name: "Docs" })).toBeVisible();
  const changelog = drawer.getByRole("link", { name: "Changelog" });
  await expect(changelog).toBeVisible();
  await expect(changelog).toHaveAttribute("href", "https://agent.protolabs.studio/changelog/");
  await expect(changelog).toHaveAttribute("target", "_blank");
  // External link — assert rel guards against tabnabbing (security regression guard).
  await expect(changelog).toHaveAttribute("rel", "noreferrer");
  await expect(drawer.getByRole("link", { name: "GitHub" })).toBeVisible();
  // Footer: version badge + protoLabs.studio branding link.
  await expect(drawer.getByText("v9.9.9", { exact: true })).toBeVisible();
  const built = drawer.getByRole("link", { name: /built by protoLabs\.studio/i });
  await expect(built).toBeVisible();
  await expect(built).toHaveAttribute("href", "https://protolabs.studio");

  await drawer.getByRole("button", { name: "Settings", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Settings" });
  await expect(dialog).toBeVisible();
  // One consolidated surface — no scope toggle inside (the two-home toggle is gone).
  await expect(dialog.locator(".pl-tabs--segmented")).toHaveCount(0);
});

test("the chat composer model picker overrides the model per-tab (no global save)", async ({ page }) => {
  await page.goto("/app/", { waitUntil: "load" });
  // The composer's inline model picker is a PER-TAB override (not a global settings
  // write). It shows the effective model name and offers the gateway's models;
  // picking one stores it on the chat session and is sent with each turn.
  const trigger = page.getByRole("button", { name: "Model for this chat" });
  await expect(trigger).toBeVisible();

  // Picking a model must NOT POST /api/settings (that would change it globally).
  let settingsWrite = false;
  page.on("request", (r) => {
    if (r.url().endsWith("/api/settings") && r.method() === "POST") settingsWrite = true;
  });

  // Open the dropdown and pick a non-default model.
  await trigger.click();
  await page.getByRole("menuitem", { name: "protolabs/fast" }).click();

  // Trigger should now show the selected model name.
  await expect(trigger).toContainText("protolabs/fast");
  // The override lands on the chat session (persisted by a trailing timer) — once it is in
  // the store, any settings write the pick made has gone out too.
  await expect
    .poll(async () => JSON.stringify((await persistedChat(page)) ?? ""))
    .toContain("protolabs/fast");
  expect(settingsWrite).toBe(false);
});

test("Tools panel: the Filesystem group's shell/fs dialog disables run_command", async ({ page }) => {
  // The shell/fs policy is a chip ON the Filesystem tool group now (ADR 0048), not a global chip
  // above the search — it opens the same dialog (per-agent run_command kill switch, /api/settings).
  await openToolsTab(page);

  // Expand the Filesystem group to reveal its contextual settings chips, then open the dialog.
  await page.getByRole("button", { name: /Filesystem/ }).click();
  await page.getByRole("button", { name: "Shell & filesystem tools" }).click();
  const dialog = page.getByRole("dialog", { name: "Shell & filesystem tools" });
  await expect(dialog).toBeVisible();
  // All four gates render while their chain is satisfied (every parent is on).
  await expect(dialog.getByText("Allow shell commands")).toBeVisible();
  await expect(dialog.getByText("Require approval per command")).toBeVisible();
  // The safe-command allowlist renders in the same dialog, under the approval gate it relaxes.
  await expect(dialog.getByText("Commands that skip approval")).toBeVisible();

  const saved = page.waitForRequest(
    (r) => r.url().endsWith("/api/settings") && ["POST", "PUT"].includes(r.method()),
  );
  await dialog.locator('[data-key="filesystem.allow_run"] .pl-switch').click();
  // depends_on (#963), reactive off the in-form value: with run_command off, "Require approval
  // per command" (which depends on filesystem.allow_run) governs nothing and collapses.
  await expect(dialog.getByText("Require approval per command")).toHaveCount(0);
  // The chain is honoured one link at a time, NOT flattened: "Allow /bypass" depends on
  // run_requires_approval — whose value is still true — so it stays.
  await expect(dialog.getByText("Allow /bypass")).toBeVisible();
  // The switch we flipped is still there — its own parent (filesystem.enabled) is still on.
  await expect(dialog.getByText("Allow shell commands")).toBeVisible();

  await dialog.getByRole("button", { name: "Save" }).click();
  const req = await saved;
  const body = req.postDataJSON();
  expect(body.updates["filesystem.allow_run"]).toBe(false);
  expect(body.layer ?? "agent").toBe("agent"); // per-agent leaf, not box-wide
  await expect(page.locator(".pl-toast").getByText("Saved")).toBeVisible();
});

test("Tools panel: the Filesystem group's Work folders chip opens the fenced-roots dialog", async ({ page }) => {
  await openToolsTab(page);
  await page.getByRole("button", { name: /Filesystem/ }).click();
  await page.getByRole("button", { name: "Work folders" }).click();
  const dialog = page.getByRole("dialog", { name: "Work folders" });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Add folder" })).toBeVisible();
});

test("Work folders: Browse… picks a real folder from the SERVER, no typing", async ({ page }) => {
  // Typing was the only way to fill this field, and a path that doesn't exist is skipped
  // at graph build — if it was the only root, every filesystem tool unbinds. The picker
  // lists the SERVER's directories (a browser-native picker would describe the client's
  // machine, which is frequently not the one being configured) so the value is always
  // real. Walk a level down and confirm the chosen path lands in the row.
  await openToolsTab(page);
  await page.getByRole("button", { name: /Filesystem/ }).click();
  await page.getByRole("button", { name: "Work folders" }).click();
  const folders = page.getByRole("dialog", { name: "Work folders" });
  await folders.getByRole("button", { name: "Add folder" }).click();
  await folders.getByRole("button", { name: /Browse/ }).click();

  const picker = page.getByRole("dialog", { name: "Choose a folder" });
  await expect(picker).toBeVisible();
  await expect(picker.locator(".path-browser-cwd")).toHaveText("/home/op");
  // A folder row navigates on ONE click — no select-then-descend gesture.
  await picker.getByRole("option", { name: "dev" }).click();
  await expect(picker.locator(".path-browser-cwd")).toHaveText("/home/op/dev");
  await picker.getByRole("button", { name: "Use this folder" }).click();

  await expect(picker).toBeHidden();
  await expect(folders.getByLabel("Folder path")).toHaveValue("/home/op/dev");
});

// The old "Disabled tools" chip (a raw tools.disabled textarea) is gone — every row
// in the list carries an on/off switch writing the same denylist. These specs pin the
// row-toggle contract: the POST edits the RAW denylist (preserving entries it didn't
// touch, incl. stale names with no live tool) and off rows stay listed.
async function openToolsTab(page: Page) {
  await page.goto("/app/", { waitUntil: "load" });
  await page.getByTestId("header-menu").click();
  await page.getByTestId("app-drawer").getByRole("button", { name: "Settings", exact: true }).click();
  await page
    .locator(".settings-overlay .pl-sidenav")
    .getByRole("tab", { name: "Tools", exact: true })
    .click();
}

test("Tools panel: the Disabled tools chip is gone (row switches replaced it)", async ({ page }) => {
  await openToolsTab(page);
  await expect(page.getByRole("button", { name: "Disabled tools" })).toHaveCount(0);
  // The shell/fs policy is no longer a global chip above the search — it moved onto the Filesystem
  // group (opens on expand), so there's no "Shell & filesystem tools" trigger showing up top.
  await expect(page.getByRole("button", { name: "Shell & filesystem tools" })).not.toBeVisible();
});

test("Tools panel: toggling a tool row off appends it to tools.disabled", async ({ page }) => {
  await openToolsTab(page);

  // web_search sits in General — the first group, expanded by default.
  const row = page.locator(".tools-row", { has: page.getByText("web_search", { exact: true }) });
  await expect(row).toBeVisible();

  const saved = page.waitForRequest(
    (r) => r.url().endsWith("/api/settings") && ["POST", "PUT"].includes(r.method()),
  );
  await row.locator(".pl-switch").click();
  const req = await saved;
  const body = req.postDataJSON();
  // Appends the toggled name and PRESERVES the rest of the raw denylist — including
  // ghost_tool, a stale entry with no live tool row to recompute it from.
  expect(body.updates["tools.disabled"]).toEqual(["run_command", "ghost_tool", "web_search"]);
  expect(body.layer ?? "agent").toBe("agent"); // per-agent leaf, not box-wide
});

test("Tools panel: an off tool stays listed and toggles back on", async ({ page }) => {
  await openToolsTab(page);

  // run_command ships disabled in the fixture — still listed (dimmed) under Filesystem.
  await page.locator(".pl-accordion__trigger", { hasText: "Filesystem" }).click();
  const row = page.locator(".tools-row", { has: page.getByText("run_command", { exact: true }) });
  await expect(row).toBeVisible();
  await expect(row).toHaveClass(/tools-row--off/);

  const saved = page.waitForRequest(
    (r) => r.url().endsWith("/api/settings") && ["POST", "PUT"].includes(r.method()),
  );
  await row.locator(".pl-switch").click();
  const req = await saved;
  // Re-enabling removes ONLY run_command; the stale ghost_tool entry survives.
  expect(req.postDataJSON().updates["tools.disabled"]).toEqual(["ghost_tool"]);
});
