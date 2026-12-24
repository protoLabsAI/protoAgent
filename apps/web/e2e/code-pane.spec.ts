import { expect, test, type Page } from "@playwright/test";

import { withCodePane } from "./codePane";
import { expandToolCard } from "./toolcard";

// The code pane (ADR 0112): a project editor + diff viewer docked beside chat. The agent
// points (show_code → a `code-ref` chip that auto-opens the pane on the live stream), tool
// results link their paths into it, and the Diff tab shows the working tree vs HEAD. Mock
// data: e2e/codeFixtures.mjs. The pane is an opt-in toolset (`filesystem.code_pane`, default
// off) — every test here runs with it ON; the OFF console is code-pane-off.spec.ts.

test.beforeEach(async ({ page }) => {
  await withCodePane(page);
});

async function send(page: Page, prompt: string) {
  await page.goto("/app/", { waitUntil: "load" });
  const composer = page.getByPlaceholder(/Message protoAgent/i);
  await composer.waitFor({ state: "visible" });
  await composer.fill(prompt);
  await composer.press("Enter");
}

/** The pierre host renders rows inside a shadow root — count the rows matching `sel`. */
async function shadowCount(page: Page, sel: string): Promise<number> {
  return page.locator('[data-testid="code-pane-body"] diffs-container').evaluate(
    (el, s) => el.shadowRoot?.querySelectorAll(s).length ?? 0,
    sel,
  );
}

/** Is row `line` inside the pane body's visible box? */
async function lineVisible(page: Page, line: number): Promise<boolean> {
  return page.locator('[data-testid="code-pane-body"]').evaluate((body, n) => {
    const row = body.querySelector("diffs-container")?.shadowRoot?.querySelector(`[data-line="${n}"]`);
    if (!row) return false;
    const b = body.getBoundingClientRect();
    const r = row.getBoundingClientRect();
    return r.top >= b.top && r.bottom <= b.bottom;
  }, line);
}

test("show_code: the chip renders and the pane opens at the range, with the note", async ({ page }) => {
  await send(page, "SHOWCODE: show me the auth check");

  const chip = page.getByTestId("code-ref-chip");
  await expect(chip).toBeVisible();
  await expect(chip).toContainText("src/server.ts:23-29");
  await expect(chip).toContainText("constant-time");

  // Live stream → the pane auto-opens (desktop), on the dock that isn't chat's.
  const pane = page.getByTestId("code-pane");
  await expect(pane).toBeVisible();
  await expect(page.locator(".pl-appshell__col--right").getByTestId("code-pane")).toBeVisible();
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/server.ts");
  await expect(page.getByTestId("code-pane-range")).toHaveText("L23–29");
  await expect(page.getByTestId("code-pane-note")).toContainText("XOR-folded");

  // The range is highlighted (number + content cell per line) and scrolled into view.
  await expect.poll(() => shadowCount(page, "[data-selected-line]")).toBeGreaterThanOrEqual(7);
  await expect.poll(() => lineVisible(page, 23)).toBe(true);
});

test("a reload does NOT re-open the pane from the transcript (live stream only)", async ({ page }) => {
  await send(page, "SHOWCODE: once");
  await expect(page.getByTestId("code-pane")).toBeVisible();
  // Switch the right dock back to Work, reload: the hydrated chip must not steal it again.
  await page.getByRole("button", { name: "Work", exact: true }).first().click();
  await expect(page.getByTestId("code-pane")).toHaveCount(0);
  await page.reload({ waitUntil: "load" });
  await expect(page.getByTestId("code-ref-chip")).toBeVisible();
  await page.waitForTimeout(500);
  await expect(page.getByTestId("code-pane")).toHaveCount(0);
  // …but the chip still opens it on a click.
  await page.getByTestId("code-ref-chip").click();
  await expect(page.getByTestId("code-pane-range")).toHaveText("L23–29");
});

test("a read_file path link opens the pane at the read's lines", async ({ page }) => {
  await send(page, "READFILE: look at the handler");
  const card = page.locator(".pl-toolcard").first();
  await expect(card).toBeVisible();
  await expandToolCard(page, card);
  const link = page.locator("a.tool-editor-link").first();
  await expect(link).toBeVisible();
  await expect(link).toHaveText("src/server.ts:34");
  await link.click();
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/server.ts");
  await expect(page.getByTestId("code-pane-range")).toHaveText("L34–45");
  await expect.poll(() => lineVisible(page, 34)).toBe(true);
});

test("a line-less open starts at the TOP of the file, not scrolled to its end", async ({ page }) => {
  await send(page, "READBIG: the whole thing");
  const card = page.locator(".pl-toolcard").first();
  await expect(card).toBeVisible();
  await expandToolCard(page, card);
  const link = page.locator("a.tool-editor-link").first();
  await expect(link).toHaveText("src/big.ts");
  await link.click();
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/big.ts");
  await expect.poll(() => lineVisible(page, 1), { timeout: 10_000 }).toBe(true);
  await page.waitForTimeout(1500); // past any late re-layout
  expect(await lineVisible(page, 1)).toBe(true);
  expect(await paneScrollTop(page)).toBe(0);
});

test("Diff tab: file list with +/- counts, a hidden secret, and a click opens the line", async ({ page }) => {
  await send(page, "SHOWCODE: diff please");
  await expect(page.getByTestId("code-pane")).toBeVisible();
  await page.getByTestId("code-pane").getByRole("group", { name: "Workspace view" }).getByRole("button", { name: "Diff", exact: true }).click();

  const list = page.getByTestId("code-pane-files");
  await expect(list.locator("button")).toHaveCount(7);
  await expect(list.locator("button").first()).toContainText("src/server.ts");
  await expect(list.locator("button").first()).toContainText("+6");
  await expect(list.locator("button").first()).toContainText("−1");
  const secret = list.locator("button", { hasText: ".env" });
  await expect(secret).toBeDisabled();
  await expect(secret).toContainText("hidden");
  await expect(page.locator(".code-pane__branch")).toContainText("feat/constant-time-auth");

  // The picked file's patch renders; a click on an added row opens it in the File tab.
  const diffHost = page.locator(".code-pane__body--diff diffs-container");
  await expect.poll(() => diffHost.evaluate((el) => el.shadowRoot?.querySelectorAll("[data-line]").length ?? 0)).toBeGreaterThan(0);
  await diffHost.evaluate((el) => {
    const rows = [...(el.shadowRoot?.querySelectorAll<HTMLElement>("[data-line-type='change-addition'][data-line]") ?? [])];
    const row = rows.find((r) => r.getAttribute("data-line") === "25") ?? rows[0];
    row?.click();
  });
  await expect(page.getByTestId("code-pane").getByRole("group", { name: "Workspace view" }).getByRole("button", { name: "File", exact: true, pressed: true })).toBeVisible();
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/server.ts");
  await expect(page.getByTestId("code-pane-range")).toHaveText(/^L2\d$/);

  // Another file in the list swaps the patch.
  await page.getByTestId("code-pane").getByRole("group", { name: "Workspace view" }).getByRole("button", { name: "Diff", exact: true }).click();
  await list.locator("button", { hasText: "notes/todo.md" }).click();
  await expect
    .poll(() => diffHost.evaluate((el) => el.shadowRoot?.textContent?.includes("rate-limit") ?? false))
    .toBe(true);
});

for (const [prompt, testId, text] of [
  ["SHOWSECRET", "code-pane-denied", "Hidden: secret-like file"],
  ["SHOWGONE", "code-pane-gone", "no longer exists"],
  ["SHOWBINARY", "code-pane-binary", "Binary file"],
  ["SHOWDIR", "code-pane-error", "is a folder, not a file"],
] as const) {
  test(`error state: ${prompt}`, async ({ page }) => {
    await send(page, `${prompt}: point`);
    await expect(page.getByTestId(testId)).toContainText(text);
  });
}

test("Diff tab: a pure rename, an oversized new file, and a DELETED line opening the current file", async ({ page }) => {
  await send(page, "SHOWCODE: diff edge cases");
  await expect(page.getByTestId("code-pane")).toBeVisible();
  await page.getByTestId("code-pane").getByRole("group", { name: "Workspace view" }).getByRole("button", { name: "Diff", exact: true }).click();
  const list = page.getByTestId("code-pane-files");

  // A rename with no hunks: never a blank body.
  await list.locator("button", { hasText: "notes/new-name.md" }).click();
  await expect(list.locator("button", { hasText: "notes/new-name.md" })).toContainText("notes/old-name.md");
  await expect(page.getByTestId("code-pane-renamed")).toContainText("Renamed from notes/old-name.md");
  await expect(page.getByTestId("code-pane-no-hunks")).toContainText("only the name");

  // An untracked file over the server's cap.
  await list.locator("button", { hasText: "dumps/data.json" }).click();
  await expect(list.locator("button", { hasText: "dumps/data.json" })).toContainText("too large");
  await expect(page.getByTestId("code-pane-too-large")).toContainText("Too large to show");

  // A deleted line (old 11) opens the CURRENT file at the nearest new-side line (9), not 11.
  await list.locator("button", { hasText: "src/moved.ts" }).click();
  const diffHost = page.locator(".code-pane__body--diff diffs-container");
  await expect
    .poll(() => diffHost.evaluate((el) => el.shadowRoot?.querySelectorAll("[data-line-type='change-deletion']").length ?? 0))
    .toBeGreaterThan(0);
  await diffHost.evaluate((el) => {
    el.shadowRoot?.querySelector<HTMLElement>("[data-line-type='change-deletion'][data-line]")?.click();
  });
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/moved.ts");
  await expect(page.getByTestId("code-pane-range")).toHaveText("L9");
});

test("a deep jump in a 45k-line file reaches EOF and pages back", async ({ page }) => {
  await send(page, "SHOWHUGE45: deep");
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/huge45.ts");
  const pager = page.getByTestId("code-pane-pager");
  await expect(pager).toContainText("Lines 25,001–45,000 of 45,000");
  await expect(pager.getByRole("button", { name: /Later/ })).toHaveCount(0); // EOF is on screen
  await expect.poll(() => lineVisible(page, 30000), { timeout: 10_000 }).toBe(true);
  await pager.getByRole("button", { name: /Earlier/ }).click();
  await expect(pager).toContainText("Lines 5,001–25,000 of 45,000");
  await expect(pager.getByRole("button", { name: /Later/ })).toBeVisible();
});

test("a cut long line gets a quiet note — not the paging notice", async ({ page }) => {
  await send(page, "SHOWMINIFIED: bundle");
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/minified.js");
  await expect(page.getByTestId("code-pane-cut-lines")).toContainText("1 very long line is cut short");
  await expect(page.getByTestId("code-pane-pager")).toHaveCount(0);
});

test("the header and Recent use the server's canonical path", async ({ page }) => {
  await send(page, "SHOWALIAS: via the symlink");
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/server.ts");
  await page.getByTestId("code-pane-recent").getByRole("button", { name: /Recent/ }).click();
  await expect(page.locator(".code-pane__recent-item")).toHaveCount(1);
  await expect(page.locator(".code-pane__recent-item").first()).toContainText("src/server.ts:23");
});

test("a reload with the Code surface up restores the file you were reading", async ({ page }) => {
  await send(page, "SHOWCODE: before reload");
  await expect(page.getByTestId("code-pane-range")).toHaveText("L23–29");
  await page.reload({ waitUntil: "load" });
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/server.ts");
  await expect(page.getByTestId("code-pane-note")).toContainText("XOR-folded");
});

test("a 20k-line file opens fast at a deep line (virtualized; plain past the highlight cap)", async ({ page }) => {
  await send(page, "SHOWHUGE: deep");
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/huge.ts");
  await expect.poll(() => lineVisible(page, 15000), { timeout: 10_000 }).toBe(true);
  // Only a window of rows is in the DOM, not 20k of them.
  expect(await shadowCount(page, "[data-line]")).toBeLessThan(2000);
});

test("follow mode (opt-in): a completed read_file moves the pane; the pin holds it", async ({ page }) => {
  await send(page, "SHOWCODE: start");
  await expect(page.getByTestId("code-pane-range")).toHaveText("L23–29");

  // OFF by default: a read doesn't move the pane.
  const composer = page.getByPlaceholder(/Message protoAgent/i);
  await expect(page.getByTestId("code-follow")).toHaveAttribute("aria-pressed", "false");
  await composer.fill("FOLLOWREAD: one");
  await composer.press("Enter");
  await expect(page.getByText("Read the generated rows.").first()).toBeVisible();
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/server.ts");

  // ON: the next read lands the pane on it, scrolled to the range.
  await page.getByTestId("code-follow").click();
  await expect(page.getByTestId("code-follow")).toHaveAttribute("aria-pressed", "true");
  await composer.fill("FOLLOWREAD: two");
  await composer.press("Enter");
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/big.ts");
  await expect(page.getByTestId("code-pane-range")).toHaveText("L2400–2419");
  await expect.poll(() => lineVisible(page, 2400), { timeout: 15_000 }).toBe(true);

  // Pinned: follow doesn't move away. (Revisit server.ts from the trail, then read again.)
  await page.getByTestId("code-pane-recent").getByRole("button", { name: /Recent/ }).click();
  await page.locator(".code-pane__recent-item", { hasText: "src/server.ts:23-29" }).click();
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/server.ts");
  await page.getByTestId("code-pin").click();
  await page.waitForTimeout(900); // past the follow throttle
  await composer.fill("FOLLOWREAD: three");
  await composer.press("Enter");
  await expect(page.getByText("Read the generated rows.").nth(2)).toBeVisible();
  await page.waitForTimeout(900);
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/server.ts");
});

/** Hover the pane body and wheel UP — no click, the way a reader scrolls back. */
async function wheelUpOverPane(page: Page, dy = 150) {
  const box = (await page.locator(".code-pane__virt").boundingBox())!;
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  for (let i = 0; i < 5; i++) {
    await page.mouse.wheel(0, -dy / 5);
    await page.waitForTimeout(30);
  }
}

const paneScrollTop = (page: Page) => page.locator(".code-pane__virt").evaluate((el) => el.scrollTop);

// The scroll-to-line settle loop used to re-snap for ~4 s after an open, undoing a wheel-up —
// for good on a short file whose target sits near the end (the wanted offset is past the max
// scroll, so it never "settles"): the view kept yanking back to the bottom.
for (const [label, lines] of [
  ["a short file whose target sits near the end", 30],
  ["a file with room above and below the target", 0],
] as const) {
  test(`a wheel-up right after opening is not fought: ${label}`, async ({ page }) => {
    if (lines) {
      await page.route("**/api/fs/file?*", async (route) => {
        const res = await route.fetch();
        const body = await res.json();
        if (body.path !== "src/server.ts" || !body.text) return route.fulfill({ response: res, json: body });
        const text = body.text.split("\n").slice(0, lines).join("\n") + "\n";
        await route.fulfill({ response: res, json: { ...body, text, line_count: lines, end: lines } });
      });
    }
    await send(page, "SHOWCODE: scroll back");
    await expect.poll(() => shadowCount(page, "[data-selected-line]")).toBeGreaterThanOrEqual(7);
    await expect.poll(() => lineVisible(page, 23)).toBe(true);
    const landed = await paneScrollTop(page);
    expect(landed).toBeGreaterThan(100);

    await wheelUpOverPane(page);
    await expect.poll(() => paneScrollTop(page)).toBeLessThan(landed - 100);
    const scrolled = await paneScrollTop(page);
    await page.waitForTimeout(1000);
    expect(await paneScrollTop(page)).toBe(scrolled);
  });
}

test("follow: a new jump still moves the pane after the operator scrolled away", async ({ page }) => {
  await send(page, "SHOWCODE: start");
  await expect(page.getByTestId("code-pane-range")).toHaveText("L23–29");
  await page.getByTestId("code-follow").click();
  const composer = page.getByPlaceholder(/Message protoAgent/i);
  await composer.fill("FOLLOWREAD: one");
  await composer.press("Enter");
  await expect(page.getByTestId("code-pane-path")).toHaveText("src/big.ts");
  await expect.poll(() => lineVisible(page, 2400), { timeout: 15_000 }).toBe(true);

  // The operator reads upward — not fought…
  await wheelUpOverPane(page, 1500);
  await expect.poll(() => lineVisible(page, 2400)).toBe(false);
  const scrolled = await paneScrollTop(page);
  await page.waitForTimeout(1000);
  expect(await paneScrollTop(page)).toBe(scrolled);

  // …and the agent's next read still lands the pane on it (a new open re-arms the scroll).
  await page.waitForTimeout(900); // past the follow throttle
  await composer.fill("FOLLOWREAD: two");
  await composer.press("Enter");
  await expect(page.getByText("Read the generated rows.").nth(1)).toBeVisible();
  await expect.poll(() => lineVisible(page, 2400), { timeout: 15_000 }).toBe(true);
});

test("pair on an unsaved selection, keep the draft across tabs and compare a concurrent edit", async ({ page }) => {
  let revision = "first";
  let text = "const value = 1;\r\n";
  await page.route("**/api/fs/explore?*", (route) => route.fulfill({ json: {
    entries: [{ kind: "file", path: "other.ts" }], write: true, truncated: false,
  } }));
  await page.route("**/api/fs/file**", async (route) => {
    const request = route.request();
    if (request.method() === "POST") {
      const body = request.postDataJSON();
      if (body.revision !== revision) return route.fulfill({ status: 409, json: { detail: { code: "conflict", reason: "Changed" } } });
      text = body.text;
      revision = "saved";
      return route.fulfill({ json: { path: body.path, revision } });
    }
    const path = new URL(request.url()).searchParams.get("path");
    return route.fulfill({ json: {
      project: "app", path, size: text.length, start: 1, end: 1, line_count: 1,
      truncated: false, binary: false, language: "ts", text, revision,
    } });
  });

  await send(page, "SHOWCODE: pair with me");
  const pane = page.getByTestId("code-pane");
  const editor = pane.locator(".cm-content");
  await editor.click();
  await editor.press("ControlOrMeta+Home");
  await page.keyboard.insertText("export ");
  await editor.press("ControlOrMeta+s");
  await expect.poll(() => text).toBe("export const value = 1;\r\n");
  await editor.press("ControlOrMeta+Home");
  await page.keyboard.insertText("// draft ");
  await editor.press("ControlOrMeta+a");
  await pane.getByRole("button", { name: "Ask", exact: true }).click();
  await expect(page.getByPlaceholder(/Message protoAgent/i)).toHaveValue(/unsaved draft[\s\S]*\/\/ draft export/);

  await pane.getByRole("button", { name: "Explorer" }).click();
  const fileRow = pane.getByRole("button", { name: "other.ts", exact: true });
  expect(await page.evaluate(() => matchMedia("(hover: hover)").matches)).toBe(true);
  expect(Math.round((await fileRow.boundingBox())!.height)).toBe(25);
  await fileRow.click();
  await expect(page.getByTestId("code-pane-path")).toHaveText("other.ts");
  text = "const value = 2;\r\n";
  revision = "external";
  await pane.getByTitle("app/src/server.ts", { exact: true }).filter({ hasText: "server.ts" }).first().click();
  await expect(editor).toContainText("// draft export");
  await expect(pane.getByRole("button", { name: "Save", exact: true })).toBeDisabled();
  await pane.getByRole("button", { name: "Compare" }).click();
  await expect(pane.locator(".ide-compare diffs-container")).toBeVisible();
  await pane.getByRole("button", { name: "Keep draft for editing" }).click();
  await expect(pane.getByRole("button", { name: "Save", exact: true })).toBeEnabled();
  expect(text).toBe("const value = 2;\r\n");
  await editor.press("ControlOrMeta+a");
  await page.keyboard.insertText("// merged\nconst value = 2;\n");
  await editor.press("ControlOrMeta+s");
  await expect.poll(() => text).toBe("// merged\r\nconst value = 2;\r\n");
});
