# ADR 0137 — Coordinate one deliverable across background workers

- Status: Accepted
- Date: 2026-12-28
- Implementation: The optional, bundled Swarms plugin. The pilot below ran on an earlier prototype.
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

### Recovery

A swarm repairs itself while it still has something different to try. It
stops when it needs a person. No control repeats the same work with the same
input. Rejected output goes back to its worker, then to the lead, which can
rewrite or split the assignment. A rejected review is redone once. Transport
failures can be retried unchanged because their cause can clear. External work
is never repeated without confirmation. All repairs share the run's budget.
See [automatic repair](/reference/swarms#automatic-repair).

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

### Handing work to a project

A swarm builds something in parallel. The [Engineer workspace](./0112-console-code-pane.md) refines it in
a real project. They stay separate and meet in two places, through what the workspace already has:

- **In:** the operator or agent names project files. The run copies them once. Workers still have no project tools
  and no access to the project.
- **Out:** one explicit save writes the accepted files through the project fence, the per-file edit locks
  and the per-turn undo journal. A save from the console gets its own journal entry, so there is no second
  undo. A file that changed since the copy stops the save. Only the operator can choose to replace it.

Alternatives use the same plan. One worker makes each complete version, and saving them from a chat loads
the workspace's variations. Rejected: workers that edit the project directly, which would mix concurrent
unreviewed edits with the operator's own, and a second editor, diff or variation picker in the Swarms view.

### Testing a result

A swarm that starts from a project runs that project's own tests on a temporary copy before the review. The host
runs one command that the operator approved for the project. Workers get no shell. New failures return to the parts that
own the affected files, twice at most, then the run stops for the operator. The same command on an unchanged copy decides which failures are new.

This runs model-written code as the server's user. The copy leaves out secrets, the environment is cleaned and every
process it starts is stopped, but it is not a sandbox. `filesystem.allow_run` remains the switch that turns it off.
Rejected: a Git worktree, which misses uncommitted work and installed packages and writes to the operator's repository,
and giving workers a shell, which would let each of them run anything at any time.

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
   catch-up for targeted questions. Name the one permitted recipient in the plan. Require
   idempotent delivery, revision checks and no model calls while idle. Add
   artifact references, then permission-aware ACP and A2A execution. Reconcile
   external handles after a crash before permitting a retry. Evaluate reusable
   skills on verified outcomes before considering any training data collection.

## Consequences

An exchange between workers costs latency and potentially one extra call per participant.
Bound the group, the payload and the budget. A silent group can still succeed.
An independent check may disagree. The final reviewer must resolve or surface
that conflict. The board's verifier retains final authority on a managed task.

The [SmolSwarm study](https://huggingface.co/blog/smolswarm) motivates the
comparison. Its math benchmarks do not establish gains for Sonnet or for
document and software tasks.

## Pilot record

The first pilot covered steps 1 and 2. It grouped concurrent workers by
role. The [current run filter](/guides/swarms#trace-one-swarm) splits
assignments by ID. The Project Board adapter uses independent drafts by default.

On 2026-12-28, two Sonnet workers received different bus reservation counts.
The reviewer produced the correct total of 25 free seats in both runs.

| Same explicit plan | Model calls | Recorded tokens | Observed seconds |
| --- | ---: | ---: | ---: |
| Independent drafts and review | 3 | 2,161 | 5.0 |
| Drafts, peer checks and review | 5 | 4,613 | 10.2 |

This single comparison used the same inputs and models. Token budgets were
unmatched and timing included one-second polling. It demonstrates that the
exchange works and costs extra on a simple task.

## Follow-up experiment

**Step 3 remains open.** We matched generated-token ceilings. We still
need to match total budgets including inputs and measure automatic
planning on representative tasks.

On 2026-12-28 we ran 76 synthetic Sonnet 4.6 trials after correcting the
solo template. Solo and team drafts used the same worker role, dispatch,
string contract and single corrective retry for invalid replies. The prompt
asks for decimal digits in a JSON string. The run recorded 325 calls with
complete usage. Each trial split 3,600 generated tokens across the maximum
number of calls, including corrections. Every case supplied its plan.

The table covers two repeats of seven cases with a concurrency limit of
two and no transfer rule. The scorer compared the final validated string
to the expected number. Rejections, malformed answers and wrong numbers
counted as misses. Costs include misses.

| Strategy | Exact answers | Calls | Input / output tokens | Mean seconds | Reported USD per exact answer |
| --- | ---: | ---: | ---: | ---: | ---: |
| Solo | 2/14 | 25 | 14,445 / 1,699 | 3.20 | 0.034410 |
| Independent drafts and review | 14/14 | 51 | 28,073 / 2,364 | 3.99 | 0.008548 |
| Prerequisites and review | 6/14 | 54 | 30,739 / 3,829 | 7.31 | 0.024942 |
| Peer checks and review | 13/14 | 88 | 58,321 / 9,923 | 9.35 | 0.025032 |

Three solo trials still failed validation. Seven prerequisite trials
stopped at review. All independent and peer-check trials completed. Peer
checks cost about 2.9 times as much per exact answer as independent drafts.
The solo prompt asked directly for a total. Teams also requested subtotals
and used a reviewer. The small sample measures that whole procedure.
It cannot establish a general reasoning advantage or predict coding quality.

For the four-part sum all three team strategies scored 6/6 combined at each
width. One, two and four slots averaged 10.64, 6.40 and 7.77 seconds. Two
groups ran concurrently, so load can affect timing. The transfer rule and
its control both scored 5/8. No skill or training corpus was installed.

The [evaluation instructions](https://github.com/protoLabsAI/protoAgent/blob/8f5723fab106a0b733887bb575af3dbd6883284a/evals/README.md#compare-swarm-strategies)
link the original and corrected trial rows. The original comparison had a
corrected solo arm but no automatic retries. Its aggregate scores were
2/14 solo, 14/14 independent, 6/14 with prerequisites and 11/14 with peer
checks. Changes in prompts and per-call limits prevent attributing the
difference to retries alone.

## Implementation boundaries and rollout

**Keep independent drafts as the default.** Peer checks remain opt-in.
[Artifact versions](/reference/swarms#local-artifacts) require an explicit
save. The board owns task retries and verification. There is no second
chat queue, separate activity ledger or automatic publication.

The plugin itself and two extensions are on by default, as the operator decided on 2026-12-29. [Targeted questions](/reference/swarms#targeted-questions)
let the lead plan one bounded question between two workers. [Named delegates](/reference/swarms#delegate-permissions-and-recovery)
let it hand a part to an agent the operator has connected, on standalone work only. A remote peer controls its own permissions.
An external call whose outcome is unknown is still never repeated without the operator's confirmation.
Neither was measured here.
