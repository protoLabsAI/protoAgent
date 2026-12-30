# Swarms API and limits

The bundled `swarms` plugin is on by default. For a
worked example, see [Start and steer a swarm](/guides/swarms).
The routes below use [operator authentication](/reference/operator-api).
Send request bodies as JSON.

## Plugin service

Resolve `swarms.execute` at call time on the same instance. A parent plugin
awaits one delivery and owns scheduling, cancellation, retries and acceptance.
Use a stable owner such as `project_board:bd-42`. Only one run per owner can
be active at a time.

```python
from graph import sdk


async def draft(task_id, goal):
    execute = sdk.service("swarms.execute")
    if execute is None:
        return {"ok": False, "error": "Enable Swarms on this instance."}
    return await execute(goal, owner=f"example:{task_id}", concurrency=2)
```

The service accepts the [create fields](#create-a-run) plus a required
`owner` of 1–200 characters and optional `review_instructions` for the final
reviewer only. These two fields are unavailable to HTTP and chat callers.
Success returns `ok: true`, `id`, `revision`, `summary` and `files` (a list of
paths), plus `file_contents` mapping each path to its full text. Download the ZIP by ID.
Call outside a background slot. Nested waits are refused to prevent deadlock.
Capacity refusals and service interruptions include `retryable: true`. Refusal or failure returns `ok: false`,
`error` and the run ID if one was allocated. Cancelling the caller stops
the workers and propagates cancellation.

While a parent call is active, the same run and change routes support
inspection and steering. A terminal result is immutable. The parent owns
recovery and the Work entry. Swarms saves only the final execution record
for a parent call. Standalone runs checkpoint each dispatch and can resume
on startup.

## Runs

| Method and path | Result |
| --- | --- |
| `POST /api/plugins/swarms/runs` | HTTP 202 and the initial run record. Save its `id`. |
| `GET /api/plugins/swarms/runs` | A `runs` array of summaries, most recently updated first. Each includes `done` and `total` assignment counts. |
| `GET /api/plugins/swarms/runs/{id}` | The run record, including `revision`, `state`, `used`, `budget`, `rows`, `events` and `summary`. |
| `POST /api/plugins/swarms/runs/{id}/change` | The revised record. Work can continue after the response. |
| `POST /api/plugins/swarms/runs/{id}/save` | Writes the accepted files to a project. See [Save to a project](#save-to-a-project). |
| `GET /api/plugins/swarms/projects` | The projects a swarm can use, and the suggested folder for new ones. |
| `GET /api/plugins/swarms/projects/files?project=app` | That project's text files with their sizes, up to 3,000, and the size `limit`. |
| `GET /api/plugins/swarms/runs/{id}/files` | A ZIP of accepted files, or `answer.md` for a prose-only run. Available in `done`. With `?unreviewed=true`, a stopped run returns the files it finished. |

The agent tools are `swarm_start`, `swarm_status`, `swarm_change` and `swarm_save`.
They work in regular chats and in scheduled, waiting and watch turns. Incognito
chats and subagents cannot use them. As with other tools, a connected agent that
may message this one can ask it to run a swarm. `swarm_status` returns a compact summary,
or one full file or answer when given `file`. Without a run ID it lists recent
swarms. Supply an explicit task list through the API.

A swarm started or changed from a chat wakes that chat when it finishes or
stops for a decision. A scheduled job's swarm wakes the chat that scheduled it.
Runs started in the Swarms view do not wake a chat.

### App preview

`GET /api/plugins/swarms/runs/{id}` returns `preview`, a base path under
`/plugins/swarms/` that serves the run's finished files for the current revision.
The path contains a key because a framed page cannot send a bearer token. Every
response is sandboxed without `allow-same-origin`, so an app cannot read the
console, its storage or its API. Browser storage is replaced by an in-memory
copy that lasts until the page closes, and service workers do nothing. Apps can
load public resources, as any website can.

## Create a run

A body containing only `goal` asks the lead to plan. To specify the work
yourself, send a nonempty `tasks` array. This example allows the first two
workers to run together. The third receives both results.

```json
{
  "goal": "Write a welcome pack for a hiking club with an index linking both documents.",
  "concurrency": 2,
  "budget": 10,
  "tasks": [
    {"id": "welcome", "prompt": "Welcome new members.", "files": ["welcome.md"]},
    {"id": "kit", "prompt": "List water and layers.", "files": ["kit.md"], "requires": ["water"]},
    {"id": "index", "prompt": "Link to both documents.", "needs": ["welcome", "kit"], "files": ["README.md"]}
  ]
}
```

| Field | Contract |
| --- | --- |
| `goal` | Required. 1–64,000 characters after trimming. |
| `lead_model` | Optional chat model for the `swarm-planner`, `swarm-repair` and `swarm-reviewer` roles. Defaults to the primary model. Role pins take precedence. |
| `worker_model` | Optional chat model override for the `swarm-worker` role. A configured role pin wins. With neither, workers use the auxiliary model or the primary model. |
| `concurrency` | 1–8 workers per run. Defaults to 3. |
| `peer_checks` | Boolean, off by default. Enables one bounded exchange among assignments without prerequisites. |
| `budget` | 3–64 dispatches. Defaults to 24. An explicit plan needs at least one dispatch per assignment plus one for review. |
| `tasks` | Up to 12 assignments. Omitted or empty enables automatic planning. |
| `project` | Optional name of a project the work belongs to. |
| `context` | Up to 200 files or folders in that project for the workers to read, at most 96,000 characters together. |
| `versions` | 1–4 complete alternatives. Defaults to 1. More than one needs `budget` of at least `versions + 2` and no peer checks. |

Use model IDs from `GET /api/config/models/available` under `options`.
Each model ID accepts up to 180 characters. Unknown request fields are rejected.
Explicit `acp:` overrides are rejected. Before sending sensitive material,
check the selected connections, role pin and [fallback models](/guides/model-fallback-chains).
The lead receives the goal and reviews the submissions together. Workers
receive their assignment, the goal and prerequisite results. A revision can
also include a previous draft and feedback.

### Project files

`context` is copied once, when the run starts. Later edits to the project don't reach the workers. A folder
means the text files in it. Generated folders, links and files that look like secrets are left out, and
naming one directly is an error. The run record lists the paths in `base`, never their contents.

The lead and the reviewer see every copied file. A worker sees the files it owns plus those in its `reads`,
or all of them when `reads` is empty. A worker that changes a file returns all of it, so the lead leaves
files over 24,000 characters alone. The app preview falls back to these files for anything the swarm
didn't write.

### Project tests

`tests` is the project's test command, one line of up to 500 characters. Leave it out to use the command
approved for the project, if there is one. Pass `""` for no tests. A command sent to this operator endpoint
counts as approval and is saved for the project. `swarm_start` asks the operator in the chat instead, and `"off"` skips tests.
Approved commands are kept in `test-commands.json` in the plugin's data folder. `GET /projects` lists each project's
`tests` as `{allowed, approved, command}`, where an unapproved `command` is a suggestion.

The run's state is `testing` while they run. This uses no attempts. `checks` holds one result per version, under `""` when
there is only one:

| Field | Meaning |
| --- | --- |
| `status` | `passed`, `failed` (new failures), `existing` (only failures from before), `unclear` (the command failed before too, and named no tests) or `skipped` (it couldn't run) |
| `failing`, `existing` | names of new failures, and the number of tests that failed before |
| `passed`, `seconds`, `note` | tests passed if the output says so, time taken, and the reason or a remark |
| `edited` | existing test files or settings that the swarm changed |
| `output` | the last 12,000 characters |

The command runs first with the swarm's files. Only if it fails does it run on an unchanged copy, to find which failures are new.
New failures are then repeated once, to rule out a test that fails only sometimes. When `context` is set, related test files
of up to 30,000 characters are added to it.

After two rounds of fixes, a run that still fails stops with `problem.kind` set to `tests`. `problem.tests` lists test
files that a `retry` can hand to the workers in its `tests` field. Set `swarms.test_timeout_s` for each run of the command (default
600, up to 7,200). One project is tested at a time. Copies leave out `.git` and `.env` files. Where the system can't make
instant copies, a project over 2 GB or 200,000 files is not tested. Board tasks don't use this, because the
board runs its own checks.

### Versions

With `versions` above 1 each assignment is one complete version. Its files sit in a folder named after its
ID, such as `bold/index.html` and `calm/index.html`, and every version has the same files. The reviewer
judges each on its own and says how they differ.

### Peer checks

Set `peer_checks` on the create request, plugin service or `swarm_start` tool.
The current Project Board adapter uses the default. For two or more independent
assignments, allow one extra dispatch for each of them. For example, two
independent assignments and one dependent need a budget of six, or seven
with automatic planning. The automatic planner conservatively allows room
for checks on every assignment.

An independent row can enter `waiting` after it finishes drafting. Once all
independent drafts exist, each participant can see other participants'
`draft.finding` values. These contain `claim` and `evidence` of up to 400
characters each. A missing finding is a pass. Peers receive no other
worker's draft, private chat transcript or tool permissions. They still
share the goal. Each recipient with evidence enters `checking` once and
returns its final result and a `check_note` of up to 400 characters. A
participant with no incoming evidence keeps its draft without another call.
Dependent assignments read the final results of their prerequisites.

Changing an independent assignment revokes its draft and the checks that
could use it. Other independent drafts remain available. Affected checks
and their dependents run again. The same dispatch budget covers all rounds.

### Assignment fields

- `id` is required and unique within the plan. Use a lowercase ASCII letter
  followed by up to 39 lowercase ASCII letters, digits, underscores or hyphens.
- `prompt` is required and accepts 1–6,000 characters after trimming.
- `needs` lists up to 11 prerequisite IDs. They must exist and cannot repeat or form
  cycles. A worker becomes eligible when all its prerequisites succeed.
- `files` lists up to eight paths. Omit it for a prose assignment. File
  outputs must match the assigned paths exactly, with nonempty text totaling
  at most 64,000 characters per assignment and 288,000 per run. Aim for
  under 24,000 per assignment. Smaller parts are faster and easier to correct.
- `reads` lists the project files this worker needs, from the run's `context`.
- `title` is an optional display name of up to 80 characters.
- `requires` lists up to 12 literal, case-sensitive strings of 1–6,000
  characters each after trimming. Each must occur
  in at least one submitted file, or in the worker summary for a prose
  assignment. One matching file is sufficient for each string.

Use relative paths of at most 180 characters with forward slashes. Start each
component with an ASCII letter, digit or underscore. Subsequent characters
can also include dots and hyphens. Avoid trailing dots, hidden files and
reserved device names. Paths must be unique ignoring case. A file cannot
also be a directory containing another output.

## Change a run

Send the current `revision` from the run record and an `action`. Revisions
start at 1. Use the returned revision for the next edit. For example, send
this to `POST /api/plugins/swarms/runs/{id}/change` for the plan above.

```json
{"revision": 1, "action": "steer", "target": "kit", "prompt": "Include a warm hat for the summit."}
```

| Action | Additional fields and behavior |
| --- | --- |
| `add` | `task` is a full assignment with a new ID. |
| `steer` | `target` identifies the assignment. `prompt` adds instructions. The combined prompt, including the operator update label, must fit in 6,000 characters. |
| `replace` | `target` and a complete `task` with that same ID replace the specification. |
| `remove` | `target` must have no remaining dependents. At least one assignment must remain. |
| `retry` | With `target`, rerun that assignment. Without it, retry failed planning, failed workers or the rejected `failed_assignments`. `prompt` adds your direction to each rerun assignment. It is required when the failure was in the content, because the same input would fail again. |
| `accept` | Keep a complete draft that the reviewer sent back. The run becomes `done` with `accepted_by` set to `operator`. |
| `extend` | `budget` raises the dispatch limit of a run that ran out, up to 64. The run continues and finished assignments stay. Failed external work still needs its own confirmed `retry`. Every other change also accepts `budget` to raise the limit along with it. |
| `review` | Review again with unchanged submissions on a blocked run with all assignments complete. |
| `cancel` | Stop an active or blocked run. Cancellation is terminal. A finished run refuses it and keeps its result. |

Steering, replacing or retrying a worker invalidates its result and all
downstream results. Unaffected work can finish across revisions. A superseded
attempt cannot overwrite its replacement. Every changed plan needs a fresh
review before download.

To verify the example, wait for the first run to reach `done` before sending
the edit. Poll `GET /api/plugins/swarms/runs/{id}` for revision 2. After a
successful review with no retries, `rows.kit.attempt` and `rows.index.attempt`
are both 2. `rows.welcome.attempt` stays at 1. Download the new ZIP and check
`kit.md` for the requested change. If the run is `blocked`, inspect `summary`
and the assignment errors before retrying.

## State, limits and errors

- A run can be `planning`, `running`, `testing`, `reviewing`, `blocked`, `done` or
  `cancelled`. Inspect `rows` by assignment ID for `spec`, `state`, `attempt`,
  `error` and `result`. A successful result has `summary` and `files`, a map
  from path to text. A run reaches `done` when the lead accepts the
  combined result in a static review, or when the operator uses `accept`.
  `accepted_by` is `operator` in the second case.
- A `blocked` run has a `problem` with `kind`, `parts` and `message`.
  `temporary` can clear on its own, so an unchanged `retry` is allowed.
  `direction` needs a `prompt`, an edit or `accept`. `attempts` needs `extend`.
  `planning` means there is no usable plan. `tests` means that the [project's tests](#project-tests) still fail
  after two rounds of fixes. It needs a `prompt` or `accept`.
- `GET /api/plugins/swarms/runs/{id}/files?unreviewed=true` returns the files
  finished so far on a run that the reviewer has not accepted.
- Worker and reviewer summaries allow 24,000 characters each.
- Each instance permits eight active swarms. Each model call uses a
  [shared background slot](/reference/plugin-sdk-api#sdk-run-background-step)
  (`BACKGROUND_MAX_CONCURRENCY`, default 3). Background execution must be enabled.
  Once it acquires a slot, a worker has seven minutes. The lead and the reviewer have four.
  `used` counts reserved dispatches, including retries and
  interrupted attempts. The budget does not cap tokens or spending.
- Standalone records persist in the instance's [plugin store](/reference/plugin-sdk-api#sdk-plugin-store).
  Saving settings keeps the coordinator running. Inactive records, including blocked
  runs and their files, expire after 30 days at startup or the next hourly sweep
  triggered by listing or starting work. Download anything you need to keep.
  After a restart, unfinished generation can consume another dispatch. Keep
  the run ID when investigating interrupted work.
- HTTP 404 indicates an unknown run on an enabled instance. HTTP 409 indicates
  a conflict such as a stale revision, exhausted budget, unavailable capacity
  or download before acceptance without `unreviewed=true`. Read `detail` and fetch the latest run
  before retrying a stale edit. HTTP 422 indicates invalid input, including
  an invalid dependency graph or conflicting file paths.

### Automatic repair

Every step below uses dispatches and runs only while the budget still covers
the remaining work and review.

1. A local worker with invalid output gets one corrective attempt with the
   validation error and its rejected reply. In a targeted exchange the
   draft, answer and revision each get their own.
2. If an independent draft fails its correction, the `swarm-repair` role
   rewrites the assignment once. It can split one assignment into as many as
   three, by file. New IDs add a numeric suffix, and dependents wait for all
   of them. An assignment with `requires` or `ask` is rewritten but not split.
3. A malformed plan or review gets one corrective attempt.
4. The first rejected review returns to the assignments it names, with the
   reviewer's notes. A second rejection stops the run.
5. A model call that fails, for example because the connection dropped, is repeated once.

Timeouts and a second model failure require an explicit retry. The host never
repeats external work automatically, so runs with delegates skip the review
redo. Runs owned by a parent repair themselves the same way and then return
one result.

## Inspection

Org Chart resolves the optional local service `swarms.topology(run_id)`
from its gated `GET /api/plugins/orgchart/swarms?run_id=…` route. Without
a matching ID it returns only the run IDs. Each reservation in `attempts`
joins the live or completed delegation on `task_id`. A reservation can
wait for capacity before a ledger edge exists. Its state describes submission
validity, which can differ from the transport outcome. Count usage once from
the run's turns. The topology omits prompts, results and conversation history.

## Targeted questions

The lead can let one worker ask another a single question when it needs a detail that the other decides.
You can set it yourself: put another assignment's ID in `ask`, in a plan, the view or `swarm_change`.
If the run is short of attempts, planned questions are left out.
The combined graph of `needs` and `ask` must be acyclic and have no repeated
edge. Choose either peer checks or targeted questions. Allow up to two extra
dispatches per permission, one answer and one revision by the asker.

A valid draft can include one `@recipient question` of up to 400 characters.
Only the designated recipient gets that message, after finishing its own work.
A question to anyone else is dropped and the draft stands. The private exchange uses Rooms addressing and catch-up bounds. A reply
of up to 400 characters goes only to the asker. An empty mailbox triggers
no calls. The draft task ID is the message ID. A checkpoint records the
current phase before sending, so recovery can repeat interrupted generation
without applying a reply twice. Editing either side invalidates the exchange
and dependent work. `swarm_status` reports the recipient. A chat replacement keeps
it unless the new task sets `ask`.

## Save to a project

`POST /api/plugins/swarms/runs/{id}/save` writes the accepted files of one revision, all or none.

| Field | Contract |
| --- | --- |
| `revision` | Required. The save is refused with 409 if the run has changed. |
| `project` | Required. An existing writable project, or the name of the new one. |
| `path` | Optional. Makes this new or empty folder and registers it as a read-write project. |
| `folder` | Optional folder inside the project. |
| `version` | Required when the run has several versions. The assignment ID. |
| `replace` | Replace files that changed since the swarm read them. Off by default. |

It returns `created`, `changed` and `unchanged` paths. A file may be replaced without `replace` only if it
still holds what the swarm started from, or what this swarm wrote. Otherwise the answer is 409 with the
paths in `detail.changed`, and nothing is written. Line endings don't count as a change.

Each save has its own entry in the undo journal. `saves` in the run record holds its `session` and `turn`
for [`POST /api/fs/undo`](/adr/0112-console-code-pane#turn-undo).

`swarm_save` does the same from a chat, as part of that turn's undo. It respects
`filesystem.write_requires_approval` and never replaces a file that changed: the agent has to merge it.
Several versions become variations of the turn, which needs `filesystem.code_pane`.

## Local artifacts

`POST /api/plugins/swarms/runs/{id}/artifact?revision=2` saves the accepted
revision with `artifact.save_file` and returns `id` and `version`. The run's
`artifacts` map keeps the receipt by revision. Concurrent saves share one
request. Repeating the request returns the stored receipt. Artifact retention
or manual removal can expire the underlying file. Saving a later revision
starts a new chain at version 1 if the previous artifact is gone. Add `?revision=2` to the
files route to reject a download if the run has since changed. Neither action
publishes externally.

## Delegate permissions and recovery

Every ACP and A2A agent set up in **Delegates** can take an assignment. The
lead uses one when the goal asks for that agent, or for something only it can do. You or
your agent can also set `delegate` on an assignment. The value includes the
connection type, for example `acp:reader` or `a2a:analyst`. Supply no URLs, paths,
credentials or permission overrides. `GET /api/plugins/swarms/projects` lists the usable
ones in `agents`. To narrow them, list names in `swarms.allowed_delegates` (default `["*"]`).
An empty list turns delegates off. A run owned by a board task cannot use them.
External runs exclude peer checks and targeted questions.

The external agent receives the goal, its assignment, any project files chosen for
it, feedback and prerequisite results.

The `delegates.assignment` service uses the existing adapter and ledger.
It disables managed Git, requests a fresh read-only ACP session, and records
A2A task and message handles in the reservation. Set `swarms.delegate_timeout_s`
above zero and up to 3,600 seconds (default 240). After a timeout with a known
handle, **Try again** spends a reservation collecting the existing result without
sending a second prompt. If that collection fails, the next **Try again** asks you to
confirm a resend. Explicit edits still require confirmation. After interruption, only a
read of a known peer task is automatic. Missing handles and unconfirmed
outcomes require operator attention. Inspect the prior invocation and any
side effects before repeating it. Include the last `task_id` of each
affected external assignment in the change's `confirm_attempts` array.
If confirmation is missing or stale, HTTP 409 returns `detail.attempts`
with the affected targets, task IDs and any known peer IDs. Verify those
outcomes before resubmitting the same revision with exactly those task IDs. To abandon external work, cancel
the run and check any remaining peer activity separately.
