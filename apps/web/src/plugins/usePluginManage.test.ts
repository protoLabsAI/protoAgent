import { expect, it } from "vitest";

import { updateToast } from "./usePluginManage";

it("says when an update brought new code but no new version", () => {
  const res = { reloaded: true, restart_recommended: false };
  expect(updateToast("Atlas", { ...res, version: "0.2.7", previous_version: "0.2.7" }).message).toBe(
    "Atlas has the newest code. Its version is still v0.2.7 (hot-reloaded).",
  );
  expect(updateToast("Terminal", { ...res, version: "0.11.2", previous_version: "0.11.0" }).message).toBe("Terminal to v0.11.2 (hot-reloaded).");
});
