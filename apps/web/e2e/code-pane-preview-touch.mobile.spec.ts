import { expect, test } from "@playwright/test";

import { withCodePane } from "./codePane";

// The Code pane bar on a phone (docs/design/engineer-workspace.md §6): File · Diff · Preview and
// the Explorer button each answer a finger 44px wide — checked by hit-testing the real layout,
// not by reading CSS. The overlay is a local ::after rule until @protolabsai/ui-css ships ds-s76;
// the bar's sideways scroll used to clip it (measured File 60×27, Explorer 40×40).
test("mobile: the Code pane's mode buttons and Explorer have a 44px tap area", async ({ page }) => {
  await withCodePane(page);
  await page.goto("/app/", { waitUntil: "load" });
  const composer = page.getByPlaceholder(/Message protoAgent/i);
  await composer.waitFor({ state: "visible" });
  await composer.fill("SHOWCODE: on the phone");
  await composer.press("Enter");
  await page.getByTestId("code-ref-chip").click();
  await expect(page.getByTestId("code-pane")).toBeVisible();
  // A transient toast (the chat's) may sit over the bar; hit-test the bar, not the toast.
  await expect(page.locator(".pl-toast")).toHaveCount(0, { timeout: 15_000 });

  const group = page.getByRole("group", { name: "Workspace view" });
  const controls = [
    group.getByRole("button", { name: "File" }),
    group.getByRole("button", { name: "Diff" }),
    group.getByRole("button", { name: "Preview" }),
    page.getByTestId("code-pane").getByRole("button", { name: "Explorer" }),
  ];
  for (const control of controls) {
    await expect(control).toBeVisible();
    const misses = await control.evaluate((el) => {
      const r = el.getBoundingClientRect();
      const cx = r.left + r.width / 2;
      const cy = r.top + r.height / 2;
      const out: string[] = [];
      for (const [dx, dy, side] of [[0, -21, "above"], [0, 21, "below"], [-21, 0, "left"], [21, 0, "right"]] as const) {
        const hit = document.elementFromPoint(cx + dx, cy + dy);
        if (!hit || !(hit === el || el.contains(hit))) out.push(`${side}: ${hit?.className || hit?.tagName || "nothing"}`);
      }
      return out;
    });
    expect(misses, await control.textContent() || "Explorer").toEqual([]);
  }
  // The bar still fits the phone: nothing spills past the pane's edge.
  const spill = await page.locator(".code-pane__bar").evaluate((bar) => {
    const pane = bar.closest(".code-pane")!.getBoundingClientRect();
    return Array.from(bar.children).some((c) => c.getBoundingClientRect().right > pane.right + 0.5);
  });
  expect(spill).toBe(false);
});

// The touch Pick hint's Element · Area control (§4.10): each choice answers a finger 44px
// tall although the segmented strip is 34px — hit-tested on the real layout. The strip's
// sideways scroll used to clip the overlay to the strip (measured 34px).
test("mobile: the Pick hint's Element and Area choices have a 44px tap area", async ({ page }) => {
  await withCodePane(page);
  const state = {
    project: "app", device: "fit", presets: {},
    server: {
      running: true, url_confirmed: true, url: "http://localhost:5173/", framework: "vite",
      command: "npm run dev", pid: 42, exit_code: null, log: [], started_at: 1000,
    },
  };
  await page.route("**/api/plugins/agent_browser/preview", (route) => route.fulfill({ json: state }));
  await page.route("**/api/plugins/agent_browser/preview/project", (route) => route.fulfill({ json: state }));
  await page.route("**/api/plugins/agent_browser/nav", (route) => route.fulfill({ json: { ok: true, skipped: true } }));
  await page.goto("/app/", { waitUntil: "load" });
  const composer = page.getByPlaceholder(/Message protoAgent/i);
  await composer.waitFor({ state: "visible" });
  await composer.fill("SHOWCODE: on the phone");
  await composer.press("Enter");
  await page.getByTestId("code-ref-chip").click();
  await page.getByRole("group", { name: "Workspace view" }).getByRole("button", { name: "Preview" }).click();
  await page.getByRole("button", { name: "Pick", exact: true }).click();
  await expect(page.locator(".pl-toast")).toHaveCount(0, { timeout: 15_000 });

  const hint = page.locator(".preview-picks__hint");
  const before = await hint.boundingBox();
  for (const name of ["Element", "Area"]) {
    const control = hint.getByRole("group", { name: "Pick" }).getByRole("button", { name });
    await expect(control).toBeVisible();
    const misses = await control.evaluate((el) => {
      const r = el.getBoundingClientRect();
      const cx = r.left + r.width / 2;
      const cy = r.top + r.height / 2;
      const out: string[] = [];
      for (const [dx, dy, side] of [[0, -21, "above"], [0, 21, "below"]] as const) {
        const hit = document.elementFromPoint(cx + dx, cy + dy);
        if (!hit || !(hit === el || el.contains(hit))) out.push(`${side}: ${hit?.className || hit?.tagName || "nothing"}`);
      }
      return out;
    });
    expect(misses, name).toEqual([]);
  }
  // The tap area grew, the hint bar did not.
  expect(await hint.boundingBox()).toEqual(before);
  expect(before!.height).toBeLessThan(44);

  // §4.9: a double-click never selects the console's own overlay or labels, and the hint's
  // instructions wrap instead of being cut off.
  expect(await page.locator(".preview-picks__overlay").evaluate((el) => {
    const style = getComputedStyle(el);
    return style.userSelect || style.webkitUserSelect;
  })).toBe("none");
  expect(await hint.locator(".preview-picks__help").evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
});
