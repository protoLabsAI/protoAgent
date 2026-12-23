import { describe, expect, it } from "vitest";

import { shouldFocusPluginFrame } from "./PluginView";

describe("shouldFocusPluginFrame", () => {
  // jsdom doesn't compute isContentEditable.
  const editor = document.createElement("div");
  Object.defineProperty(editor, "isContentEditable", { value: true });

  it.each([
    ["body", document.body, false, true],
    ["rail button", document.createElement("button"), false, true],
    ["embedded view", document.body, true, false],
    ["input", document.createElement("input"), false, false],
    ["textarea", document.createElement("textarea"), false, false],
    ["select", document.createElement("select"), false, false],
    ["contenteditable", editor, false, false],
  ] as const)("%s", (_, activeElement, embedded, expected) => {
    expect(shouldFocusPluginFrame(activeElement, embedded)).toBe(expected);
  });
});
