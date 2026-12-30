# Start and steer a swarm

Use a swarm to split one request across workers and steer them as they work. It suits
writing, comparing options, exploring ideas, analysing material you supply, planning and building.
You need a running protoAgent instance with background execution
enabled and a
[connected chat model](/guides/model-connections). If you're starting from
source, [build the console and start the server](/tutorials/first-agent#_1-install-and-start)
first.

## Start a swarm

1. Choose **Swarms** in the left rail. It's on by default. If it isn't there, turn it on in
   **Settings → Plugins → Installed**. To turn it off for an instance you manage through YAML, add `swarms` to
   `plugins.disabled` in [your configuration](/tutorials/first-agent#find-your-configuration)
   and restart that instance.
2. If a Project Manager owns this work, [use one board task](#use-one-board-task).
   For standalone work, open **Swarms → New swarm**. Enter a goal that names the outputs and how
   they fit together. Try the following example.

   > Make a welcome pack for a hiking club. Have one worker write a short
   > greeting in welcome.md and another write a packing list in kit.md.
   > Once both are ready, have a third worker write README.md with a link
   > to each file. Use only these three files.

3. Open **Options** to choose models, how many workers run at the same time,
   and **Attempts allowed**. A plan with three parts uses five attempts if
   everything succeeds the first time. Leave **Let workers check each other's
   findings** off for this pack.
4. Choose **Start**. The plan appears as steps, with one row for each
   worker that says what it is doing. The index waits for the greeting and
   the packing list. Select a row to read its instructions and history.

The lead creates the plan from your goal. The assignments and IDs can vary.
To reproduce this exact plan, use the [API example](/reference/swarms#create-a-run).
When the run shows **Ready**, the files open first. Choose
**Download all files**, unzip the pack and check that both links in
`README.md` open the intended files. A prose-only run shows the reviewed
answer, and its download contains `answer.md`.

By default, workers use the information you supply and their prerequisite results. They
can search the web and read pages when the work depends on facts you did not supply, and they link their
sources. They see only the project files you choose, and cannot run code or publish a pull request.
The swarm itself can [run your project's tests](#run-the-project-s-tests).
Web searches use your [search provider](/reference/configuration#web). To keep workers offline, disable
`web_search` and `fetch_url` for the agent.
Review generated files before using them.

## Put a result in a project

A finished swarm's files stay in the swarm until you save them.

1. Choose **Save in a project**.
2. Pick **New project** to make a folder and add it as a project your agent can work in. Or pick
   **Existing project** and a folder inside it.
3. Choose **Save the files**. **Open the preview** runs a website or app beside the swarm, in the
   [Engineer workspace](/guides/engineer-workspace), where you can click what you want changed.

**Undo** takes the files out again and puts back what they replaced. A new project's empty folder stays.
If a file in the project changed in the meantime, nothing is written until you confirm that you want
to replace it.

The Preview needs the [Code pane](/reference/configuration#filesystem) and the **Agent browser** plugin.
Without them you can still save, and **Open the code** uses your editor.

In a chat, ask the agent to put the swarm's files in a project. That save belongs to the chat turn, so
you undo it there.

## Change an existing project

1. Choose **New swarm** and say what should change.
2. In **Start from**, choose the project. Then choose the files the workers should change or match, up
   to 96,000 characters. Search by folder and use **Choose these** to add several at once.
3. Start the swarm. The workers get a copy, so you can keep working in the project.
4. When it is ready, each file is marked **new** or **changed**. Choose **Save in** and the project's name.

Files that look like secrets, and Git's own files, are never offered or sent. For work that has to run
your code or its tests, see [Delegate coding work](/guides/coding-agents).

## Run the project's tests

When you start from a project, tick **Run the project's tests before the review**. The swarm suggests a
command such as `npm test`, and you can change it. Your yes covers that command in that project, so
later swarms use it too. In a chat, the agent asks you the first time.

When every part is done, the swarm copies the project to a temporary folder, adds its files and runs the
command there. Your project isn't touched. If a test that passed before now fails, the workers who own the
affected files get the output and fix them, up to two times. Then the reviewer sees the result.

- Tests that already failed are not counted against the swarm.
- If a worker changed a test, the result says which one.
- If the tests still fail, the swarm stops. Say what to change, let the workers update an outdated test, or
  accept the result as it is.
- **Not tested** means that the command couldn't run, or already failed without a list of tests.

::: warning
Tests run code that the workers wrote, as your user. The copy has no `.env` files, and the command gets no
agent credentials and has a time limit, but it can still reach your other files and the network. To
stop swarms from running anything, turn off [`filesystem.allow_run`](/reference/configuration#filesystem).
:::

## Choose between versions

Set **Versions** to 2, 3 or 4 to get several complete answers to the same request, each with its own
direction. Switch between them above the result, then choose **Use this version**.

Ask for versions in a chat ("give me three takes on this page") and the agent loads them all into the
project. You flip between them [above the message box](/guides/engineer-workspace#variations-and-compare)
and keep one. This needs the Code pane.

## Cross-check evidence

Let workers check each other when they have different information that could change
one another's answers. Leave it off for unrelated tasks. The exchange can
increase both time and token use.

1. Choose **New swarm**, open **Options**, turn on
   **Let workers check each other's findings** and try this goal.

   > Calculate the free seats on two buses. Give each bus its own independent
   > assignment. Red has 26 seats, 14 reservations and 3 cancellations. Blue
   > has 34 seats, 22 reservations and 2 unusable seats. Show the calculations
   > and give the combined total.

2. Start the run. Workers without prerequisites draft independently. Each can
   share a short finding with supporting evidence or pass. Workers that receive
   evidence get one more turn to check it against their own inputs.
3. Open **How it was done** and select each worker. Read **Finding it shared**
   and **What it checked**.
   Look for 15 seats on Red and 10 on Blue. Confirm the reviewer reports 25.
   The lead can block a run if a disagreement remains unresolved.

Choose **Run details** in the console to inspect attempts, durations, models and
recorded costs. If **Org Chart** is enabled, look for `swarm-planner`,
`swarm-worker`, `swarm-repair` and `swarm-reviewer` in its activity feed. Multiple workers
share the same role. The activity descriptions identify the assignment,
revision and attempt.

## Use one board task

You need a [Project Manager](/guides/build-with-a-coding-agent) instance with Swarms on, and a
running Project Board loop with support for the `swarm` assignee. A configured delegate of that name takes precedence.

1. Ask the PM to create one **task**, assign it to `swarm`, and mark it ready.
   For example, ask for the welcome pack above, with acceptance criteria that
   both links work and the packing list includes water. Keep project
   dependencies on the card. Use a coder for tasks that require a shell.
2. When the board claims the card, open **Swarms**. In **Runs**,
   choose the entry marked with the board card. You can steer individual
   assignments during execution. The card uses one board slot.
3. Look for the run ID and revision and full file contents in the card's delivery. Match the ID
   in **Swarms**, inspect the answer or ZIP, and approve or reject on the
   board. A rejection sends your feedback into a fresh run on the same card.

The swarm's **done** means the combined draft passed model review. The PM's
verification decides when the task is complete. Each delivered run stays
read-only. If execution fails, fix the problem and requeue the card on the
board. After an interruption, the board can dispatch a fresh attempt.

## Change the plan

Open `kit.md` and choose **Change this file**. Enter
“Include a warm hat for the summit” and choose **Send change**. The packing
list and any part that depends on it run again. The greeting stays. After
review, download the revised pack and check for the warm hat in `kit.md`. A
previous download still contains the old files.

| What you want to do | Control |
| --- | --- |
| Give one worker a follow-up | Select the worker and use **Send change**. |
| Change its inputs, files or full instructions | Select the worker and choose **Edit instructions**. |
| Give a new file to another worker | Choose **Add a part**. If the index must link to the file, edit the index too. |
| Drop a part | Select the worker and choose **Remove from the plan**. Another part must not be waiting for it. |
| Stop the whole run | Choose **More → Stop swarm**. Use **Start a new one from this** to begin again with the same goal. |

You can also ask in a regular chat to start a swarm. The agent is woken in that
chat when the swarm finishes or needs a decision, reads the result and tells you.
It can also change a swarm for you. The **Swarms** view keeps the full results.
Incognito chats and subagents cannot use these tools because runs persist.

To run a swarm on a schedule, ask for it: "Every Monday at 8, start a swarm that
compares last week's sales reports." The result comes back to the same chat.

A finished website or app opens running in the view. Choose **Full view** to give
it the whole panel and **Source** to read its code. It runs separately from the
console, so anything you type into it is cleared when you leave. Download the
files to keep using it.

## When a swarm stops

A swarm repairs rejected work before it stops. The worker gets its own reply
back with the exact problem. If the correction also fails, the lead changes
the instructions or splits the part into smaller ones. If the reviewer
rejects the result, the named workers redo it once with the reviewer's notes.
Each repair uses attempts from the same limit.

The run stops when it needs something from you. For a board task, use the
[card's recovery flow](#use-one-board-task). Otherwise the message at the top
of the run says what happened and offers the next step.

| Message | What to do |
| --- | --- |
| **… needs your direction** | Read what was already tried. Say what to do differently and choose **Send and continue**. |
| **The reviewer sent … back** | Say what should change, or choose **Accept it as it is** to keep the result with the reviewer's notes. |
| **… couldn't finish** | The model or connection failed. Choose **Try again** once it is available. |
| **This swarm ran out of attempts** | Choose **Allow more and continue**. Finished parts stay. |
| **The lead couldn't make a plan** | Change the goal, or ask for a new plan. |

You can read and download finished files at any time under **Files so far**.
The reviewer has not accepted them yet.

Some other things to know:

- **Saving settings.** Work continues with the same budget. If the service
  shuts down or is full, Board returns the card to Ready.
- **Keeping results.** Download the ZIP within 30 days of the last activity.
  The coordinator removes inactive runs, including blocked runs and their files.
- **The server restarted.** Reopen the run in **Swarms**. Completed work is
  retained. Interrupted generation can be dispatched again and incur another
  charge.

The budget limits dispatches. Model providers may charge by token. Usage
includes planning and review when the provider reports them. A cancelled call
can still incur charges without a usage record.
See [Swarms API and limits](/reference/swarms) for exact limits, model routing
and how to supply your own plan. For a saved sequence you can run repeatedly,
see [Reusable workflows](/guides/workflows).

## Trace one swarm

In **Org Chart**, change **Fleet** to the run ID from **Swarms**. Lines
between assignments show prerequisites. A moving handoff from the coordinator
shows work in progress. Select a worker for its attempts, including interrupted
or superseded work. **Run details** opens Run Inspector for model calls and usage.
Switch back to **Fleet** to see other activity.

## Let one worker ask another

For a run without cross-checking, select the writer and choose **Edit
instructions → More options**. Choose the source under **May ask one question of**. Give the writer a reason to ask,
such as checking a subtotal that only the source knows. Save the change.
The writer can skip the question. If it asks, the exchange appears when you
select the writer. Other ready work continues in the meantime.

Use a prerequisite when the writer always needs the entire source result.
A question shares only a short message and reply.

## Keep a reviewed version

After acceptance choose **Save to Artifacts** for a versioned ZIP on this
instance. The assignment files stay inert. For a prose result the ZIP
contains `answer.md`. After a change, review the new result before saving
another version. Artifact storage and retention limits apply. You can
still use **Download all files** when Artifact is disabled.

## Bring in another agent

Any [agent you've connected](/guides/delegates) with ACP or A2A can do one part of a swarm. Name it in your
request:

> Ask reader to list the API routes in its repository. Then write a one-page guide
> to them in api.md.

Or choose it yourself: add or edit a part, open **More options** and pick the agent under **Who does it**.
It receives the goal, any project files you chose and the finished parts this one waits for.

To limit which agents swarms can use, list them in your instance configuration and restart.
An empty list turns this off.

```yaml
swarms:
  allowed_delegates: ["acp:reader"]
```

ACP uses a fresh session with a read-only permission ceiling. This relies on
the configured client honoring the ceiling. An A2A agent
such as `a2a:analyst` uses its own tools and permissions. Only connect one
you trust with that data and those actions. Cancellation prevents a late
answer from changing the result. It cannot undo external actions.
