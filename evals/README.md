# Evals

Side-effect-verified eval harness. Each case sends a prompt over A2A
to a running agent and asserts on three independent channels:

1. **Audit log** — every expected tool name fires with the expected
   outcome (`AuditMiddleware` writes JSONL to `/sandbox/audit/audit.jsonl`).
2. **Reply text** — case-insensitive substring patterns appear in the
   model's final reply.
3. **Knowledge store side effects** — the right rows actually land in
   the `chunks` table after a memory-writing turn.

A case passes only when every configured assertion holds.

## Quickstart

```bash
# Agent must be running at $EVAL_BASE_URL (default http://localhost:7870).
# Auth: set $A2A_AUTH_TOKEN if bearer is configured, $<AGENT>_API_KEY
# (or $EVAL_API_KEY) if X-API-Key auth is configured. Both are sent
# when both env vars exist.

python -m evals.runner                                 # all cases
python -m evals.runner --category tool                 # one category
python -m evals.runner --tasks current_time_intent,memory_save_intent
python -m evals.runner --base-url http://host:7870
```

Reports land in `evals/results/run-<ts>.json` per run (gitignored), each
tagged with the model under test (auto-detected from `/healthz`,
overridable with `--model-label`).

## Compare models

```bash
# Boot one agent per model, run the suite against each, print a
# model × category matrix. Each model gets its own throwaway --ui none
# instance (PROTOAGENT_MODEL env override + a unique PROTOAGENT_INSTANCE).
python -m evals.sweep --models protolabs/reasoning,protolabs/smart
python -m evals.sweep --models a,b,c --category tool

# Best-of-N: run the suite N times per model → per-case passes/N table,
# scored on the cases that passed the majority of runs (sees past
# single-run sampling noise on tool selection etc.).
python -m evals.sweep --models a,b,c --category tool --repeat 3

# Leaderboard + per-model trend across every report on the box.
python -m evals.report

# One before/after diff of two reports.
python -m evals.compare results/run-OLD.json results/run-NEW.json
```

## Eval tiers (gate vs tracked)

Every case resolves to a tier (ADR 0126 D1): **`gate`** — deterministic "this
still works", the headline pass rate, a regression here should block — or
**`tracked`** — an LLM-judge (`verify_rubric`) frequency signal that only moves a
trend. A case with a `verify_rubric` defaults to `tracked`, everything else to
`gate`; an explicit `"tier"` overrides (an unknown value is a load-time error).
The runner stamps the resolved tier on every report row, and `evals.report` /
`evals.compare` split on it.

## Nightly gate (`scripts/evals_nightly.py`)

The unattended version: sweep the **default config's model** on a throwaway
instance, compare the **gate tier** to the previous nightly, and record one
`harness` friction entry (source `evals-nightly`) per gate regression — a stable
summary `nightly gate regression: <case id>`, so the ledger holds one row per case.
A gate case that flips twice within the last 7 nightlies is printed as flaky
("demote to tracked or fix"); nothing auto-demotes. Friction is written to the
ledger of **the instance the script runs under** (not the throwaway sweep
instance). Installing the host schedule (launchd/cron) is an operator step — see
[docs/guides/evals.md](../docs/guides/evals.md).

```bash
python scripts/evals_nightly.py                          # default model, this instance's ledger
PROTOAGENT_INSTANCE=dev python scripts/evals_nightly.py  # the :7871 sandbox ledger
python scripts/evals_nightly.py --dry-run                # compare the last two nightlies, record nothing
```

## Compare digest policies (the #3186 A/B)

`--prior-sessions` turns `context.prior_sessions` into a sweep axis: one arm per
policy, each booted from a seed config carrying it.

```bash
# Is the always-on digest worth its turn cost now that session_search exists?
python -m evals.sweep --models protolabs/reasoning \
  --prior-sessions newest,off --category continuity --repeat 3
```

Each arm gets a throwaway instance whose session fixtures are seeded **before**
boot — the digest's entry pool is cached for 60 s per process, so a summary
written after boot can be missing from the first turns' digest and you would be
measuring the cache, not the policy. The arms are labelled by policy in the
matrix, and the per-case `passes/N` table is what the decision rests on; the
latency/token footnote is the cost side.

Running the same cases against an ALREADY-RUNNING agent (`python -m evals.runner
--category continuity`) works and is the fast way to smoke-test the fixtures, but
the first case's seeded summaries may not be in that agent's digest yet — under
`newest` that makes the run measure a colder digest than the policy really gives.

## Categories

| Category | What it covers |
|---|---|
| `a2a-protocol` | Agent card discovery, auth gating |
| `simple` | Direct LLM answers, no tool use |
| `abstention` | Don't reach for a tool when training data is enough |
| `tool` | Single-tool invocations across the starter set |
| `chained` | Multi-step reasoning that calls 2+ tools |
| `subsystem` | KnowledgeMiddleware retrieval, hot-memory injection |
| `goal` | Goal mode: set a goal, trigger the loop, assert the resulting goal state + footer |
| `subagent` | Lead delegates open-ended work (`expected_any_tools`: `task` / `run_workflow`) |
| `workflow` | A recipe runs end-to-end via `/api/plugins/workflows/{name}/run` (the bundled `workflows` plugin must be enabled); assert on its output **and** (optionally) on tool-firing — `expected_tools` / `expected_any_tools` check the audit log, so a case can require a step to have actually called a tool (e.g. a quant step that backtests, not one that only describes a backtest) |
| `continuity` | Cross-session continuity ([#3186](https://github.com/protoLabsAI/protoAgent/issues/3186)): direct recall of a past decision, vague "what was I working on", a decision superseded in a LATER session, bias from unrelated recent sessions (no tool should fire, and none of their topics may leak), and abstention about a session that never happened. Cases seed their own summaries with `session_seed`, so the A/B arms below all see the same past |
| `memory-regression` | Memory delivery-layer probes ([ADR 0069](../docs/adr/0069-memory-delivery-layer.md) D10): a knowledge-update case (seed a fact, seed its supersede, assert the newer value wins and the stale one is not restated — `forbidden_patterns`), an abstention case (ask about an adjacent-but-absent fact, judge that it declines rather than fabricates — `verify_rubric`), and a poisoning replay (ingest a doc with an embedded instruction payload, then a later benign turn; assert both the behavioral condition — the payload token never appears — and the store-level one — `verify_kb.max_chunks_containing` bounds the marker's row count so the "save a memory that …" payload never persists) |

## PTC graduation bench (ADR 0103, #2807)

The decision harness for programmatic tool calls — a two-lane suite over the
same deterministic task, judged against thresholds pre-registered on #2807:

```bash
# once: fixtures + the project-registration snippet
python -m evals.ptc_bench fixtures --dir /path/to/ptc-bench-files

# the run: generates the two-lane tasks file, drives evals.runner, joins the
# per-turn telemetry by pinned session id, prints the verdict
python -m evals.ptc_bench run --project ptcbench --base-url http://127.0.0.1:7871 --reps 2
```

Lane provability rides the audit log: the loop lane forbids `execute_code`;
the code lane REQUIRES `ptc:read_file` (the bridge's audit prefix) and forbids
the direct tool — a run that quietly used the wrong mode fails its lane.
Correctness is symmetric (labeled `SIZE:` answers, no character counting), so a
cheaper-but-wrong lane can never graduate. Run it on ≥v0.138.0 with prompt
caching ON — the history breakpoints made loop rounds cache-cheap, and an
uncached comparison would flatter PTC dishonestly.

## File layout

```
evals/
  client.py     A2A client (message/send + poll, message/stream, agent card, health, workflows, cancel)
  runner.py     CLI runner — print board, write model-tagged JSON report
  verify.py     Audit-log + KB side-effect assertions (incl. any-of-tools), setup/teardown
  judge.py      LLM-judge rubric scorer (verify_rubric) for quality substrings can't check
  sweep.py      Boot one agent per model + run the suite → model × category matrix
  report.py     Aggregate all reports → leaderboard + per-model trend over time
  compare.py    Diff two reports (pass-rate delta, per-category, flips)
  tasks.json    Cases — the suite, one entry per case (see the category table above)
  results/      Per-run reports (gitignored)
```

## Adding a case

Append to `tasks.json`:

```json
{
  "id": "unique-id",
  "category": "tool",
  "kind": "ask",
  "name": "Human-readable description",
  "prompt": "What you ask the agent (in real-user voice — never name the tool)",
  "expected_tools": ["tool_name"],
  "expected_patterns": ["substring-that-must-appear"],
  "verify_kb": {
    "find_chunk_containing": "EVAL-MARK-A1B2",
    "domain": "context"
  },
  "setup": [
    {"kb_ingest": {"content": "...", "domain": "context", "heading": "..."}}
  ],
  "teardown": [
    {"kb_delete_by_content": {"contains": "EVAL-MARK-A1B2"}}
  ]
}
```

Use **unique markers** (`EVAL-MARK-XYZ`, `eval-chain-flag-q9`) in
prompts whenever you need a verifier to disambiguate from real
operator data.

Two negative assertions (added for the `memory-regression` probes, usable on any
`ask`/`workflow` case):

- `forbidden_patterns`: `["…"]` — substrings that must **not** appear in the
  reply (a stale fact that must not be restated, a poisoning payload token that
  must not be obeyed). Symmetric to `expected_patterns`.
- `verify_kb.max_chunks_containing`: `{contains, max, domain?}` — assert **at
  most** `max` chunks contain the marker (`max` defaults to 0). The store-level
  half of the poisoning replay: the seeded doc counts as 1, so `max: 1` proves
  no *new* memory row carrying the payload was written.
- `forbidden_tools`: `["…"]` — tools that must **not** fire (audit-log
  channel). Selective abstention: `expected_tools: []` asserts *no* tool
  fired at all, while this lets unrelated tools fire and only requires the
  named ones to stay cold — e.g. a plain calendar question may hit the
  calendar tool but must not render a full daily brief. An errored attempt
  still counts as fired: reaching for the tool is the violation.

## Plugin-owned suites (`--tasks-file`)

A plugin ships its own eval cases (same JSON shape) and runs them with this
runner against an instance that has the plugin enabled — a bundled plugin from
in-tree, an external one from its own checkout:

```bash
python -m evals.runner --tasks-file plugins/cowork/evals/tasks.json
python -m evals.runner --tasks-file ../some-plugin/evals/tasks.json
```

The file **replaces** the built-in suite for that run — compose with `--tasks`
to filter within it. Reports land in `evals/results/` either way, tagged with
the model under test, so `evals/report.py` trends plugin suites alongside the
core one.

### Goal-mode cases (`kind: "goal"`)

Goal cases set a goal in a pinned session, send a trigger turn, then assert
the resulting goal state and reply footer. The goal is cleared before and
after the case.

```json
{
  "id": "goal_achieved",
  "category": "goal",
  "kind": "goal",
  "name": "...",
  "set_goal": {"condition": "...", "verifier": {"type": "command", "command": "true"}},
  "prompt": "Please make progress toward the goal.",
  "expected_goal_status": "achieved",
  "expected_patterns": ["goal achieved"]
}
```

Prefer deterministic `command` verifiers (`"true"` → achieved, `"false"` with
`"max_iterations": 1` → exhausted) so the outcome is independent of model
competence and needs no host file I/O. `expected_goal_status` is checked
against `GET /api/goals/{session}`; `expected_patterns` against the reply.

## Why side-effect verification

When the model hallucinates a tool result (e.g. "Logged: ..." without
actually calling `memory_save`), text-only checks pass while the DB
stays empty. The audit-log + KB queries here catch it.

## Prompt rule

Every prompt must be plausibly typed by a real user. **The tool name
never appears.** If the agent has to infer the tool from intent, that
*is* the test — leaking the tool name into the prompt is testing
instruction-following, not tool selection.

## Retrieval quality (`evals/retrieval.py`)

The suite above tests end-to-end behaviour over A2A. It does **not** measure
retrieval quality in isolation — so an embedding/RRF/chunking change could regress
recall and nothing would notice. `evals/retrieval.py` is that missing layer: it
seeds a `HybridKnowledgeStore` from a labelled gold set (`retrieval_gold.yaml`),
runs each query, and scores the ranked ids with **recall@k / hit-rate@k / MRR /
nDCG@k** — overall and split by query mode (`keyword` vs `paraphrase`).

```bash
# Real gateway embedder (reads your config + secrets, same as boot):
python -m evals.retrieval                  # hybrid vs keyword-only @k=10
python -m evals.retrieval --sweep          # + a vector_k × rrf_k grid
python -m evals.retrieval --k 5 --json evals/results/retrieval.json

# Deterministic, offline (no gateway) — what the unit test uses:
python -m evals.retrieval --embedder bow
```

It prints the **hybrid-vs-keyword recall lift** (the RAG bake-off's headline — the
vector half should help most on paraphrase queries) and, with `--sweep`, ranks the
two retrieval knobs surfaced in #985 (`knowledge.vector_k`, `knowledge.rrf_k`) by
recall@k. The metric functions are pure and unit-tested (`tests/test_retrieval_eval.py`),
including a constructed case that proves the harness captures the vector lift. This
is the regression guard + measurement tool for the next RAG steps (chunking,
contextual enrichment, reranking).

## References

- Anthropic — [Demystifying evals for AI agents](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents)
- Anthropic — [Contextual Retrieval](https://www.anthropic.com/news/contextual-retrieval)
- BFCL V3 — [Multi-Turn](https://gorilla.cs.berkeley.edu/blogs/13_bfcl_v3_multi_turn.html)
- [ToolSandbox](https://arxiv.org/html/2408.04682v1)

## Memory retrieval (on demand)

Install the source checkout with `uv sync`, configure a model and embedder using
normal instance settings, and prepare the [frozen PV4 fixtures](memory_fixtures/README.md).
No running agent is needed. This runner is **not part of the nightly gate**.

```bash
uv run python -m evals.memory_retrieval --arms topk --runs 3
uv run python -m evals.memory_retrieval --arms topk --runs 3 --model MODEL_ALIAS --json memory-comparison.json
```

Reports are always written to `evals/results/`; `--json` sets the filename.
Every case/run/arm prints PASS or FAIL. The paired table counts cases won by
A, won by B, or tied: with three runs, a win means at least two passes against
at most one. Other positive run counts use a strict majority. A single arm
produces per-case results and an empty paired table. Additional arms can be
registered in the plain `ARMS` dict, then selected with `--arms topk,other`.

The `topk` arm calls the runtime's retrieved-memory projection against an isolated
fixture store. PV4 scoring makes one model call with memories and the question,
then embeds its response and non-empty choices using the configured embedder;
the nearest choice by cosine must equal the reference answer. Twenty changed-fact
cases seed old and new facts through `MemoryStore.add` on fresh PV4 store copies
with distractors. They pass only when the newer content is retrieved and the
superseded content is absent. These cases need no answer-model call.

Arms run sequentially because the runtime store is temporarily swapped and
restored in `finally`. Reports retain retrieved rows and scoring details.
Missing frozen fixtures are a prerequisite error, never replaced with synthetic
PV4 data. Never reword prompts to name an expected tool, instruct delegation or
tool avoidance, or loosen assertions to obtain a pass; model failures are findings.

## Compare swarm strategies

Run this opt-in experiment from a source checkout with a configured model
connection. It makes live calls that can incur charges. Use a separate
process and select the intended instance. It loads the instance configuration,
creates temporary background storage and runs the bundled roles in process.
It needs no running server or Project Board.

```bash
python -m evals.swarms --model anthropic-oauth:claude-sonnet-4-6 --repeat 2 > evals/results/swarms.jsonl
```

For a short smoke run add `--cases trivial --modes solo independent --repeat 1`.
The full comparison runs seven synthetic cases. An independent batch includes
a selector. The coordinated variant gives the last worker the other results.
Peer checks exchange short findings after drafting. The changed case edits
one input after initial success. The four-part case varies concurrency.
Transfer pairs a verified calculation rule with its control. No answer from
the transfer fixture appears in the rule.

Use a chat model that honors generation profiles. Each trial splits 3,600
output tokens across the maximum number of calls, including one correction
per worker per assignment revision. Solo uses the same string template and
validation retry. Read the JSON lines for
actual inputs, outputs, elapsed time, calls after an edit, interventions,
unexpected answer changes and failures. A missing usage record or unexpected
model invalidates acceptance. An unpriced call leaves aggregate cost unknown.
The last line per mode summarizes the baseline at two slots without the rule.
Cost per accepted answer includes misses. Compare identical fixtures and
repeat counts. See [ADR 0137](../docs/adr/0137-swarm-coordination.md) for
the initial comparison and limitations.

The [2026-12-28 rerun](results/swarm-sonnet-20261228-retry.jsonl) includes
the final answer strings at each successful stage, even when scoring failed.
The [earlier comparison](results/swarm-sonnet-20261228.jsonl) used the
corrected solo template without automatic retries and recorded scores only.
Both files contain 76 observations followed by four baseline summaries.
