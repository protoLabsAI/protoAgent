import { expect, test, type Page } from "@playwright/test";
import { STARTER_PROMPTS } from "../src/chat/starterPrompts";

type Prompt = { label: string; prompt: string; note?: string };
const original = [{ label: "Tour", prompt: "Show me around" }];
const saveButton = (page: Page) => page.getByRole("button", { name: "Save & apply", exact: true });
const runtimeSwitch = (page: Page) => page.locator('.setting-row[data-key="runtime.autostart_on_boot"] .pl-switch');

// Per-test persistence: the stock mock acknowledges writes without storing them. Keep
// reads and writes together so reopening Settings verifies the shared save/refetch flow.
async function settingsBackend(page: Page, initial: Prompt[] | null = original) {
  let prompts = initial;
  let autostart = false;
  const writes: { updates: Record<string, unknown>; layer: string }[] = [];
  const backend = { writes, fail: false };
  await page.route("**/api/config", async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    data.config.chat = { show_starter_prompts: true, starter_prompts: prompts };
    await route.fulfill({ json: data });
  });
  await page.route("**/api/settings/schema", async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    for (const group of data.groups) {
      for (const field of group.fields) {
        if (field.key === "runtime.autostart_on_boot") field.value = autostart;
      }
    }
    await route.fulfill({ json: data });
  });
  await page.route("**/api/settings", async (route) => {
    const body = route.request().postDataJSON();
    writes.push(body);
    if (backend.fail) {
      await route.fulfill({ status: 500, json: { detail: "Save unavailable" } });
      return;
    }
    if ("chat.starter_prompts" in body.updates) prompts = body.updates["chat.starter_prompts"];
    if ("runtime.autostart_on_boot" in body.updates) autostart = body.updates["runtime.autostart_on_boot"];
    await route.fulfill({ json: { ok: true, messages: ["config saved"], restart_required: [] } });
  });
  return backend;
}

async function openEditor(page: Page) {
  await page.goto("/app/", { waitUntil: "load" });
  await page.getByRole("button", { name: "Edit suggestions", exact: true }).click();
  await expect(page.locator(".settings-overlay .pl-sidenav__item--active")).toHaveText("Behavior");
  await expect(page.getByTestId("starter-prompts-editor")).toBeVisible();
}

async function expandRuntime(page: Page) {
  await page.locator(".pl-accordion__trigger").filter({ hasText: "Runtime" }).click();
  await expect(runtimeSwitch(page)).toBeVisible();
}

async function reopenBehavior(page: Page) {
  await page.keyboard.press("Escape");
  await expect(page.locator(".settings-overlay")).toHaveCount(0);
  await page.getByTestId("settings-widget").click();
  await expect(page.getByTestId("starter-prompts-editor")).toBeVisible();
}

test("Edit suggestions leaves Chat for an expanded, keyboard-accessible Behavior editor and one shared save", async ({ page }) => {
  const backend = await settingsBackend(page);
  await page.goto("/app/", { waitUntil: "load" });
  await page.getByTestId("settings-widget").click();
  await page.locator(".settings-overlay .pl-sidenav").getByRole("tab", { name: "Chat", exact: true }).click();
  await expect(page.locator(".settings-overlay .pl-sidenav__item--active")).toHaveText("Chat");
  await expect(page.getByTestId("starter-prompts-editor")).toHaveCount(0);
  await expect(page.getByTestId("starter-save")).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(page.locator(".settings-overlay")).toHaveCount(0);
  const edit = page.getByRole("button", { name: "Edit suggestions", exact: true });
  await edit.focus();
  await page.keyboard.press("Enter");
  await expect(page.locator(".settings-overlay .pl-sidenav__item--active")).toHaveText("Behavior");
  await expect(page.getByTestId("starter-label-0")).toBeVisible();
  await page.getByTestId("starter-show").focus();
  await page.keyboard.press("Tab");
  await expect(page.getByTestId("starter-label-0")).toBeFocused();
  await page.getByTestId("starter-prompt-0").fill("Show my available tools");
  await expandRuntime(page);
  await runtimeSwitch(page).click();
  await expect(saveButton(page)).toHaveCount(1);
  await expect(page.getByTestId("starter-save")).toHaveCount(0);
  expect(backend.writes).toEqual([]);
  await saveButton(page).click();
  await expect(saveButton(page)).toBeDisabled();
  expect(backend.writes).toEqual([{ layer: "agent", updates: {
    "chat.starter_prompts": [{ label: "Tour", prompt: "Show my available tools" }],
    "runtime.autostart_on_boot": true,
  } }]);
  await reopenBehavior(page);
  await expect(page.getByTestId("starter-prompt-0")).toHaveValue("Show my available tools");
  await expandRuntime(page);
  await expect(runtimeSwitch(page).locator("input")).toBeChecked();
});

test("Discard restores both drafts without writing, and incomplete prompt rows block the shared save", async ({ page }) => {
  const backend = await settingsBackend(page);
  await openEditor(page);
  await page.getByTestId("starter-prompt-0").fill("Changed draft");
  await expandRuntime(page);
  await runtimeSwitch(page).click();
  await page.getByRole("button", { name: "Discard", exact: true }).click();
  await expect(page.getByTestId("starter-prompt-0")).toHaveValue(original[0].prompt);
  await expect(runtimeSwitch(page).locator("input")).not.toBeChecked();
  await expect(saveButton(page)).toBeDisabled();
  await runtimeSwitch(page).click();
  await page.getByTestId("starter-add").click();
  await expect(page.getByTestId("starter-blank-warning")).toBeVisible();
  await expect(saveButton(page)).toBeDisabled();
  await page.getByTestId("starter-label-1").fill("Second");
  await expect(saveButton(page)).toBeDisabled();
  await page.getByTestId("starter-prompt-1").fill("Another prompt");
  await expect(saveButton(page)).toBeEnabled();
  expect(backend.writes).toEqual([]);
});

test("a failed shared save retains both edits for retry", async ({ page }) => {
  const backend = await settingsBackend(page);
  backend.fail = true;
  await openEditor(page);
  await page.getByTestId("starter-prompt-0").fill("Keep this edit");
  await expandRuntime(page);
  await runtimeSwitch(page).click();
  await saveButton(page).click();
  await expect(page.locator(".pl-toast", { hasText: "Save failed" })).toBeVisible();
  await expect(page.getByTestId("starter-prompt-0")).toHaveValue("Keep this edit");
  await expect(runtimeSwitch(page).locator("input")).toBeChecked();
  await expect(saveButton(page)).toBeEnabled();
  backend.fail = false;
  await saveButton(page).click();
  await expect(saveButton(page)).toBeDisabled();
  expect(backend.writes).toHaveLength(2);
  expect(backend.writes[1]).toEqual(backend.writes[0]);
});

test("an empty saved list stays empty; reset saves null and restores built-in suggestions", async ({ page }) => {
  const backend = await settingsBackend(page);
  await openEditor(page);
  await page.getByTestId("starter-remove-0").click();
  await saveButton(page).click();
  await expect(saveButton(page)).toBeDisabled();
  expect(backend.writes[0].updates).toEqual({ "chat.starter_prompts": [] });
  await reopenBehavior(page);
  await expect(page.getByTestId("starter-rows").locator("li")).toHaveCount(0);
  await expect(page.getByTestId("starter-using-defaults")).toHaveCount(0);
  await page.getByTestId("starter-reset").click();
  await expect(page.getByTestId("starter-using-defaults")).toBeVisible();
  await saveButton(page).click();
  await expect(saveButton(page)).toBeDisabled();
  expect(backend.writes[1].updates).toEqual({ "chat.starter_prompts": null });
  await reopenBehavior(page);
  await expect(page.getByTestId("starter-builtins").locator("li")).toHaveCount(STARTER_PROMPTS.length);
  await expect(page.getByTestId("starter-using-defaults")).toBeVisible();
});
