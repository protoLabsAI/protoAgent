import { afterEach, expect, it } from "vitest";

import type { DraftPick } from "./pickAttachments";
import { recordTurnPicks, resetTurnPicks, turnPick, turnPicks } from "./turnPicks";

const pick = (id: string, page?: string) => ({
  run: "r", project: "app", chip: { id },
  cursor: { handle: `h-${id}`, path: [0, 1], tag: "section", child: false, component: "", size: [1, 1], box: [0, 0, 1, 1], ...(page ? { page } : {}) },
}) as unknown as DraftPick;

afterEach(resetTurnPicks);

it("pairs by session and task id only, first pick first", () => {
  recordTurnPicks("s1", "task-1", [pick("a", "/"), pick("b")]);
  expect(turnPick("s1", "task-1")).toEqual({ key: "a", project: "app", handle: "h-a", path: [0, 1], tag: "section", page: "/" });
  expect(turnPicks("s1", "task-1").map((p) => p.key)).toEqual(["a", "b"]);
  expect(turnPick("s2", "task-1")).toBeNull();
  expect(turnPick("s1", null)).toBeNull();
  recordTurnPicks("s1", "task-2", []);   // a turn with no pick records nothing
  expect(turnPick("s1", "task-2")).toBeNull();
});

it("keeps a bounded number of turns, dropping the oldest", () => {
  for (let i = 0; i < 201; i += 1) recordTurnPicks("s", `t${i}`, [pick(`k${i}`)]);
  expect(turnPick("s", "t0")).toBeNull();
  expect(turnPick("s", "t200")?.key).toBe("k200");
});

it("an area pick's locator carries its rectangle, so a reveal brings the area into view", () => {
  const area = { ...pick("a", "/"), area: [.1, .1, .5, .3] } as DraftPick;
  recordTurnPicks("s1", "task-1", [area]);
  expect(turnPick("s1", "task-1")?.area).toEqual([.1, .1, .5, .3]);
});
