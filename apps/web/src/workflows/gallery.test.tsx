import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi, type MockInstance } from "vitest";
import { ToastProvider } from "@protolabsai/ui/overlays";
import { api } from "../lib/api";
import { queryKeys } from "../lib/queries";
import type { WorkflowRecipe, WorkflowSummary } from "../lib/types";
import { parseRecipeText, toYaml, uniqueCopyName } from "./WorkflowGallery";
import { WorkflowsSurface } from "./WorkflowsSurface";

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const summary = (name: string, source: "bundled" | "saved", steps: number, kinds: string[]): WorkflowSummary => ({
  name, description: `${name} recipe`, inputs: [], source, kinds,
  steps: Array.from({ length: steps }, (_, i) => ({ id: `s${i}`, subagent: "researcher", depends_on: [] })),
});
const WORKFLOWS = [
  summary("zeta-saved", "saved", 1, ["subagent"]),
  summary("triage", "bundled", 2, ["gate", "subagent"]),
  summary("triage-copy", "saved", 2, ["subagent"]),
  summary("alpha", "bundled", 3, ["subagent"]),
];
const RECIPE: WorkflowRecipe = {
  name: "triage",
  description: "Sort the inbox",
  steps: [
    { id: "gather", subagent: "researcher", prompt: "Collect items\nabout {{inputs.topic}}" },
    { id: "rank", subagent: "researcher", prompt: "Rank them", depends_on: ["gather"] },
  ],
};

let container: HTMLElement;
let root: Root;
let client: QueryClient;
let validate: MockInstance<typeof api.validateWorkflow>;
let save: MockInstance<typeof api.saveWorkflow>;

beforeEach(async () => {
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(queryKeys.workflows, { workflows: WORKFLOWS });
  client.setQueryData(queryKeys.subagents, { subagents: [{ name: "researcher" }] });
  client.setQueryData(queryKeys.workflowRuns, { runs: [] });
  client.setQueryData(queryKeys.workflowRunHistory, { runs: [] });
  vi.spyOn(api, "workflows").mockResolvedValue({ workflows: WORKFLOWS });
  vi.spyOn(api, "workflowRuns").mockResolvedValue({ runs: [] });
  vi.spyOn(api, "workflowRunHistory").mockResolvedValue({ runs: [] });
  vi.spyOn(api, "workflowRecipe").mockImplementation(async (name: string) => ({ recipe: { ...RECIPE, name } }));
  validate = vi.spyOn(api, "validateWorkflow").mockResolvedValue({ errors: [] });
  save = vi.spyOn(api, "saveWorkflow").mockImplementation(async (recipe) => ({ saved: true, name: String(recipe.name) }));
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => root.render(
    <QueryClientProvider client={client}><ToastProvider><WorkflowsSurface /></ToastProvider></QueryClientProvider>,
  ));
});
afterEach(() => {
  act(() => root.unmount());
  client.clear();
  container.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const flush = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
const settle = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 260)); });
const click = async (element: Element | null | undefined) => {
  expect(element).toBeTruthy();
  await act(async () => (element as HTMLElement).click());
};
const buttonIn = (scope: ParentNode, label: string) => Array.from(scope.querySelectorAll<HTMLButtonElement>("button"))
  .find((b) => b.textContent?.trim() === label && !b.closest("[hidden]"));
const tab = (label: string) => Array.from(container.querySelectorAll<HTMLButtonElement>('[role="tab"]'))
  .find((t) => t.textContent?.startsWith(label));
const card = (name: string) => container.querySelector<HTMLElement>(`.workflow-gallery-card[data-recipe="${name}"]`)!;
const dialog = (): HTMLElement | null => {
  const open = document.querySelectorAll<HTMLElement>('[role="dialog"]');
  return open.length ? open[open.length - 1] : null;
};
async function typeRecipe(text: string) {
  const area = dialog()!.querySelector<HTMLTextAreaElement>('textarea[aria-label="recipe text"]')!;
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
  await act(async () => {
    setter.call(area, text);
    area.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await settle();
}
const saveButton = () => buttonIn(dialog()!, "Save")!;

it("lists bundled recipes before saved ones, each with its step count and kind badges", async () => {
  await click(tab("Gallery"));
  const cards = Array.from(container.querySelectorAll<HTMLElement>(".workflow-gallery-card"));
  expect(cards.map((c) => c.dataset.recipe)).toEqual(["alpha", "triage", "triage-copy", "zeta-saved"]);
  const triage = card("triage");
  expect(triage.querySelector(".workflow-gallery-steps")?.textContent).toBe("2 steps");
  const badges = Array.from(triage.querySelectorAll(".workflow-gallery-meta .pl-badge")).map((b) => b.textContent);
  expect(badges).toEqual(["gate", "subagent"]);
  expect(triage.textContent).toContain("bundled");
  expect(triage.textContent).toContain("triage recipe");
  expect(card("zeta-saved").querySelector(".workflow-gallery-steps")?.textContent).toBe("1 step");
  expect(card("zeta-saved").querySelector(".workflow-gallery-head")?.textContent).toContain("saved");
});

it("opens a bundled recipe read-only in Studio and a saved one editable", async () => {
  await click(tab("Gallery"));
  await click(buttonIn(card("triage"), "Open in Studio"));
  expect(tab("Studio")?.getAttribute("aria-selected")).toBe("true");
  const actions = container.querySelector(".workflow-picker-actions")!;
  expect(actions.textContent).toContain("read-only");
  expect(buttonIn(actions, "Edit")).toBeUndefined();
  expect(buttonIn(actions, "Delete")).toBeUndefined();
  expect(buttonIn(actions, "Duplicate")).toBeTruthy();

  await click(tab("Gallery"));
  await click(buttonIn(card("zeta-saved"), "Open in Studio"));
  const saved = container.querySelector(".workflow-picker-actions")!;
  expect(buttonIn(saved, "Edit")).toBeTruthy();
  expect(saved.textContent).not.toContain("read-only");
});

it("duplicates a recipe under a unique -copy name and opens the copy for editing", async () => {
  expect(uniqueCopyName("x", [])).toBe("x-copy");
  expect(uniqueCopyName("x", ["x-copy", "x-copy-2"])).toBe("x-copy-3");
  await click(tab("Gallery"));
  await click(buttonIn(card("triage"), "Duplicate"));
  await flush();
  expect(api.workflowRecipe).toHaveBeenCalledWith("triage");
  // "triage-copy" is taken, so the copy is "triage-copy-2" — with the source's steps.
  expect(save).toHaveBeenCalledTimes(1);
  const copy = save.mock.calls[0][0] as unknown as WorkflowRecipe;
  expect(copy.name).toBe("triage-copy-2");
  expect(copy.steps.map((s) => s.id)).toEqual(["gather", "rank"]);
  expect(tab("Studio")?.getAttribute("aria-selected")).toBe("true");
  const builder = container.querySelector(".workflow-builder");
  expect(builder).not.toBeNull();
  // The builder's workflow chip carries the copy's name.
  expect(builder!.textContent).toContain("triage-copy-2");
  expect(document.body.textContent).toContain("Duplicated as triage-copy-2");
});

it("shows /validate errors for an invalid import and never saves it", async () => {
  validate.mockResolvedValue({ errors: ["step 'a': unknown subagent 'nobody'", "missing output"] });
  await click(buttonIn(container, "Import"));
  expect(dialog()?.textContent).toContain("Import workflow");
  await typeRecipe(JSON.stringify({ name: "broken", steps: [{ id: "a", subagent: "nobody", prompt: "x" }] }));
  expect(validate).toHaveBeenCalledWith({ name: "broken", steps: [{ id: "a", subagent: "nobody", prompt: "x" }] });
  const errors = Array.from(dialog()!.querySelectorAll(".workflow-import-errors li")).map((li) => li.textContent);
  expect(errors).toEqual(["step 'a': unknown subagent 'nobody'", "missing output"]);
  expect(saveButton().disabled).toBe(true);
  await click(saveButton());
  expect(save).not.toHaveBeenCalled();

  // Text that isn't JSON is rejected client-side, before /validate.
  validate.mockClear();
  await typeRecipe("name: yaml-recipe\nsteps: []");
  expect(validate).not.toHaveBeenCalled();
  expect(dialog()!.textContent).toContain("no YAML parser");
  expect(saveButton().disabled).toBe(true);
});

it("imports a valid new recipe, and asks before overwriting one that exists", async () => {
  await click(buttonIn(container, "Import"));
  await typeRecipe(JSON.stringify({ ...RECIPE, name: "fresh" }));
  expect(saveButton().disabled).toBe(false);
  await click(saveButton());
  expect(save).toHaveBeenCalledWith(expect.objectContaining({ name: "fresh" }));
  expect(dialog()).toBeNull();
  expect(document.body.textContent).toContain("Imported fresh");

  save.mockClear();
  await click(buttonIn(container, "Import"));
  await typeRecipe(JSON.stringify(RECIPE));
  await click(saveButton());
  expect(save).not.toHaveBeenCalled();
  expect(dialog()?.textContent).toContain('Overwrite "triage"?');
  await click(buttonIn(dialog()!, "Cancel"));
  expect(save).not.toHaveBeenCalled();
  expect(dialog()?.textContent).toContain("Import workflow");
  await click(saveButton());
  await click(buttonIn(dialog()!, "Overwrite"));
  expect(save).toHaveBeenCalledWith(expect.objectContaining({ name: "triage" }));
  expect(dialog()).toBeNull();
});

it("imports a dropped recipe file through the Gallery drop zone", async () => {
  await click(tab("Gallery"));
  const zone = container.querySelector<HTMLElement>(".workflow-dropzone")!;
  const file = new File([JSON.stringify({ ...RECIPE, name: "dropped" })], "dropped.json", { type: "application/json" });
  const drop = new Event("drop", { bubbles: true, cancelable: true });
  Object.defineProperty(drop, "dataTransfer", { value: { files: [file] } });
  await act(async () => { zone.dispatchEvent(drop); });
  await settle();
  const area = dialog()!.querySelector<HTMLTextAreaElement>("textarea")!;
  expect(JSON.parse(area.value).name).toBe("dropped");
  expect(saveButton().disabled).toBe(false);
});

it("exports the recipe as YAML and JSON, with Copy and Download", async () => {
  const writeText = vi.fn(async () => {});
  Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
  const createObjectURL = vi.fn(() => "blob:recipe");
  const revokeObjectURL = vi.fn();
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL, revokeObjectURL }));
  const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

  await click(tab("Gallery"));
  await click(buttonIn(card("triage"), "Open in Studio"));
  await click(buttonIn(container.querySelector(".workflow-picker-actions")!, "Export"));
  await flush();
  const panel = container.querySelector<HTMLElement>(".workflow-export")!;
  const code = () => panel.querySelector(".pl-code-block__code")?.textContent ?? "";
  expect(code()).toBe(toYaml(RECIPE));
  expect(code()).toContain("name: triage\n");
  expect(code()).toContain("    prompt: |-\n      Collect items\n      about {{inputs.topic}}\n");

  await click(buttonIn(panel, "Copy"));
  expect(writeText).toHaveBeenCalledWith(toYaml(RECIPE));
  expect(document.body.textContent).toContain("Copied triage as YAML");

  // The DS segmented switch renders plain buttons in a group (not tabs).
  await click(buttonIn(panel.querySelector('[role="group"]')!, "JSON"));
  expect(JSON.parse(code())).toEqual(RECIPE);
  await click(buttonIn(panel, "Download triage.json"));
  expect(createObjectURL).toHaveBeenCalledTimes(1);
  const blob = (createObjectURL.mock.calls[0] as unknown as [Blob])[0];
  expect(JSON.parse(await blob.text())).toEqual(RECIPE);
  expect(anchorClick).toHaveBeenCalledTimes(1);
  expect(revokeObjectURL).toHaveBeenCalledWith("blob:recipe");
});

it("serializes YAML scalars safely and parses JSON imports only", () => {
  expect(toYaml({ a: "yes", b: "1.5", c: "", d: [], e: {}, f: true, g: 3, h: "has: colon", i: ["x", { j: 1, k: [2] }] }))
    .toBe('a: "yes"\nb: "1.5"\nc: ""\nd: []\ne: {}\nf: true\ng: 3\nh: "has: colon"\ni:\n  - x\n  - j: 1\n    k:\n      - 2\n');
  expect(toYaml({ p: "line one\nline two\n" })).toBe("p: |\n  line one\n  line two\n");
  expect(parseRecipeText("").error).toBeTruthy();
  expect(parseRecipeText("[1]").error).toContain("JSON object");
  expect(parseRecipeText('{"name": "n"}').recipe).toEqual({ name: "n" });
});
