import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it } from "vitest";
import { InfoButton } from "./InfoButton";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
let host: HTMLDivElement, root: Root;

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

it.each(["Enter", " "])("opens with native button activation (%j) and restores focus on Escape", async (key) => {
  await act(async () => root.render(<InfoButton label="Model">
    <p>Technical detail: model.name</p><a href="#docs">Learn more</a>
  </InfoButton>));
  const trigger = host.querySelector("button")!;
  expect(trigger.type).toBe("button");
  expect(trigger.getAttribute("aria-label")).toBe("More about Model");
  expect(trigger.textContent).toBe("");
  expect(trigger.querySelector("svg")?.getAttribute("aria-hidden")).toBe("true");
  expect(trigger.hasAttribute("title")).toBe(false);
  expect(trigger.tabIndex).toBe(0);
  trigger.focus();
  expect(document.activeElement).toBe(trigger);
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  const id = trigger.getAttribute("aria-controls")!;
  expect(id).toBeTruthy();
  expect(document.body.textContent).not.toContain("model.name");

  await act(async () => {
    const allowed = trigger.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }));
    // jsdom doesn't perform native keyboard activation. Supply the browser's default
    // click for an uncancelled Enter keydown or Space keyup on this real button.
    if (allowed && key === "Enter") trigger.click();
    const released = trigger.dispatchEvent(new KeyboardEvent("keyup", { key, bubbles: true, cancelable: true }));
    if (allowed && released && key === " ") trigger.click();
  });
  expect(trigger.getAttribute("aria-expanded")).toBe("true");
  expect(trigger.getAttribute("aria-controls")).toBe(id);
  const content = document.getElementById(id)!;
  expect(content.textContent).toContain("Technical detail: model.name");
  const link = content.querySelector("a")!;
  link.focus();
  expect(document.activeElement).toBe(link);

  await act(async () => {
    link.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
  });
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(document.getElementById(id)).toBeNull();
  expect(document.activeElement).toBe(trigger);
});
