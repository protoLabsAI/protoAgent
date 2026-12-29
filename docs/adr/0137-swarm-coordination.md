# ADR 0137 — Coordinate one deliverable across background workers

- Status: Proposed
- Date: 2026-12-28
- Implementation: The pilot results below came from an unmerged local prototype. The coordinator and board adapter follow in separate reviews.
- Related decisions: [Background execution](./0050-background-subagents-reactive-notifications.md),
  [result delivery](./0070-background-results-push-resume.md),
  [plugin services](./0116-local-first-data-analyst-duckdb-and-vega-lite-charts.md)
  and [Work](./0129-work-consolidation.md).

## Context

A standalone request and a Project Board task both need one reviewed result.
Dispatching several agents already works. The missing decisions concern which
outputs count after an edit, what workers may share and who accepts the result.
A successful model call can still yield an invalid file or a rejected delivery.

## Decision proposed

Keep one coordinator behind `swarms.execute`, chat and the console. A board
card owns its place in the queue, recovery and final acceptance. A standalone
run owns its own checkpoint. Both use the same plan and revision rules. The
coordinator owns dependencies, evidence exchange, validity and integration.

| Concern | Owner and boundary |
| --- | --- |
| Worker execution | Share the background manager's capacity. A step in a parent run needs no independent chat notification, knowledge report or second Work entry. |
| Delegation history | Use the host role runner and delegation ledger. Group by run ID, identify phases and attempts, and count turn costs once. |
| Collaboration | The plan names the participants. Use bounded exchanges. Text and mentions inside a finding confer no authority to dispatch, edit the plan or run tools. |
| Inspection | Org Chart owns fleet topology and live handoffs. Run Inspector owns execution details. Work owns the entry point. Scope run-specific controls to the operator. |
| Output | Verify the current revision before release. Keep old downloads immutable. Migrate large outputs to versioned artifacts with the same access rules. |

### Lifecycle and final delivery

Settings reloads keep the same coordinator for the instance. A stop releases
parent calls with a retryable result. Board owns requeueing. A process restart
can consume another reservation for unfinished standalone generation.

Keep inactive runs for 30 days from the last update, including blocked work,
to bound storage of private submissions. Startup indexes closed receipts and
loads file contents on demand. Active checkpoints survive the sweep. Board
deliveries and separately saved artifacts follow their owners' retention rules.

Workers own file contents. The reviewer owns the final prose, including any
synthesis, and names assignments to revise on rejection. The host validates
the response contract and file constraints. There is no independent factual
check of the synthesis. Board sends the full files and prose to its verifier.
Standalone operators review the final answer before using it.

## Options considered

- Independent background tasks work well for separable requests. They leave
  invalidation and cross-checks to the caller.
- A room is useful for an operator-directed discussion. Its transcript includes
  chat history and its rounds hold the writer lock. A private execution should
  never copy that history into a worker prompt or hold the operator's chat open.
- A second board would duplicate scheduling, ownership and approval. Use one
  board card and return its delivery through the normal task lane.

## Rollout and exit criteria

1. **Establish a baseline.** The first Sonnet pilot exercised standalone and
   board delivery. Its ledger recorded workers but missed planning and review.
   Route all phases through the same ledger and share background capacity.
   Check cancellation, restart and one delivery per parent.
2. **Pilot peer checks.** Default to independent drafts. Opt in to one exchange
   among assignments with no prerequisites. Each can contribute one short
   finding with evidence or pass. Only recipients with evidence to check
   spend another dispatch. Hold dependent work until checks finish. An edit
   must invalidate affected checks and downstream results. Test silence,
   disagreement, cancellation, stale replies and budget exhaustion.
3. **Compare strategies.** Use identical fixtures and model versions for solo,
   independent batches, coordinated execution and peer checks. Match aggregate
   token budgets, include planning, communication, retries and selection, and
   measure actual elapsed time. Distinguish missing usage from zero. Include
   both shared and split evidence, seeded errors, a changed requirement, and
   tasks that need no collaboration. Score final correctness, unsupported
   changes, repeated work, intervention and cost per accepted answer. Keep
   checks opt-in until repeated trials demonstrate a benefit.
4. **Expand inspection.** Join the plan to ledger edges by structured attempt
   identity. Keep assignment dependencies separate from fleet capabilities.
   A run filter in Org Chart should isolate simultaneous runs and distinguish
   cancelled, superseded and failed attempts without duplicating the ledger.
5. **Expand only with measured need.** Reuse Rooms addressing and bounded
   catch-up for targeted questions. Require explicit recipient permissions,
   idempotent delivery, revision checks and no model calls while idle. Add
   artifact references, then permission-aware ACP and A2A execution. Reconcile
   external handles after a crash before permitting a retry. Evaluate reusable
   skills on verified outcomes before considering any training data collection.

## Consequences

An opt-in exchange costs latency and potentially one extra call per participant.
Bound the group, the payload and the budget. A silent group can still succeed.
An independent check may disagree. The final reviewer must resolve or surface
that conflict. The board's verifier retains final authority on a managed task.

The [SmolSwarm study](https://huggingface.co/blog/smolswarm) motivates the
comparison. Its math benchmarks do not establish gains for Sonnet or for
document and software tasks.

## Pilot record

The local implementation covers steps 1 and 2. The console opens the existing
Run Inspector and Org Chart sees each role. The chart still groups concurrent
workers by role. The current Project Board adapter uses the default with peer
checks off.

On 2026-12-28, two Sonnet workers received different bus reservation counts.
The reviewer produced the correct total of 25 free seats in both runs.

| Same explicit plan | Model calls | Recorded tokens | Observed seconds |
| --- | ---: | ---: | ---: |
| Independent drafts and review | 3 | 2,161 | 5.0 |
| Drafts, peer checks and review | 5 | 4,613 | 10.2 |

This single comparison used the same inputs and models. Token budgets were
unmatched and timing included one-second polling. It demonstrates that the
exchange works and costs extra on a simple task. Step 3 remains open.
