# Swarms view

Designed with the design system agent and approved 2026-12-28. The behavior
behind it is in [ADR 0137](/adr/0137-swarm-coordination#recovery).

## What the view answers

1. **Is it done, and what did I get?** A finished run opens on its files or
   answer. The verdict sits below. The plan is closed under **How it was done**.
2. **What is happening?** A running run opens on its plan as steps. Each worker
   has a dot, a name and one sentence. Waiting is said in words, with no arrows.
   Org Chart owns the graph.
3. **What do I do now?** A stopped run opens on one message. It says what was
   tried, what is safe and what the run needs, with one primary action.

## Rules

- No button repeats the same work with the same input. **Try again** appears
  only for failures that can clear on their own.
- A stopped run keeps its finished files readable and downloadable, marked as
  not reviewed.
- Selecting a worker opens a side panel that starts with the change box. In a
  narrow view the panel replaces the page. The view measures its own width.
- A website or app opens running, never as source. Updating the text around it
  must not reload it. It reloads when the run changes state, for example when
  the review finishes.
- Code is highlighted with the code viewer's themes. It shows as plain text first.
- One primary action on a finished run: save it in a project. After that the message says where it went,
  with **Open the preview** and **Undo**. Reading and editing code belongs to the Code pane.
- Versions are switched above the result. File names never show the version's folder.
- Files from an existing project are marked **new** or **changed**.
- Refreshing never discards text, focus, scroll position or open sections.
- Model output is escaped. Links between the run's own files open here. Web links open in a new tab. Nothing else is live.
- Use worker titles. Show IDs only for support, under **Copy run ID**.
- Runs owned by a board card are read-only once delivered.

- One title and one status sentence. The request, technical facts and
  unreviewed files are each one click away.
- Repairs are normal progress, so they show in the row and raise no alert.
- Stopping a run and overruling the reviewer take a second press.

- Swarms are for any work that splits into parts, not only building. Copy and examples show
  writing, comparing and exploring as well, and say plainly what workers can't do.

- Test results sit under the verdict in one line: how many passed, what newly failed or why it was not tested. The output is
  one click away. A finished project change always says if it was not tested.

## Words

| Data | In the view |
| --- | --- |
| assignment | part of the plan, done by a worker |
| dispatch, budget | attempt, attempts allowed |
| steer | **Send change** |
| replace | **Edit instructions** |
| `blocked` | needs you |
| `done` | ready |

## Design system gaps

The view stands in for these with layout CSS on design tokens: a steps list, a
non-modal side panel, a hollow status dot, a styled select, a safe Markdown renderer for pages
without a build step, and popover behavior in the plugin kit.
