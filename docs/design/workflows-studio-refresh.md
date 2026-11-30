# Workflows Studio refresh — spec v1

Status: approved by Josh, 2026-11-30.
Preview: designSystem artifact `a-1796081387335-9101e4` v2.
New DS component: `FlowNode` + `FlowPort`, designSystem card `ds-tlz`.

**What the approval covers.** Sections 1–9 are the approved spec text. Josh's approval names
sections 10 (Engine / API gaps) and 11 (Card split) by title only; their bodies below are an
unapproved draft, derived from what sections 5–7 and 9 require. Each of those two sections
carries its own caveat. Check them against the preview (or get them approved) before a card
relies on them.

Every UI card for the Workflows Studio refresh is built from sections 1–9 of this file. If a
card needs a change to them, update this spec first and get it approved; don't let the card
drift from it.

## 1. Summary

The refresh stays inside the Workflows view. It adds no new rail surfaces.

- Under the `PanelHeader` sits a `Tabs` strip with **Studio**, **Runs** (count) and **Gallery**.
- **Studio** puts the builder and the live run on one canvas, with a **Build / Run** segmented switch.

## 2. Layout

- `StagePanel` + `PanelHeader`. Header actions: **Import**, **New workflow**.
- Studio toolbar, in order:
  - recipe name + version (mono)
  - Build / Run `Tabs variant="segmented"`
  - run status `Badge`
  - **List view**
  - **Export**
  - **Save**
  - **Run** (`Button` primary)
- Columns: palette 200px / canvas / inspector 300px.
- Container queries:
  - under 1100px, the inspector moves below the canvas;
  - under 720px, everything is one column.
- Legend under the canvas: data edge, order-only edge, branch label, text port, json port.

## 3. Nodes

Nodes are built on the DS `FlowNode` (`@protolabsai/ui/data`). Each has a kind tag:

| Tag | Step kind | Header | Meta line |
| --- | --- | --- | --- |
| **AI** | subagent | default | subagent name + `when …` |
| **PY** | code | `bg-subtle` header, mono title | `python · execute_code` |
| **IF** | condition | stronger tag border | the expression, in mono |

- Human gates show a gate mark in the node header.
- Each declared output gets an output port on the right: `text` = hollow circle, `json` = filled diamond.
- A condition node has `true` / `false` ports.
- Every node has one input anchor on the left.
- Palette entries **Subagent**, **Code** and **Condition** are draggable, and they are buttons:
  Enter adds the step at the next free lane and selects it.

## 4. Edges

| Edge | Source in the recipe | Drawn as | Starts from |
| --- | --- | --- | --- |
| **Data** | a `{{steps.id.output}}` / `{{steps.id.outputs.name}}` ref | solid, `--pl-color-fg-muted`, read-only | the named port |
| **Order-only** | `depends_on` with no ref | dashed `5 4`, `--pl-color-fg-subtle` | the node header |
| **Branch** | `when` | solid, with a mono label chip | the `true` / `false` port |

- Dragging a connection writes `depends_on`, guarded against cycles by `downstreamOf`.
- Dropping on a `true` / `false` port writes `when`.
- A screen-reader **Connections** list states each edge in words.

## 5. Run mode

Run mode uses the same canvas. The layout is read-only, and the view polls `GET /runs/{id}`.

Status styles:

| Status | Style |
| --- | --- |
| queued | default |
| running | info border + elapsed time + pulsing dot |
| done | success border at 55% mix + footer `done · 41.2s` |
| failed | error border; the inspector opens it |
| gated | warning border; the inspector opens the gate |
| cancelled | default |
| skipped | dashed border, `--pl-color-bg` fill, muted title, footer `skipped`. Never error styling. The inspector says "Skipped: the branch was not taken. This is not a failure." |

- Edges into a skipped step go dotted / subtle. Edges into a running or gated step go `--pl-color-accent`.
- The inspector shows:
  - status `Badge` and time;
  - "runs when";
  - the prompt / code / expression, with `{{…}}` highlighted in `--pl-color-accent-fg`;
  - per-output blocks for done steps;
  - the gate (**Approve** / **Edit** / **Reject**, with background resume).
- **Rerun this step** appears on done, failed and cancelled steps. It reruns that step and
  everything downstream, and keeps upstream results.
- **List view** is a table of steps, edges and status.

## 6. Step library

- **Save to library** stores the step's kind, subagent, prompt / code, outputs and gate.
  It does not store the id, edges or `when`.
- The palette gains a **Step library** section, with hints.
- Dropping a library step adds a copy with a `uniqueStepId`.

## 7. Export, Import and Gallery

- **Export** opens in the inspector: a YAML / JSON switch, a `CodeBlock`, **Copy** and **Download**.
- **Import** takes a file or a paste. `/validate` errors show inline. A name clash asks for confirmation.
- **Gallery** shows `Card`s with name, description, step count, kind badges, **Open in Studio** and
  **Duplicate**. Bundled recipes come first. Duplicating a bundled recipe makes an editable copy.

## 8. Tokens, accessibility and clean-up

- Tokens only. Retire `workflows.css`.
- Fix the audit findings:
  - the `.pl-input` / `.pl-dropselect` / `.pl-checkbox` overrides at `workflows.css:670–681`;
  - the raw buttons in `WorkflowBuilder.tsx` at lines 287 / 440 / 468;
  - `margin-left: 18px` at `workflows.css:336` → `--pl-space-4`.
- Contrast notes as in the preview.
- Keyboard and screen readers:
  - nodes are native buttons with `aria-pressed` and the label
    `"<id>, <kind> step[, human gate][, <status>]"`;
  - the inspector is `aria-live="polite"`;
  - the focus ring is `--pl-color-focus`.
- Reduced motion stops the pulse.

## 9. New DS component

`FlowNode` + `FlowPort`, built by designSystem on card `ds-tlz`. Studio nodes (§3) and ports
render on it from `@protolabsai/ui/data`.

## 10. Engine / API gaps

> **Draft — not approved text.** The approved spec gives this section's title only. The body
> below was derived from sections 5–7 and 9; check it against preview
> `a-1796081387335-9101e4` v2 before carding from it.

What the sections above need from the engine and the API, per the preview:

- §5 rerun of a single step plus its downstream steps, keeping upstream results.
- §5 gate actions (Approve / Edit / Reject) that resume the run in the background.
- §6 storage for the step library.
- §7 recipe export, `/validate` for imports, and duplicating a bundled recipe into an editable copy.

## 11. Card split

> **Draft — not approved text.** The approved spec gives this section's title only. The body
> below was derived from sections 1–10; check it against preview
> `a-1796081387335-9101e4` v2 before carding from it.

Work is carded from this spec. Each card cites the sections it implements:

- the DS `FlowNode` + `FlowPort` component (§9, designSystem `ds-tlz`);
- the engine / API gaps (§10);
- the Studio shell and layout (§1–§2);
- nodes and edges in build mode (§3–§4);
- run mode and the inspector (§5);
- the step library (§6);
- Export, Import and Gallery (§7);
- tokens, `workflows.css` retirement, audit fixes and accessibility (§8).
