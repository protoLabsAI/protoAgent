# Starter tools

The tools `tools/lg_tools.py::get_all_tools()` binds — what an agent can do **before you
install a single plugin**. Most of them are conditional: they appear only when their backing
store or config flag is present, which is why two instances of the same build legitimately
show different tool lists.

- **What ships, and what turns each one on** → [At a glance](#at-a-glance)
- **A tool you expected isn't there** → [Why a tool isn't bound](#missing)
- **The exact shape of one tool** → the [reference sections](#general) below

## Find a tool group

| Need | Detailed signatures |
| --- | --- |
| Search, fetch, calculate, or read time | [General](#general) |
| Ask the user or render structured output | [Asking the operator](#asking-the-operator), [Rendering](#rendering) |
| Teach or update a reusable procedure | [Skills and curation](#skills-curation) |
| Save, recall, inspect, or forget information | [Memory and knowledge](#memory-knowledge) |
| Schedule, track, or continue work | [Scheduling](#scheduling), [Tasks](#tasks), [Goals and watches](#goals-watches) |
| Register a project or inspect configuration | [Introspection and onboarding](#introspection-onboarding) |
| Find tools supplied by integrations | [Plugin tools](#plugin-tools), [Progressive disclosure](#progressive-disclosure) |

## Where the agent's tools come from

`get_all_tools()` is one of five sources. The final toolset is assembled in
`graph/agent.py`, in this order:

| Source | Example tools | Bound when |
|---|---|---|
| **Core** — this page | `web_search`, `memory_search`, `schedule_task` | per-tool gates [below](#at-a-glance) |
| **Plugins** (`register_tool`) | `read_note`, `docs_search`, `delegate_to`, `github_get_pr` | the plugin is enabled — see [Plugin tools](#plugin-tools) |
| **Subagent delegation** | `task`, `task_batch` | subagents are included in the build ([Subagents](/guides/subagents)) |
| **Filesystem fence** | `read_file`, `edit_file`, `run_command` | [`filesystem`](/reference/configuration#filesystem) — **on by default**, fenced to `workspace` |
| **MCP servers** | `<server>__<tool>` | [`mcp.enabled`](/guides/mcp), or a plugin's managed server |

Two things then happen to the **whole** assembled set, not just the core part:

- `tools.disabled` / `tools.hidden` drop named tools — including plugin, MCP, delegation and
  filesystem ones (`tools.disabled: [run_command]` really does remove shell access).
- If [deferred disclosure](#search_tools) is on, everything outside a small base set is hidden
  from the model's per-call schema list until it searches for it. The tools are still bound
  and callable; only the model's *view* is trimmed.

## At a glance {#at-a-glance}

41 tools in twelve groups. Each group's heading says what makes it appear.

### General — always bound

| Tool | What it does |
|---|---|
| [`current_time(timezone="UTC")`](#current_time) | Wall-clock time in an IANA timezone. |
| [`calculator(expression)`](#calculator) | Arithmetic over an AST — never `eval()`. |
| [`web_search(query, max_results=5)`](#web_search) | DuckDuckGo text search. No API key. |
| [`fetch_url(url, max_chars=8000)`](#fetch_url) | Fetch a URL, return cleaned plain text. |

### Asking the operator — always bound, **lead agent only**

Both pause the turn via a LangGraph `interrupt()` (A2A `input-required`) and resume with the
answer. Hard-denied to subagents; auto-answered on autonomous turns so nothing deadlocks.

| Tool | What it does |
|---|---|
| [`ask_human(question)`](#ask_human) | One free-text question. |
| [`request_user_input(title, steps, description="")`](#request_user_input) | A Back/Next form wizard — text, number, boolean, choice cards. |

### Rendering — always bound

| Tool | What it does |
|---|---|
| [`show_component(component, props, title="")`](#show_component) | Render a `table` / `keyvalue` / `timeline` widget inline in chat instead of a markdown blob. |
| [`set_theme(preset="", mode="", overrides=None, reset=False)`](#set_theme) | Change this agent's console theme: a built-in preset, custom colors, or both. |

### Skills & curation — always bound

| Tool | What it does |
|---|---|
| [`load_skill(name)`](#load_skill) | Expand one `<available_skills>` entry into its full procedure. |
| [`list_skills()`](#list_skills) | Every indexed skill — name · source · confidence · description. |
| [`save_skill(name, description, body, tools=None, provenance_reason="", source_session_id="")`](#save_skill) | Create a new skill. Additive-only: refuses to overwrite. |
| [`recent_activity(limit=30, window_hours=168)`](#recent_activity) | Read-only digest of recent turns + a telemetry rollup. |

`list_skills` / `save_skill` / `recent_activity` are defined in `tools/self_edit_tools.py`
(`_build_curation_tools`); `load_skill` stays in `tools/lg_tools.py`.

### Memory & knowledge — bound when a `KnowledgeStore` exists

Built by default; drop the whole group with `middleware.knowledge: false`. See
[`knowledge`](/reference/configuration#knowledge).

| Tool | What it does |
|---|---|
| [`memory_save(content, kind="fact", subject=None, heading=None, delivery="retrieved", expires_in_days=None)`](#memory_save) | Save a durable memory. |
| [`knowledge_ingest(source, collection="general", title=None)`](#knowledge_ingest) | Fetch + extract + chunk a URL or file — the only path to a YouTube transcript or a PDF. |
| [`knowledge_search(query, k=5, collection=None)`](#knowledge_search) | Search reference documents by collection. |
| [`memory_search(query, k=5, kind=None, delivery=None, include_superseded=False)`](#memory_search) | Search memory only. |
| [`session_search(query, limit=5, surface="")`](#session_search) | Search prior session transcripts by content and return expandable session ids. |
| [`recall_session(session_id, entry=None, offset=0)`](#recall_session) | Expand one `<prior_sessions>` line into that session's full summary; page through a long entry with `offset`. |
| [`memory_list(kind=None, delivery=None, review_state=None, limit=10)`](#memory_list) | List recent memories, ending with per-kind counts. |
| [`memory_forget(memory_id, reason="")`](#memory_forget) | Hard-delete one memory by ID. |

### Scheduling — bound when a scheduler backend exists

Built by default; drop with `middleware.scheduler: false` (or `SCHEDULER_DISABLED=1`). See
[Schedule future work](/guides/scheduler). Defined in `tools/scheduler_tools.py`
(`_build_scheduler_tools`).

| Tool | What it does |
|---|---|
| [`schedule_task(prompt, when, job_id=None, timezone=None, ttl=None, max_fires=None)`](#schedule_task) | Persist a future turn — cron expression or ISO datetime. |
| [`list_schedules()`](#list_schedules) | This agent's jobs (never another agent's). |
| [`cancel_schedule(job_id)`](#cancel_schedule) | Cancel one job by id. |
| [`wait(seconds, then, summary)`](#wait) | End the turn now, resume in `seconds` with `then` as the instruction; `summary` tells the user what happened and what's next. **Lead agent only.** |

### Tasks — bound when a `TaskStore` exists

Built by default. The agent's persistent planning board; tasks appear as jobs in **Work**.
Defined in `tools/scheduler_tools.py` (`_build_task_tools`).

| Tool | What it does |
|---|---|
| [`task_create(title, description="", priority=2, issue_type="task", links=None, job_key="")`](#task_create) | Open an issue. `priority` 0 (highest)–3; type `task\|bug\|feature\|chore\|epic`. |
| [`task_list(include_closed=False)`](#task_list) | List the board. |
| [`task_update(issue_id, status="", title="", description="", priority=-1, issue_type="", links=None, ask="")`](#task_update) | Change fields; `status` is `open\|in_progress\|blocked\|waiting\|deferred\|closed`. `waiting` requires an `ask` unless already set; `links` replaces linked work. |
| [`task_close(issue_id, reason="")`](#task_close) | Close as done or won't-do. |

### Directives — always bound, **lead agent only**

The chat's ledger of the operator's standing instructions and approvals
([ADR 0127](/adr/0127-compaction-fidelity) D6). Not on any subagent allowlist, and never
deferred. Defined in `tools/directive_tools.py`; the store is `graph/directives.py`.

| Tool | What it does |
|---|---|
| [`record_directive(quote, conditions="", scope="")`](#record_directive) | Record the operator's exact words as a standing directive for this chat. |
| [`list_directives(include_closed=False)`](#list_directives) | This chat's directives. |
| [`fulfil_directive(directive_id, reason)`](#fulfil_directive) | Close one as done. |
| [`revoke_directive(directive_id, reason)`](#revoke_directive) | Close one the operator withdrew. |

### Inbox — bound when an `InboxStore` exists

Built by default (absent only if the store fails to open).

| Tool | What it does |
|---|---|
| [`check_inbox(priority_floor="next", limit=10)`](#check_inbox) | Pull pending inbound messages posted to `POST /api/inbox` and mark them delivered. |
| [`reply_to_dm(id, text)`](#reply_to_dm) | Answer a direct message another session sent with `protoagent dm`; the sender reads it with `--wait` / `--check`. |

### Goals — `goal.enabled` **and** at least one registered verifier

`goal.enabled` defaults to **true**, and the three goal tools also need a registered
verifier. Core ships one, `fleet:member_health` (described under Watches below), so they bind on a stock install;
plugins add more. See [Goal mode](/guides/goal-mode) and
[ADR 0028](/adr/0028-plugin-goal-verifiers). Defined in `tools/goal_tools.py`.

| Tool | What it does |
|---|---|
| [`list_verifiers()`](#list_verifiers) | Every verifier registered here. Bound if goals **or** watches are on. |
| [`set_goal(condition, check, check_args=None, max_iterations=None)`](#set_goal) | Set this session's standing goal, ground-truthed by a plugin verifier. |
| [`update_goal_plan(plan)`](#update_goal_plan) | Carry a running plan across goal iterations. |
| [`abandon_goal(reason)`](#abandon_goal) | Declare the goal unachievable and stop the loop. |

### Watches — `watches.enabled` **and** at least one registered verifier

An independent axis from goals — a watch is verifier-only and moved by an external process.
Defaults to **true**, same verifier requirement. The built-in `fleet:member_health` check
needs no plugin: `check_args={"member": "<id or name>", "state": "down"}` is met when that
fleet member is in the requested state (`healthy`, `down` or `wedged`, or a list; default
`down`). It reads the hub supervisor's health records, running the supervisor's own sweep first
when none ran in the last 15 seconds; a member with no record is not met. See [Watches](/guides/watches) and
[ADR 0067](/adr/0067-standalone-watch-primitive). Defined in `tools/scheduler_tools.py`
(`_build_watch_tools`).

| Tool | What it does |
|---|---|
| [`create_watch(condition, check, …)`](#create_watch) | Poll a condition on a cadence; optionally run a follow-up prompt when it trips. |
| [`list_watches()`](#list_watches) | Every watch — id · status · condition · verifier. |
| [`update_watch(watch_id, …)`](#update_watch) | Adjust a live watch without losing its observation history. |
| [`clear_watch(watch_id)`](#clear_watch) | Remove one watch. |

### Introspection & onboarding — config-gated

| Tool | What it does | Bound when |
|---|---|---|
| [`show_config(section="", offset=0, limit=0)`](#show_config) | Read the agent's own effective, merged config, secrets masked. | a config is available (always, in the server) |
| [`onboard_project(repo, name=None, write=None)`](#onboard_project) | Clone a repo from any git host into the onboarding root and register it as a managed project. | `onboarding.enabled` (default **on**; refuses until `root` + `allow` are set) |
| [`register_local_project(path, name=None, write=None)`](#register_local_project) | Register a directory already on disk as a managed project — under the onboarding root directly, outside it only on the operator's approval card. | `onboarding.enabled` (default **on**; refuses until `root` is set) |

### Opt-in singles

| Tool | What it does | Bound when |
|---|---|---|
| [`edit_soul(section, content, mode="replace", reason="", source_session_id="")`](#edit_soul) | Rewrite one section of the agent's own `SOUL.md`. | legacy lead opt-in, or bounded auto self-improvement |
| [`update_skill(name, description, body, reason, tools=None, source_session_id="")`](#update_skill) | Replace an editable skill and archive its outgoing version. | lead opt-in `skills.self_edit_enabled: true` (default **off**), or auto self-improvement; private/layered store only |
| [`delete_skill(name, reason, source_session_id="")`](#delete_skill) | Delete an editable skill and archive its outgoing version. | lead opt-in `skills.self_edit_enabled: true` (default **off**), or auto self-improvement; private/layered store only |
| [`set_config(updates)`](#set_config) | Change the agent's own **operational** config — models, routing, plugin settings. Lead agent only. | `tools.self_config_enabled: true` (default **off**) |
| [`search_tools(query="", limit=10)`](#search_tools) | Load deferred tools by capability. | `tools.deferred.enabled: true` (default **off**) |

The self-editing tools (`edit_soul`, `update_skill`, `delete_skill`, `set_config`) are
defined in `tools/self_edit_tools.py`.

## Why a tool isn't bound {#missing}

In rough order of how often each one bites:

1. **It's a plugin tool and the plugin is off.** `read_note`, `docs_search`, `delegate_to`,
   `github_*`, `run_workflow`, `show_artifact` are **not** core. Check
   `plugins.enabled` and the console's **Plugins ▸ Installed** panel, whose search matches
   *tool names* — the fastest way to answer "which plugin ships this?".
2. **Its backend isn't there.** No `KnowledgeStore` → no `memory_*`. No scheduler → no
   `schedule_task` *and* no [`wait`](#wait). See the group headings above for the exact flag.
3. **Goals/watches are on but no verifier is registered.** `goal.enabled: true` alone binds
   only `list_verifiers`; `set_goal` and `create_watch` need a registered verifier and are
   omitted when there is none. Core registers `fleet:member_health`, so this no longer
   happens on a stock install.
4. **It's on the denylist.** `tools.disabled` (off, still toggleable in the console) or
   `tools.hidden` (off *and* not offered in the UI at all). Both sweep the fully assembled
   set. See [`tools`](/reference/configuration#tools).
5. **The subagent's allowlist doesn't name it.** Subagents get an explicit list, not the full
   set — and `ask_human` / `request_user_input` are hard-denied even when a fork lists them
   ([Subagents](/guides/subagents)).
6. **Deferred disclosure is hiding it.** With `tools.deferred.enabled`, the tool is bound but
   its schema is withheld until [`search_tools`](#search_tools) surfaces it.

The console's **Settings ▸ Capabilities ▸ Tools** panel lists what this instance actually
ended up with, and `GET /api/tools` is the same view over HTTP.

## General

### `current_time` {#current_time}

```python
async def current_time(timezone: str = "UTC") -> str
```

Current wall-clock time in the given IANA timezone (e.g. `"UTC"`, `"America/New_York"`,
`"Asia/Tokyo"`).

```
2026-04-17T13:23:42.644606-04:00 (America/New_York)
Human: Friday, April 17 2026, 13:23:42 EDT
```

Unknown timezones return `"Error: unknown timezone 'Not/A_Zone'. …"` — never raises.

### `calculator`

```python
async def calculator(expression: str) -> str
```

Evaluates a numeric expression by walking an AST. **Does not call `eval()`.**

| Supported | Example |
|---|---|
| `+ - * /` | `1 + 2 * 3` |
| `//` floor div | `10 // 3` |
| `%` mod | `10 % 3` |
| `**` power | `2 ** 10` |
| Unary `-` | `-5 + 3` |
| Parens | `(1 + 2) * 3` |

Rejected with an error string: names (`__import__`, any identifier), calls (`abs(-5)`),
attribute access (`(1).__class__`) — anything that isn't pure arithmetic.

Success: `"2 ** 10 = 1024"`. Division by zero: `"Error: division by zero"`.

### `web_search` {#web_search}

```python
async def web_search(query: str, max_results: int = 5) -> str
```

DuckDuckGo text search via the `ddgs` package. No API key. `max_results` is clamped to 1–10.

```
3 result(s) for 'LangGraph tutorial':
1. LangGraph Introduction — https://langchain.com/langgraph
   LangGraph is a framework for building...
```

Network failures, rate limits and import errors come back as `"Error: …"` strings, so the
model can read them and degrade rather than losing the turn.

### `fetch_url` {#fetch_url}

```python
async def fetch_url(url: str, max_chars: int = 8000) -> str
```

Fetches a URL and returns cleaned plain text.

- Scheme must be `http://` or `https://` — `file://`, `javascript:`, `ftp://` are rejected.
- **SSRF guard is on by default**: with no allowlist configured, a host that resolves to a
  private / loopback / link-local / cloud-metadata / reserved address is refused. Setting
  `egress.allowed_hosts` flips it to deny-by-default — only listed hosts (wildcards allowed)
  pass, and the configured model gateway is auto-included. See
  [`egress`](/reference/configuration#egress).
- Response body capped at 2 MB before parsing; text truncated at `max_chars` with a
  `…[truncated]` marker.
- HTML: scripts, styles, nav, footer and noscript stripped; prefers `<main>` / `<article>`.
- Non-HTML (JSON, text, CSV) is decoded and returned as-is.

```
[200] https://example.com

Example Domain
This domain is for use in documentation examples...
```

User-Agent is `protoAgent/0.1 (+https://github.com/protoLabsAI/protoAgent)`.

## Asking the operator

### `ask_human` {#ask_human}

```python
def ask_human(question: str) -> str
```

Pause the turn, ask the operator one question, continue with their answer (HITL,
[ADR 0003](/adr/0003-reactive-agent-activity-thread)). Issues a LangGraph `interrupt()`, which
checkpoints the graph at the call site; A2A callers see the task move to `input-required`
carrying the question and resume it by sending a follow-up message with the same `taskId`.

**Lead agent only** — hard-denied to subagents (the interrupt is resumed by the lead turn's
runner, and a subagent's graph has no checkpointer to resume one).

On an **autonomous turn** (scheduler / inbox / webhook / background) nobody is watching, so
rather than parking the task forever the runtime auto-answers with a "no operator — proceed"
sentinel (bounded; it force-completes past the budget). Prefer proceeding with a stated
assumption there. Use this for a decision you genuinely must wait on — never for narration.

### `request_user_input` {#request_user_input}

```python
def request_user_input(title: str, steps: list[dict], description: str = "") -> str
```

Ask for **structured** input via a form dialog and continue with the submitted fields as a
JSON object. Same mechanics and same lead-only/auto-answer rules as `ask_human`.

`steps` is a list of form steps; more than one renders as a sequential **Back/Next wizard**
(step indicator, required fields gate Next/Submit) and the last step submits every step's
answers together. Each step is `{"schema": <JSON Schema draft-07 of that step's fields>,
"title"?: str, "description"?: str}` — at least one step with fields is required (an empty
`steps` is rejected).

Field types, per property in a step's `schema.properties`:

- **text / number / boolean** — `{"type": "string" | "number" | "integer" | "boolean"}`; add
  `"format": "textarea"` for multi-line.
- **single-choice cards** — `{"type": "string", "oneOf": [{"const": "pg", "title": "Postgres",
  "description": "Durable, multi-writer"}, …]}`. Each option is a selectable card with its
  label and description. A bare `"enum": [...]` renders as a plain dropdown instead.
- **multi-choice cards** — wrap the options in an array:
  `{"type": "array", "items": {"oneOf": [...]}}`; the value comes back as a list.

Mark fields required with the step schema's `"required": [...]`. For one free-text or yes/no
question, use `ask_human`.

## Rendering

### `show_component` {#show_component}

```python
def show_component(component: str, props: dict, title: str = "") -> str
```

Render structured data as a typed widget inline in the chat
([ADR 0051](/adr/0051-a2a-realtime-streaming-and-component-rendering)) instead of a markdown
blob. Data-only and safe — no code execution — and the console renders it through an
**extensible component registry** that plugins can add to.

| `component` | `props` |
|---|---|
| `table` | `{"columns": ["A","B"], "rows": [["a1","b1"], …]}` |
| `keyvalue` | `{"items": [{"label": "Credits", "value": "183k"}, …]}` |
| `timeline` | `{"steps": [{"label": "Buy hauler", "state": "done\|active\|todo", "detail": "…"}, …]}` |

`title` is an optional heading. An unknown `component` returns an error naming the valid ones.

The fourth registered type, `code-ref` (a pointer into a project file that opens the console's
code pane — [ADR 0112](/adr/0112-console-code-pane)), is not built here: it is emitted only by
the filesystem tool `show_code(project, path, line, end_line?, note?)`, which checks the fence,
the secret-like-name deny list and the line range first. `show_component` refuses it.
`show_code` is bound only while the code pane toolset is on (`filesystem.code_pane`, default
off).

Plugins can add kinds of their own (`registry.register_component`, validated by the plugin's own
schema — [ADR 0051](/adr/0051-a2a-realtime-streaming-and-component-rendering)); `show_component`
builds none of them. The artifact plugin's `artifact-ref` is one: every artifact create/revise
leaves a chip that opens the Artifact panel on that exact version.

Rule of thumb: a data **shape** (table / metrics / steps) → this tool; a generated **visual**
(chart, diagram, bespoke HTML/React/SVG) → an artifact, which renders generated code in a
separate sandboxed panel. A mermaid artifact about the code can also carry `links` — its nodes and
sequence messages then open the exact lines in the code pane (validated like `show_code`; see the
artifact plugin's `diagramming-code` skill).

### `set_theme` {#set_theme}

```python
def set_theme(preset: str = "", mode: str = "", overrides: dict | str | None = None, reset: bool = False) -> str
```

Change how the agent's own console looks ([ADR 0042](/adr/0042-fleet-supervisor-unified-console)). It writes
the same `theme.json` that Settings → Theme saves, and publishes `theme.changed` so an open
console repaints at once. Defined in `tools/theme_tools.py`.

- `preset`: a built-in theme family (`dracula`, `nord`, `synthwave`…; the list is
  `tools/theme_families.json`, matched to the design system's families by a console test).
  Stored by id; the console fills in the family's colors for the mode. Display names work
  (`"Rosé Pine"`).
- `mode`: `dark` or `light`. Switching mode on a preset keeps only the custom colors.
- `overrides`: `--pl-*` tokens → CSS values, layered over the preset or the default look.
  Without a preset they add to the current custom colors. Values that could close the
  declaration (`;`, braces, quotes, `url(`, comments) are refused and nothing is written.
- `reset`: back to the default look.
- No arguments: the current theme and the preset list.

Every write carries a `rev` stamp, a reset included. On reload the console keeps an unsaved
panel tweak over the saved theme ([#1762](https://github.com/protoLabsAI/protoAgent/issues/1762)),
but a `rev` that browser hasn't applied wins, so a theme the agent set while no console was
open still shows. The operator can undo any change from Settings → Theme.

## Skills & curation

`load_skill` is the runtime half of [progressive disclosure](/guides/skills); the curation tools
back the scheduled `/dream` (memory consolidation) and `/distill` (workflow → skill) passes
([ADR 0054](/adr/0054-dream-distill-curation-subagents)). They read `STATE` at call time and
self-gate, which is why they're unconditional here. The update/delete tools are separately
guarded by the unified self-improvement policy.

### `load_skill` {#load_skill}

```python
def load_skill(name: str) -> str
```

The `<available_skills>` block in the agent's context lists each skill as a name plus a
one-line summary ([ADR 0060](/adr/0060-skill-progressive-disclosure)); this returns that
skill's complete body. `name` must match a `<skill name="…">` exactly. An unknown name returns
the available names (capped at 40, then a pointer to `list_skills`) rather than an error.

### `list_skills` {#list_skills}

```python
def list_skills() -> str
```

Every skill in the index — `name [source · confidence] — description` — so a distill pass
extends instead of duplicating. Read-only.

### `save_skill` {#save_skill}

```python
def save_skill(name: str, description: str, body: str, tools: list[str] | None = None,
               provenance_reason: str = "", source_session_id: str = "") -> str
```

Create a new skill. **Additive-only**: it refuses if the name already exists and never
overwrites. Saved with `source=distilled` and curator-managed confidence, so a mistaken
capture decays and self-cleans rather than accumulating. `description` is required — it's how
the skill gets matched. A self-improvement pass can supply `provenance_reason`; the producing
session is recorded automatically.

### `update_skill` {#update_skill}

```python
def update_skill(name: str, description: str, body: str, reason: str,
                 tools: list[str] | None = None, source_session_id: str = "") -> str
```

Bound on the lead agent when the operator sets `skills.self_edit_enabled: true` (default off),
and in the self-improvement review when it and its skills facet are both `auto`. Either way,
never on a flat shared store. Replaces a user or learned skill, preserving user-facing metadata
and existing tool hints when none are supplied. Bundled/commons skills are read-only, and the
refusal tells the agent to ask the operator to change them. The outgoing file is copied unchanged under `skills/.history/<slug>/` before
the live artifact changes; a JSON sidecar records the mutation session and reason.

### `delete_skill` {#delete_skill}

```python
def delete_skill(name: str, reason: str, source_session_id: str = "") -> str
```

Uses the same gate and read-only rules as `update_skill`. The complete outgoing artifact is
archived before deletion, providing the rollback copy named in the tool result.

### `recent_activity` {#recent_activity}

```python
def recent_activity(limit: int = 30, window_hours: int = 168) -> str
```

Read-only digest of what the agent has actually **done**: the Activity feed (time · origin ·
trigger · text) plus a telemetry rollup (turns, tool calls, LLM calls, cost, success rate, by
model) over the window. `limit` is clamped to 1–200. Returns a "nothing to consolidate" line
when both sources are empty.

## Memory & knowledge

See [Memory & the knowledge store](/explanation/memory-and-knowledge) for the model behind
these, and [Ingestion](/guides/ingestion) for the pipeline `knowledge_ingest` drives.
The memory tools are defined in `tools/memory_tools.py` (`_build_memory_tools`) and bound by
`get_all_tools()` with the available stores. Memory uses core SQLite `memories`,
knowledge uses `chunks` collections, and session tools retrieve history.

### `memory_save` {#memory_save}

```python
async def memory_save(
    content: str,
    kind: str = "fact",
    subject: str | None = None,
    heading: str | None = None,
    delivery: str = "retrieved",
    expires_in_days: int | None = None,
) -> str
```

Save durable text you already have in the `memories` table: a preference, standing rule,
fact or decision worth recalling across sessions. Work status belongs on the board or issue.
There is no domain argument. `kind` is `profile`, `standing`, `fact` or `decision`;
`subject` identifies what the memory is about, and `heading` is an optional short label.

`delivery` controls when it enters the prompt: `always`, `retrieved` (default), or
`on_demand` (explicit `memory_search` only). With `knowledge.hot_write_confirm` enabled,
the tool refuses `delivery="always"` and tells the model to ask the operator.
`expires_in_days` accepts 1–3650; expired memories remain stored but leave delivery.

Agent writes have `provenance="agent"` and `review_state="pending"`. Their `source_session`
comes from injected graph state, never a model-supplied argument. Confirmation belongs to
the operator. A successful result reports the memory ID, kind, delivery and pending review.

### `knowledge_ingest` {#knowledge_ingest}

```python
async def knowledge_ingest(source: str, collection: str = "general", title: str | None = None) -> str
```

Fetch, extract, chunk and embed a URL or local file into a named knowledge collection in
`chunks`. Handles web articles, YouTube transcripts, PDFs and text documents, and — with a
configured gateway — audio, video and images via STT/vision. Use `memory_save` for facts
already in hand; use this tool for reference material.

This is the path that gets a transcript or decodes a file; `web_search` + `fetch_url`
won't. With a background manager ([ADR 0050](/adr/0050-background-subagents-reactive-notifications)),
network/media sources run as detached jobs and report completion to the originating
conversation; small local text files run inline. Without a manager, ingestion runs inline.
The compatibility guard still refuses `collection="hot"` before fetching when
`knowledge.hot_write_confirm` is enabled.

### `knowledge_search` {#knowledge_search}

```python
async def knowledge_search(query: str, k: int = 5, collection: str | None = None) -> str
```

Search ingested documents, returning passages cited by collection and source, with stored
date, namespace and trust metadata where available. `collection` restricts the search to
one bucket; omitted, all collections are eligible. `k` is clamped to 1–20. Returns
`"No matches."` when empty. Preferences and decisions belong to `memory_search`; prior
conversation activity belongs to `session_search`.

### `memory_search` {#memory_search}

```python
async def memory_search(
    query: str,
    k: int = 5,
    kind: str | None = None,
    delivery: str | None = None,
    include_superseded: bool = False,
) -> str
```

Search only durable memories in `memories`, using FTS5 and optional vector ranking.
`k` is clamped to 1–20. Optional `kind` and `delivery` filters narrow matches; explicit
search can reach `on_demand` rows. Results carry memory IDs and provenance metadata.
`include_superseded=True` includes replaced rows tagged `[superseded]`; rejected,
expired and invalidated rows remain excluded. Returns `"No matches."` when empty.

### `session_search` {#session_search}

```python
async def session_search(query: str, limit: int = 5, surface: str = "") -> str
```

Full-text search over persisted prior-session summaries and history when the relevant session id is
unknown. The disposable FTS5 index is synchronized lazily, so existing histories become
searchable without migration and session persistence never depends on index health. Results
are relevance-ranked, credential-redacted, capped at 20, exclude the active session, and
carry an excerpt plus id for expansion with `recall_session`.

`surface` optionally limits results to `chat`, `a2a/other`, `activity`, `palette`, or
`background`. Query text is converted to literal terms; raw FTS operators are never executed.

Matching is **stemmed** (FTS5 `porter`), so "audit log" finds a session about "audit logs"
and "rotation" finds one about "rotating" — recall doesn't depend on reproducing the stored
wording. Stemming handles inflections, not derivations: "retained" and "retention" have
different stems and do not match each other. There is no semantic/vector search over sessions,
so a query that shares no word stem with the stored text will miss — which is why the
automatic `<prior_sessions>` digest still earns its place where it is enabled
([ADR 0108 D9](/adr/0108-context-architecture-v2)): it tells the agent a session EXISTS
without requiring it to guess the wording first. It is not unconditional —
`context.prior_sessions: off` turns it off entirely, and goal-driven turns suppress it —
so on those turns this search is the ONLY way back to a past session, wording guess and all.

### `recall_session` {#recall_session}

```python
async def recall_session(
    session_id: str,
    entry: int | Literal["final"] | None = None,
    offset: int = 0,
) -> str
```

Expands one entry of the auto-injected `<prior_sessions>` digest into that session's full
persisted summary — messages and final output, reasoning-stripped, capped at ~6 000 chars
([ADR 0069](/adr/0069-memory-delivery-layer)). The digest itself carries only one attributed
line per prior session (id · timestamp · surface · topic · message count), so this is the
on-demand path to the content. The result also lists up to 20 recent history entries;
pass `entry=<id>` to expand one belonging to the session, capped at 6,000 characters, or
`entry="final"` for the session's final answer, capped at 12,500 characters.
Errors cleanly on an unknown or malformed id.

`offset` pages through an entry (or the final answer) longer than its cap — for example a
background subagent's long report, which the lead's notification only excerpts. It is a
character position in the entry's text *after* reasoning-stripping and redaction, so no page
shows anything the unpaged read hides. Every page repeats the `Session … · <kind> · entry=…`
header (not counted in the offset) and stays within the same cap. A cut-off page ends with
`… (truncated; showing chars A–B of M — continue with recall_session(session_id=…, entry=…, offset=B))`;
call again with that offset until a page has no truncation marker. A negative offset returns
an `Error:`; an offset at or past the end says the entry has `M` characters and nothing more.
`offset` is ignored without `entry`. Withheld sessions and entries from other sessions answer
the same "not found" whatever the offset.

### `memory_list` {#memory_list}

```python
async def memory_list(
    kind: str | None = None,
    delivery: str | None = None,
    review_state: str | None = None,
    limit: int = 10,
) -> str
```

List recent eligible memories, optionally filtered by kind, delivery or review state.
`limit` is clamped to 1–200. Each row includes its `#<id>` and lifecycle metadata;
`review_state="pending"` finds memories awaiting the operator's verdict. The final line
always reports stored counts per kind and a total, even when no rows match. These counts
cover the store, not just the filtered results. Use the operator inspector for rejected,
expired or superseded audit rows.

### `memory_forget` {#memory_forget}

```python
async def memory_forget(memory_id: int, reason: str = "") -> str
```

**Hard-delete exactly one memory** using the ID from `memory_list` or `memory_search`.
Use for stale, superseded or duplicate facts, ideally after saving the corrected version.
This removes the row permanently; supersession keeps a row for audit. There is no bulk
or wildcard form. An optional reason is included in the result. Knowledge chunk IDs
belong to a separate store and must not be passed here.

## Scheduling

### `schedule_task` {#schedule_task}

```python
async def schedule_task(
    prompt: str, when: str, job_id: str | None = None,
    timezone: str | None = None, ttl: str | None = None,
    max_fires: int | None = None,
) -> str
```

Persist a future turn. `when` accepts a five-field cron expression or an
ISO-8601 datetime. `timezone` is an IANA zone for cron; one-shots use their own
UTC offset. `job_id` is generated if omitted; retain the returned id to cancel.

Cron jobs default to `ttl="7d"`, even if `max_fires` is supplied. Set `ttl` to a
human duration (`24h`, `2w`) or ISO duration (`P7D`) to change the lifetime;
`max_fires` caps successful firings. The local backend checks expiry after a
successful fire, so TTL is not a hard stop at an exact timestamp. Neither applies
to one-shots.

One-shots created in chat resume that session. Cron jobs run in Activity and
report back to the originating chat. Write self-contained prompts for recurring
work. Returns `"Scheduled job <id> next at <iso>."`, a best-effort existing-job notice for
an identical active schedule, or `"Error: …"` for invalid input.

See [Schedule future work](/guides/scheduler) for console management, operator
API differences, and missed-fire recovery.

### `list_schedules` {#list_schedules}

```python
async def list_schedules() -> str
```

This agent's scheduled jobs — one per line with id, next fire, schedule and prompt preview.
Multi-agent isolation is real: each agent only sees jobs it created. `"No scheduled jobs."`
when empty. A row ending `(plugin-owned: <plugin_id>)` is a job that plugin registered: its
cadence is set in the plugin's config section, and `cancel_schedule` refuses it.

### `cancel_schedule` {#cancel_schedule}

```python
async def cancel_schedule(job_id: str) -> str
```

Cancel by id. Returns `"Canceled <id>."` or `"Error: no such job <id>."` Cross-agent
cancellation is blocked — `gina-personal` cannot cancel `gina-work`'s jobs even when they
share a sqlite path.

A plugin-owned id (`plugin:<plugin_id>:<job>`) is refused with an `"Error: …"` naming the
plugin, and nothing is canceled: the plugin re-creates the job whenever it registers, so
the cadence changes in that plugin's config section in Settings.

### `wait`

```python
async def wait(seconds: int, then: str, summary: str) -> str
```

Yield the turn and resume **later** instead of busy-polling a status tool
([ADR 0053](/adr/0053-wait-yield-and-resume)). Calling `wait` **ends the current turn** (via
`WaitYieldMiddleware`) and schedules a one-shot resume `seconds` from now; when it fires the
agent is re-invoked with `then` as its instruction, in the **same conversation thread**
(history intact). This is how you run long-horizon "do X, wait, do Y" work without burning the
recursion budget on a poll loop.

`then` is required and **self-contained** — it's the agent's only context on resume, so it
must name the work and the entities ("Dock NOVAHAUL-5 at X1-UC87-K93, sell the ore, accept the
next contract"). `seconds` is clamped to ≥ 1; pass the ETA a status tool gave you and wait the
**full** duration in one call, since under-waiting just wakes early to wait again.

`summary` is required and written **to the user**: one or two plain sentences on what the turn
did and what the agent will pick back up. A turn that ends on `wait` often has no other text,
so the chat reply becomes `<summary> I'll pick this back up in <duration>.` A bare "I'll pick
this back up in 2 minutes 30 seconds." told the operator neither.

**One pending wait per thread**
([#1702](https://github.com/protoLabsAI/protoAgent/issues/1702)): a new `wait` **supersedes**
any still-pending wait for the same session (a stable `wait:<session>` job id →
cancel-then-add), so repeated waits can't stack into a pile of wake-ups that all fire into the
thread. A `schedule_task` job uses its own id and is untouched. Every scheduling is logged —
`[wait] thread=… in Ns (superseded a pending wait) → resume: …` — so a stacking loop is
visible.

**Lead agent only** (subagents are bounded by `max_turns` and no allowlist names it). The
yield is durable across restart. For an absolute time or a recurring cadence use
`schedule_task` — `wait` is for "yield for a bit, then pick this back up".

## Tasks

The agent's persistent planning board — tasks appear as jobs (labelled **Job**) in
**Work**. Tasks belong to the conversation that caused them, including when created in
background, scheduled, or inbox turns. If no originating conversation can be resolved,
the task remains instance-wide.

### `task_create` {#task_create}

```python
def task_create(title: str, description: str = "", priority: int = 2,
                issue_type: str = "task", links: list[str] | None = None,
                job_key: str = "") -> str
```

Open an issue and return its id. `priority` is 0 (highest) to 3 (low); `issue_type` is one of
`task` / `bug` / `feature` / `chore` / `epic`. An invalid value returns `"Error: …"` rather
than raising.

`job_key` is a short stable name for a distinct job within the inbox request you are handling
(for example `fix-ci` or `write-docs`). Reuse the same `job_key` when retrying the same job so
it keeps one task across restarts and re-deliveries rather than piling up duplicates; leave it
empty when you are not handling a request. Keys are stripped, lowercased, whitespace-collapsed
to `-`, and capped at 80 characters. When a `job_key` reuses an existing task the reply says so
("Reused existing task …") instead of "Created …".

`links` names the work that delivers the task: board card ids (`bd-…`), scheduler job ids,
directive ids, or PR URLs. The task automatically closes with an attributed reason once
every linked item finishes. Board cards resolve when their owner reports completion via
`task.link.closed` (done or cancelled); scheduler jobs resolve when finished, expired, or
cancelled; directives when fulfilled or revoked; PRs when merged or closed. Tasks without
links do not auto-close. Use `task_update` to set `waiting` with an `ask` when the next step
needs the operator.

### `task_list` {#task_list}

```python
def task_list(include_closed: bool = False) -> str
```

One line per issue — `[status] id (pN, type) title`. Open issues only unless
`include_closed=True`. Linked refs are appended as `links=…`, with `✓` marking finished
items. `"No issues on the board."` when empty.

### `task_update` {#task_update}

```python
def task_update(issue_id: str, status: str = "", title: str = "", description: str = "",
                priority: int = -1, issue_type: str = "",
                links: list[str] | None = None, ask: str = "") -> str
```

Change any subset of fields. `status` is `open` / `in_progress` / `blocked` / `waiting` /
`deferred` / `closed`. Leave a string field empty, `priority` at `-1`, or `links` omitted
(`None`) to keep it unchanged.

Set `waiting` when the next step is the operator's call. Supply `ask`: a short,
self-contained question or action shown under **Needs you** in Work, so the operator can
answer without opening the source chat. An ask is required unless the task already has one.

`links` **replaces** the linked-work list; pass `[]` to clear it. A retained ref that the
task already resolved stays finished. If every ref in a nonempty replacement list has
already finished, the task closes immediately with its attributed reason.

An `in_progress` task should have something driving it, such as linked work in flight or
a scheduled follow-up (`wait` or `schedule_task`) in its conversation. If nothing is driving
it, the update succeeds but appends a warning: link the work, schedule a follow-up, or set
`waiting` with an `ask`. The warning also notes the stall reminder after 30 minutes.

### `task_close` {#task_close}

```python
def task_close(issue_id: str, reason: str = "") -> str
```

Close an issue as done or won't-do, with an optional `reason`.

## Directives

A directive is an instruction or approval from the operator that outlives the turn it was
given in: "cut the release once #A and #B merge; on a WARN or FAIL come back to me instead of
merging". The ledger keeps it outside the transcript, so a compaction can't drop it. Every
in-force directive of the current chat renders each turn in `<working_state>` under
`STANDING DIRECTIVES (from the operator — in force until fulfilled or revoked)`, quoted
verbatim. Each tool works only during a chat turn; without one it says so. The operator
reads and revokes directives with `/directives` and the
[chat-session API](/reference/operator-api#chat-sessions). See
[Standing directives](/guides/scheduler#standing-directives).

`record_directive(..., instance_wide=True)` records an **instance-wide** standing order
(ADR 0135 D13): it renders for every chat and every scheduled or watch turn, tagged
`[instance-wide]`, and lives in the same store. It is recorded only from an operator chat
turn, a directive's reach is fixed when it is recorded, and the agent can close one only
during a chat turn with the operator. The operator lists them with `GET /api/directives`
and withdraws one with `POST /api/directives/{id}/withdraw?instance_wide=true` or
`/directives revoke <id>` from any chat.

### `record_directive` {#record_directive}

```python
def record_directive(quote: str, conditions: str = "", scope: str = "") -> str
```

Record a new in-force directive for this chat. `quote` is the operator's words, copied, not
paraphrased (up to 4,000 characters). `conditions` holds a trigger or stop rule and `scope`
says what it covers (each up to 2,000 characters). Returns
`"Recorded directive dir-<id>. …"`, or `"Error: …"` for an empty or oversized quote.

### `list_directives` {#list_directives}

```python
def list_directives(include_closed: bool = False) -> str
```

This chat's in-force directives with their ids, quotes, conditions and scope.
`include_closed=True` adds fulfilled and revoked ones, with who closed each and why.

### `fulfil_directive` {#fulfil_directive}

```python
def fulfil_directive(directive_id: str, reason: str) -> str
```

Close a directive as done, so it stops riding every turn. `reason` is required. An id from
another chat is not found.

### `revoke_directive` {#revoke_directive}

```python
def revoke_directive(directive_id: str, reason: str) -> str
```

Close a directive the operator has withdrawn or replaced. `reason` is required; the agent is
told never to revoke one on its own judgment.

## Inbox

### `check_inbox` {#check_inbox}

```python
async def check_inbox(priority_floor: str = "next", limit: int = 10) -> str
```

Pull pending **inbound messages** ([ADR 0003](/adr/0003-reactive-agent-activity-thread)) —
webhooks, external systems and sister agents that posted to `POST /api/inbox` — and mark them
delivered.

`priority_floor` selects the tiers: `now` (now only), `next` (now + next, default) or `later`
(everything pending). `now`-priority items have already fired an Activity turn on arrival;
`next` and `later` wait for this call, so the agent decides when to surface them. Returns the
items one per line, or `"Inbox empty."`.

### `reply_to_dm` {#reply_to_dm}

```python
async def reply_to_dm(id: int, text: str) -> str
```

Answer a **direct message** that reached the chat from outside it (an `[outside-message]`
note, sent with `protoagent dm` or `POST /api/inbox` with `deliver: "thread"`). `id` is the
message number shown in the note. The reply is stored on the message, published as
`inbox.reply` on the event stream, and read by the sender with `protoagent dm --wait` or
`--check`. Optional: a message that needs no answer needs no reply. Only a direct message a
chat has already read can be answered; anything else returns an `Error:` line.

## Goals & watches

Both surfaces are **plugin-verifier only**. The tools hardcode `type="plugin"`, so an agent
cannot open a shell, test or data goal on itself — those stay operator-only via `/goal` and
the operator API. A verifier name looks like `<plugin-id>:<name>`.

### `list_verifiers` {#list_verifiers}

```python
async def list_verifiers() -> str
```

Every verifier registered on this instance: the core types (`command`, `test`, `ci`, `data`,
`llm`, `plugin`) for awareness, then the plugin-contributed checks with their
`<plugin-id>:<name>` identifier and description. **Only the plugin checks are usable by
`set_goal` / `create_watch`.** When none are registered it says so explicitly — which is the
signal that goal mode is on but has nothing it can verify.

### `set_goal` {#set_goal}

```python
def set_goal(condition: str, check: str, check_args: dict | None = None,
             max_iterations: int | None = None) -> str
```

Set a standing goal for **this session**. The agent is re-invoked toward `condition` until the
plugin verifier named by `check` passes; `check_args` is declarative data the verifier reads
(e.g. `{"min": 1000000}`).

An unknown `check` is rejected up front, listing the registered verifiers — without that guard
the goal would be created but could never pass, spinning to the iteration cap and finishing
`unachievable`. Also errors when goal mode is off or there's no active session.

### `update_goal_plan` {#update_goal_plan}

```python
def update_goal_plan(plan: str) -> str
```

Record or refresh the running plan for this session's active goal (what's done, what's next,
what failed). It's persisted and fed back into the next continuation prompt, which is how a
coherent plan survives across iterations. A harmless no-op when goal mode is off or no goal is
active.

### `abandon_goal` {#abandon_goal}

```python
def abandon_goal(reason: str) -> str
```

Flag the active goal unachievable and stop the loop. The goal finishes `unachievable` after
the turn — **unless the verifier finds it already met, which wins**. No-op when no goal is
active.

### `create_watch` {#create_watch}

```python
def create_watch(condition: str, check: str, check_args: dict | None = None, run_prompt: str = "",
                 watch_id: str | None = None, interval_s: float | None = None,
                 expires_in_s: float | None = None, stall_after: int | None = None,
                 repeat: bool = False, on_change: bool = False) -> str
```

Poll `condition` on a cadence, ground-truthed by the plugin verifier `check`; when it's met,
run `run_prompt` (if given) as a follow-up turn in this session. Many watches run in parallel —
that's the point: a deploy, a CI run and a metric are three watches, not one goal.

By default a watch is a **tripwire**: it fires once and is done. Two flags make it a standing
monitor:

- `repeat` — keep watching after it fires, firing each time the condition *becomes* true again
  (so a latching condition like `credits >= 1M` doesn't spam).
- `on_change` — fire whenever the checked **value** moves, whatever the condition says. Use it
  to track something rather than wait for it. Implies `repeat`.

Three knobs shape lifetime and cost; a watch with none of them polls at the default cadence
until something clears it:

| Knob | Effect |
|---|---|
| `interval_s` | Seconds between checks for this watch — a floor, never faster than the global cadence. |
| `expires_in_s` | Give up this many seconds **from now**; the watch finishes `expired`. Relative on purpose — a model asked for an absolute timestamp guesses, and a guess in the past expires the watch on its first tick. Must be positive. |
| `stall_after` | After N consecutive checks with unchanged evidence, fire the stall signal (the watch stays active) — how you notice a deploy that's wedged rather than slow. |

`watch_id` defaults to a slug of the condition; pass one to hold two watches on the same
condition. Set `expires_in_s` on any repeating watch unless you really mean forever.

### `list_watches` {#list_watches}

```python
def list_watches() -> str
```

Every watch for this agent — id · status · condition · verifier — or a note when there are
none.

### `update_watch` {#update_watch}

```python
async def update_watch(watch_id: str, condition: str | None = None, run_prompt: str | None = None,
                       interval_s: float | None = None, expires_in_s: float | None = None,
                       stall_after: int | None = None, clear_deadline: bool = False,
                       repeat: bool | None = None, on_change: bool | None = None) -> str
```

Adjust a live watch, passing only what changes. **Use this instead of clear-and-recreate** —
recreating resets the stall history and starts the evidence over.

`expires_in_s` is measured from now, as in `create_watch`. Because `None` already means "not
supplied", removing an expiry entirely needs its own flag: `clear_deadline=true` (passing both
is an error). A finished watch can't be edited — set a new one.

### `clear_watch` {#clear_watch}

```python
def clear_watch(watch_id: str) -> str
```

Remove a watch by the id `list_watches` shows. Reports whether it existed.

## Introspection & onboarding

### `show_config` {#show_config}

```python
def show_config(section: str = "", offset: int = 0, limit: int = 0) -> str
```

Returns the agent's own **effective, merged configuration** — the same view `GET /api/config`
serves — as JSON. Pass a `section` as either a top-level key (`"model"`, `"mcp"`,
`"filesystem"`, or any plugin section such as `"project_board"`) or a dotted nested path
such as `"project_board.projects"` to keep the output small; omit it for the whole document,
which falls back to a section index when it's too large to render at once. Exact top-level
keys win before dotted parsing, so existing sections whose names contain dots remain
addressable. An unknown top-level section returns the available names plus a near-match
suggestion; an unknown dotted path names the missing segment and the keys available at the
last resolved object.

`section="model.effective"` answers "which model are you?" for the current chat: the instance
`default`, this chat's own pick (`thread_override`) and `reasoning_effort`, the model `serving`
the turn, and the name the provider gave for its last reply (`provider_reported`).

Selected dicts, lists, and oversized strings can be paged with `offset` and `limit`. Dict
pages use sorted keys, so repeated calls reconstruct the same value deterministically. Paged
responses are JSON envelopes with `section`, `pagination` (`offset`, actual `limit`,
`returned`, `total`, `next_offset`, `has_more`) and `value`. If a selected value is too large
for the 12k transport safeguard, `show_config` returns an explicit first page instead of
cutting the JSON; continue with `offset=<next_offset>` until `next_offset` is `null`. When a
single child is itself too big to embed in a page, it comes back as a `__truncated__` pointer
carrying the deeper `read_with` path (and shape metadata, never the value) — so paging a
parent never dead-ends on one oversized child, and nothing is silently dropped.

Selectors are dot-separated. A key that itself contains a dot (or is empty) is escaped in
the path — a literal dot is written `\.` and a literal backslash `\\` — so `read_with`
pointers resolve back to exactly that child instead of re-splitting through the middle of
its name. Exact top-level keys are still matched before any dotted parsing, so a section
whose name contains a dot stays addressable as-is.

**Read-only.** It never writes, and it binds whenever a config is available. Drop it with
`tools.disabled: [show_config]` like any other core tool.

**Why it exists.** An agent's own `config/langgraph-config.yaml` lives outside every filesystem
fence, so the file that says how the agent is wired was the one file it couldn't open — making
a misconfiguration indistinguishable from a bug. In the incident that prompted it
([#2540](https://github.com/protoLabsAI/protoagent/issues/2540)), an agent spent two sessions
diagnosing a board bound to the wrong repo — checking paths on disk and on GitHub, reading the
plugin's *defaults* from source — before its operator found the answer in one grep. Reading a
plugin's source tells you what it does unconfigured; this tells you what your instance set.

**Secrets are masked, not inherited as safe.** `config_to_dict` blanks secret-typed schema
fields and plugin-declared secrets, which is the right bar for the token-gated operator API —
but this output lands in the model's context and the chat transcript, so the tool applies its
own pass on top. `mcp.servers[].env` and `[].headers` are free-form string maps that routinely
hold tokens; every value in them is masked, along with any key that names a credential, at any
depth. Masked values read as `«redacted»`, so the agent still learns that a credential *is*
set — a blank stays blank, because masking one would claim a token is present when none is.

### `onboard_project` {#onboard_project}

```python
async def onboard_project(repo: str = "", name: str | None = None, write: bool | None = None, github_repo: str = "") -> str
```

Clone a git repository into the configured onboarding root and register it in the managed
[`projects`](/adr/0095-managed-projects-registry) registry, so the filesystem tools, the GitHub
plugin and the project board can reach it. `repo` accepts any git host: a bare `owner/repo`
(GitHub), `gitlab.com/owner/repo`, `https://host/owner/repo(.git)`, `git@host:owner/repo(.git)`
or `ssh://git@host/owner/repo`. git gets the URL as given, so ssh keys and credential helpers
apply; credentials in a URL are masked in the result. `github_repo` is the older name for `repo`
and still works. `name` defaults to the repo name; `write` overrides the operator's default
access mode. The registry's `github` binding is filled only for a github.com source.

The source must match an [`onboarding.allow`](/reference/configuration#onboarding) glob on its
`host/owner/repo` (so `gitlab.com/acme/*` admits GitLab, and a `github.com/*` glob does not);
local paths, `file://`, `ext::`-style transports and anything starting with `-` are refused
before git runs. An existing checkout is reused untouched (no fetch), with its drift from the
tracking branch reported.

### `register_local_project` {#register_local_project}

```python
async def register_local_project(path: str, name: str | None = None, write: bool | None = None) -> str
```

Register a directory that is already on disk — a checkout the operator made, or one the agent
created — in the same registry, without cloning. `path` must be absolute (`~` is expanded) and
is judged by where it **resolves** (symlinks followed). Inside `onboarding.root` it registers
directly. Outside it — or anywhere, when no root is set — the turn parks on an operator approval card for that one folder — **Allow
read-only / Allow read-write / Deny**, the operator's choice winning over `write` — that
`/bypass` and "allow for session" never skip; a denial is a plain result the agent can act on.
Some places are refused with no card (filesystem root, home, system and credential
directories — the full list is under
[`onboarding`](configuration.md#onboarding)); `onboarding.approve_outside_root: false` restores
the flat refusal. `allow` does not apply — nothing is fetched. The `github`
binding comes from the directory's `origin` remote when that is GitHub; `default_branch` from
`origin/HEAD`, else the current branch. Idempotent: an already-registered path is reported, not
re-written.

**Changing an already-registered project's access.** For both this tool and `onboard_project`,
an explicit `write` that differs from the registered mode is a request to change it.
`write=true` on a read-only project parks on an operator approval card — **Make this project
read-write?** (Allow read-write / Keep read-only) — composed from the folder's realpath and bound
to it; only that allow answer writes, and `/bypass`, "allow for session", a plain or automatic
approve and a dismissal all leave it read-only. `write=false` on a read-write project lowers it
at once, with no card (it narrows the fence). Omit `write` to leave access alone. Only the
`write` key of the `projects` entry (and of its explicit `filesystem.projects` entry, when one
exists) is rewritten.

Both tools are **present unless `onboarding.enabled: false`**, which removes them entirely. With
`enabled` on but `root`/`allow` unset they refuse by naming the setting to change — that is how
the agent tells the operator what to configure.

## Self-configuration

### `set_config` {#set_config}

```python
async def set_config(updates: dict) -> str
```

**Guarded, off by default.** Bound to the **lead agent only** when an operator sets
`tools.self_config_enabled: true`; bounded subagents never receive it. `updates` is a flat dict
of dotted keys → values (`{"project_board.coder": "proto"}`), applied through the same
`ops.config.set_config` write path as `protoagent config set` and the console's
`PATCH /api/config` ([ADR 0075](/adr/0075-external-interfaces-cli-mcp-api) D2 — one op, thin
adapters). The change persists and reloads the agent, and the operator is notified on the bus.

**Scope is operational settings only.** The tool refuses the whole write — never partially — when
any key falls in the trust surface, because those settings decide what the agent is *allowed* to
do rather than how it behaves:

| Refused | Why |
|---|---|
| `filesystem` | `allow_run` (shell) and the [ADR 0007](/adr/0007-directory-aware-operator-agent) project fence |
| `operator` | `allowed_dirs` / `project_dir` — the operator fence |
| `egress` | the [ADR 0008](/adr/0008-sandboxing-and-openshell) network fence |
| `plugins` | enabling a plugin runs its code in-process **as the agent** ([ADR 0071](/adr/0071-plugin-permissions-trust-model)) |
| `delegates` · `runtime` · `acp` | each entry names an **executable** the host spawns (`command`/`args`, often `permissions: auto`) |
| `auth` · `security` · `mcp` | operator credentials and out-of-process capability |
| `soul` | persona has its own guarded path (`edit_soul`) |
| `tools` | including `self_config_enabled` itself — no widening its own fence |

Plugin sections can't be enumerated in advance, and any plugin may grow a key naming a binary,
so below the section the fence refuses a key that **names a program to run**, in any section:

- a key segment that *is*, or has as a `_`/`-`/camelCase token, one of `command`, `cmd`, `args`,
  `argv`, `binary`, `bin`, `exe`, `executable`, `interpreter`, `entrypoint` —
  `coder.command`, `local_gate_cmd`, `rh_bin`, `binary_path`, `browserArgs`;
- a plugin setting its manifest marks [`spawns: true`](/adr/0019-plugin-config-settings-secrets) — for names the rule
  above can't see, like `ffmpeg_path`. Read from every *installed* plugin, enabled or not; if
  that lookup fails, plugin-section writes are refused rather than guessed at.

Nested values are checked too: `{"some_plugin": {"command": …}}` is the same write as
`{"some_plugin.command": …}`. `*_path` keys in general are **not** refused — most name data
(`brand_kit_path`), which is the agent's to repoint. The line is that an agent may *choose*
among the executables its operator provisioned (`project_board.coder: proto`) but never *define*
one.

Any **secret**-typed key is refused outright and never echoed back: the write path would
faithfully route it into `secrets.yaml`, which is right for the CLI and the console and wrong
here, since it would put a live credential in the turn transcript.

So an agent can retune how it runs without being able to change what it may do. Batching a denied
key with legitimate ones refuses everything, so nothing can be smuggled through alongside a
valid write.

## Persona

### `edit_soul` {#edit_soul}

```python
async def edit_soul(section: str, content: str, mode: str = "replace",
                    reason: str = "", source_session_id: str = "") -> str
```

**Guarded, off by default** ([ADR 0081](/adr/0081-self-authored-persona-edit-soul)). Bound to
the **lead agent** when an operator sets `soul.self_edit_enabled: true`. The one exception is
the built-in, policy-bounded `self-improve` reviewer: it receives the tool only when the master,
post-goal review, and persona modes are all `auto`. Other bounded subagents never receive it.
It lets the agent durably refine its own persona by rewriting one markdown
**section** of `SOUL.md` — `section` matches case-insensitively (a missing one is created),
`mode` is `replace` or `append`.

**Scope is persona only** — identity, voice, values, temperament — never operating doctrine
([ADR 0079](/adr/0079-autonomous-operating-model)). Guardrails: one section per call (it can't
blow away the file), a 64 KB cap on the whole persona (it rides in the system-prompt prefix
every turn), and empty / no-op / invalid-mode edits are refused with an error string.

Every edit goes through `write_soul`, so the outgoing persona is **snapshotted to soul-history**
and restorable from Settings ▸ Identity. The change takes effect on the agent's **next turn**:
the server injects its graph-reload as a callback so the compiled graph rebinds atomically —
the current turn is unaffected — without `tools/` importing `server/`. Where no callback is
wired (subagent, eval, script), the save still lands and applies on the next natural reload.

**Never silent.** Every accepted edit publishes a `persona.self_edited` event (section, mode,
new revision, producing session, and optional `reason`) on the event bus, so the operator sees an identity change in the console even
when it happens on an autonomous turn — and it leaves a trail if a prompt injection ever drove
one. That transparency guardrail came out of ADR 0081's due diligence against prior art: Hermes
keeps `SOUL.md` operator-only; OpenClaw invites unguarded self-edit and treats the soul as a
prompt-injection surface; Letta added a read-only persona guard after unconstrained self-edits
degraded identity.

## Progressive disclosure

### `search_tools` {#search_tools}

```python
def search_tools(query: str = "", limit: int = 10) -> str
```

Added only when `tools.deferred.enabled` is on
([ADR 0005](/adr/0005-tool-pollution-and-progressive-disclosure)). With deferral on, the model
sees a small always-on base set plus this meta-tool each turn; everything else stays bound and
callable but its schema is withheld until the agent searches for it. `ToolDeferralMiddleware`
reads the backticked names out of the result and binds those tools on subsequent turns.

Keyword-matches deferred tools by name and description, returning `- \`name\` — purpose` lines.
An empty `query` lists everything; `limit` is clamped to 1–50; a query that matches nothing
falls back to the full list rather than a dead end. Override the always-on base with
`tools.deferred.keep` — `search_tools` itself is always kept, since without it nothing could be
loaded back.

## Plugin tools {#plugin-tools}

Everything else the agent can call comes from a [plugin](/guides/plugins) (`register_tools`),
not this registry. First-party plugins that ship **in-tree**:

| Plugin | Tools | Default |
|---|---|---|
| `notes` | `read_note` / `write_note` / `append_note` over one shared agent-global markdown notebook, plus the Notes console panel | **on** |
| `docs` | `docs_search` / `docs_read` over protoAgent's own documentation | **on** |
| `artifact` | `show_artifact` — generated HTML/React/SVG in a sandboxed panel | **on** |
| `craft` | *(no tools — ships engineering slash-command skills)* | **on** |
| `delegates` | `delegate_to(target, query)` — route a sub-task to another agent or endpoint over **a2a / openai / acp**, managed and hot-swappable from the console ([ADR 0025](/adr/0025-unified-delegate-registry-and-panel)). An `acp` delegate drives a CLI coding agent over ACP ([ADR 0024](/adr/0024-spawn-cli-coding-agents-acp)). Replaced the retired `peer_consult` / `peer_list` / `code_with`. See [Delegates](/guides/delegates) + [CLI coding agents](/guides/coding-agents) | built-in |
| `workflows` | `run_workflow` + Workflow Studio | off — `plugins.enabled: [workflows]` |
| `friction` | `record_friction` / `friction_review` / `resolve_friction`, the Friction console view, and the `/friction` operator command. Open friction is projected into `<working_state>` ([ADR 0079](/adr/0079-autonomous-operating-model)) so the agent observes its own backlog. Auto-capture logs tool errors, and a shell command only when it duplicates a bound first-class tool (`cat` → `read_file`, `grep` → `search_files`, `ls` → `list_dir`); git, tests and builds are never friction. Config: `friction.escape_hatch_exempt`, `friction.issue_repo` (see the [Friction log guide](/guides/friction-log)) | **on** |
| `cowork` | *(no tools — ships the knowledge-work skill pack: `docx` / `xlsx` / `pptx` / `pdf` deliverables through `execute_code`, `/daily-brief`, `drop-folder` watches via the `cowork:folder_changed` verifier, `schedule`, `consolidate-memory`, `writing-voice`, `/setup-cowork`. [ADR 0083](/adr/0083-cowork-mode-archetype))* | **on**, and turns on `execute_code` — off with `plugins.disabled: [cowork]` |
| `agent_browser` | **22 browser tools** over the native [agent-browser](https://github.com/vercel-labs/agent-browser) CLI: `browser_open` / `browser_back` / `browser_forward` / `browser_reload`, `browser_snapshot` (interactive elements with `@eN` refs; `full=true` for the whole tree) / `browser_get_text` / `browser_get_html` / `browser_get_value` / `browser_form_read` (every form field by label, re-resolved each call so it survives re-renders) / `browser_wait` (selector, text, URL, load state or JS condition), `browser_click` / `browser_fill` / `browser_type` / `browser_select` / `browser_upload` / `browser_press` / `browser_hover` / `browser_eval`, `browser_screenshot` / `browser_pdf` (page→PDF, fenced to the plugin's capture dir) / `browser_show` (opens the console's Browser panel for you) / `browser_close`; 4 Workspace Preview tools (`browser_preview_start` / `_status` / `_device` / `_stop`, the dev server starts only on approval) — plus the `web-browse` skill, two workflows, and the drivable Browser panel. See [Browser automation](/guides/browser-automation) | off — `plugins.enabled: [agent_browser]`, and the `agent-browser` binary on PATH |
| `execute_code` | `execute_code` — a Python interpreter the document skills run in: a child process with a scrubbed environment and a hard timeout (isolation, not a true sandbox) | **on** while `cowork` is on — `plugins.disabled: [execute_code]` always wins |
| `coder`, `orgchart`, `telegram`, `hello` | — | off |

Others — including the **GitHub** plugin (`github_get_pr`, `github_get_issue`,
`github_list_issues`, `github_get_commit_diff` and the Review API tools) — live in their own
repos and are installed from a git URL:

```bash
python -m server plugin install <git-url>
```

Installed plugins are pinned in `plugins.lock` and manageable from the console's
**Plugins ▸ Installed** panel. See [Plugins](/guides/plugins) and the
[plugin registry](/guides/plugin-registry).

## Adding your own

**Ship a plugin.** `register_tools` is the supported path: it survives upstream re-sync,
hot-reloads, and can carry its own config, secrets, Settings and console views. Editing
`get_all_tools()` still works, but it is a core edit that conflicts on every upstream merge.

The tool itself is the same either way:

```python
from langchain_core.tools import tool

@tool
async def my_tool(required_arg: str, optional_arg: int = 5) -> str:
    """First line becomes the LLM's summary of the tool.

    Args:
        required_arg: What this argument is. The LLM reads these docstrings.
        optional_arg: Optional, with a sensible default.
    """
    try:
        result = await do_the_thing(required_arg, optional_arg)
    except Exception as e:
        return f"Error: {e}"
    return f"Success: {result}"
```

Two conventions every tool here follows, and yours should too:

- **Never raise into the turn.** Return `"Error: …"` and let the model read it, retry with
  different arguments, or degrade. A raised exception costs the turn.
- **Don't hand-roll `subprocess`.** Build on `tools/shell.py::run_command` (async; handles
  timeout/kill, missing-binary → structured error, env merge, stdin/cwd) or `tools/gh_cli.py`
  for `gh` specifically.

If you're inside a tool body and need the current session, read it from injected graph state —
`current_session_id()` is empty there (the tool runs in a different execution context than the
middleware).

See [Write your first tool](/tutorials/first-tool) for the walkthrough, and
[Build a plugin](/guides/plugins) for the packaging.

## Related

- [Configure subagents](/guides/subagents) — tools are allowlisted per subagent
- [Configuration](/reference/configuration#tools) — `tools.disabled`, `tools.hidden`, `tools.deferred`
- [Environment variables](/reference/environment-variables) — SSRF allowlist vars affect `fetch_url`; scheduler backend selection lives there too
- [Eval your fork](/guides/evals) — the eval harness exercises these end-to-end
- [Schedule future work](/guides/scheduler) — the firing model and multi-agent isolation behind the scheduler tools
