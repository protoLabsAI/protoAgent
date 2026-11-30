// @vitest-environment node
import { describe, expect, it } from "vitest";

import { type BuilderStep, type StudioEdge, deriveEdges, downstreamOf, edgeSentence, uniqueStepId, upstreamOf } from "./builderOps";

const step = (id: string, dependsOn: string[] = []): BuilderStep => ({
  id,
  subagent: "researcher",
  prompt: "p",
  dependsOn,
  gate: false,
});

describe("deriveEdges", () => {
  it("collects raw and named references across prompts, code inputs and conditions", () => {
    const steps: BuilderStep[] = [
      { ...step("score"), outputs: [{ name: "sources", type: "json" }] },
      {
        ...step("brief", ["score", "research"]),
        kind: "code",
        prompt: "{{ steps.score.output }} {{steps.score.outputs.sources}}",
        inputs: {
          raw: "{{steps.score.output}}",
          sources: "{{steps.score.outputs.sources}} {{steps.score.outputs.count}}",
          other: "{{steps.other-copy.output}}",
        },
        code: "# {{steps.not_a_template.output}}",
      },
      { ...step("enough", ["score"]), kind: "condition", expr: "{{steps.score.outputs.count}} > 3 and {{steps.score.output}} != ''" },
      { ...step("another"), prompt: "{{steps.score.outputs.sources}}" },
    ];
    const before = structuredClone(steps);
    expect(deriveEdges(steps)).toEqual([
      { source: "score", target: "brief", kind: "data", port: undefined },
      { source: "score", target: "brief", kind: "data", port: "sources" },
      { source: "score", target: "brief", kind: "data", port: "count" },
      { source: "other-copy", target: "brief", kind: "data", port: undefined },
      { source: "research", target: "brief", kind: "order" },
      { source: "score", target: "enough", kind: "data", port: "count" },
      { source: "score", target: "enough", kind: "data", port: undefined },
      { source: "score", target: "another", kind: "data", port: "sources" },
    ]);
    expect(steps).toEqual(before);
  });

  it.each([true, false])("derives a %s branch alongside data without a duplicate order edge", (is) => {
    expect(deriveEdges([{
      ...step("gap_fill", ["enough", "research"]),
      prompt: "{{steps.enough.output}}",
      when: { step: "enough", is },
    }])).toEqual([
      { source: "enough", target: "gap_fill", kind: "data", port: undefined },
      { source: "enough", target: "gap_fill", kind: "branch", port: String(is), label: String(is) },
      { source: "research", target: "gap_fill", kind: "order" },
    ]);
    expect(deriveEdges([{ ...step("guarded", ["enough"]), when: { step: "enough", is } }])).toEqual([
      { source: "enough", target: "guarded", kind: "branch", port: String(is), label: String(is) },
    ]);
  });

  it("ignores non-output templates and derives order-only dependencies", () => {
    expect(deriveEdges([{
      ...step("verify", ["research"]),
      prompt: "{{inputs.topic}} steps.score.output {{steps.score.outputs}} {{steps.score.output.extra}}",
    }])).toEqual([{ source: "research", target: "verify", kind: "order" }]);
    expect(deriveEdges([])).toEqual([]);
    expect(deriveEdges([step("independent")])).toEqual([]);
  });
});

describe("edgeSentence", () => {
  it.each<[StudioEdge, string]>([
    [{ source: "score", target: "brief", kind: "data" }, "brief reads steps.score.output"],
    [{ source: "score", target: "brief", kind: "data", port: "sources" }, "brief reads steps.score.outputs.sources"],
    [{ source: "enough", target: "gap_fill", kind: "branch", port: "false", label: "false" }, "gap_fill runs when enough is false"],
    [{ source: "enough", target: "brief", kind: "branch", port: "true", label: "true" }, "brief runs when enough is true"],
    [{ source: "research", target: "verify", kind: "order" }, "verify runs after research"],
  ])("describes %j", (edge, sentence) => {
    expect(edgeSentence(edge)).toBe(sentence);
  });
});

describe("uniqueStepId", () => {
  it("appends -copy, then bumps a numeric suffix", () => {
    const steps = [step("gather"), step("gather-copy")];
    expect(uniqueStepId(steps, "gather")).toBe("gather-copy2");
    expect(uniqueStepId([step("x")], "x")).toBe("x-copy");
  });
});

describe("downstreamOf", () => {
  it("collects transitive dependents (the cycle guard for new edges)", () => {
    const dag = [step("a"), step("b", ["a"]), step("c", ["b"]), step("side")];
    expect([...downstreamOf(dag, "a")].sort()).toEqual(["b", "c"]);
    expect(downstreamOf(dag, "side").size).toBe(0);
  });
});

describe("upstreamOf", () => {
  it("collects transitive ancestors only (what a prompt can actually read)", () => {
    const dag = [step("a"), step("b", ["a"]), step("c", ["b"]), step("side")];
    expect([...upstreamOf(dag, "c")].sort()).toEqual(["a", "b"]);
    expect(upstreamOf(dag, "a").size).toBe(0);
    expect(upstreamOf(dag, "side").size).toBe(0);
  });
});
