- **Two flaky Python tests no longer fail unrelated PRs.** The missing-state proof's
  child process now publishes its "ready" file atomically, so the parent never reads
  it half written. The Preview self-check reload test now uses its own advancing clock,
  because the Windows Python 3.12 clock ticks only every ~15.6 ms and could stamp an
  old reload and a newer write the same. Tests only.
