// Shared fixtures for the operator-console E2E smoke harness.
//
// The mock server (mock-server.mjs) serves these as the backend API + A2A
// stream so Playwright can exercise the real built frontend deterministically
// — no Python, no langgraph, no model, no network. Specs import the same
// constants to assert against, so the contract can't drift between the two.

import { readFileSync } from "node:fs";

// The two SDK extensions ride the message/artifact METADATA keyed by their extension URI
// (protolabs-a2a 0.3.0); the template-local ones below stay MIME-typed DataParts.
export const TOOL_CALL_EXT_URI = "https://proto-labs.ai/a2a/ext/tool-call-v1";
export const COST_EXT_URI = "https://proto-labs.ai/a2a/ext/cost-v1";
export const CONTEXT_MIME = "application/vnd.protolabs.context-v1+json";
export const COMPONENT_MIME = "application/vnd.protolabs.component-v1+json";
export const HITL_MIME = "application/vnd.protolabs.hitl-v1+json";
export const STEER_CONSUMED_MIME = "application/vnd.protolabs.steer-consumed-v1+json";
export const ROOM_MIME = "application/vnd.protolabs.room-v1+json";
export const REASONING_MIME = "application/vnd.protolabs.reasoning-v1+json";
// A streamed tool-argument slice (ADR 0118 D3): a contiguous chunk of one tool call's declared
// string arg, already decoded server-side, on a WORKING frame — decoded by toolArgsFromParts.
export const TOOL_ARGS_MIME = "application/vnd.protolabs.tool-args-v1+json";

// The brief a DELEGATE_BG turn hands to `sonnet` — long on purpose: it is the wall of text the
// delegation row keeps behind "Show brief" instead of rendering as a chat bubble.
export const DELEGATE_BRIEF =
  "Repo: protoLabsAI/joshmabry-portfolio at /Users/kj/dev/joshmabry-portfolio (Vite + React 19).\n\n" +
  "THREE PHASES. Do them in order. Merge PR #13 into main, then close PR #12 with a comment explaining it was superseded.";

// A real runtime status for plugin setup gaps — `{ warnings, setup_gaps }` exactly as
// GET /api/runtime/status returns them for the golden's `reports`. NOT hand-written:
// tests/test_console_handlers.py replays the reports through the real handler and asserts
// this payload, so a spec that serves it serves the wire shape (see the file's `_about`).
export const SETUP_GAPS_GOLDEN = JSON.parse(
  readFileSync(new URL("./setup-gaps.golden.json", import.meta.url), "utf8"),
);

export const RUNTIME_STATUS = {
  setup_complete: true,
  instance_uid: "mock-uid-1", // TenantGuard keys per-origin client state on this
  // Both always present on the real server (operator_api/console_handlers.py): the legacy
  // operational strings, and the structured setup-gap records beside them (#3395, `[]`, never
  // absent). Empty here, so no spec sees a banner unless it serves one.
  warnings: [],
  setup_gaps: [],
  graph_loaded: true,
  version: "9.9.9",
  project: { path: "/tmp/e2e-project", allowed_dirs: ["/tmp/e2e-project"] },
  model: {
    provider: "openai",
    name: "protolabs/reasoning",
    api_base: "https://api.proto-labs.ai/v1",
    api_key_configured: true,
    vision: true, // a vision-capable model: attached images go inline (the happy path)
    image_describe: true, // a describe model is configured (#1381) — see image-attach.spec
    temperature: 0.2,
    max_tokens: 2048,
    max_iterations: 8,
  },
  identity: { name: "protoAgent", operator: "e2e" },
  middleware: { knowledge: true, audit: true, memory: false, scheduler: true },
  knowledge: { enabled: true, configured_path: "/tmp/k.db", resolved_path: "/tmp/k.db", top_k: 5 },
  scheduler: { enabled: true, backend: "local" },
  goal: { enabled: true, controller_loaded: true, max_iterations: 6 },
  cache_warmer: { enabled: false, loaded: false, interval_seconds: null },
  // The code pane toolset (ADR 0112 amendment, `filesystem.code_pane`) — OFF, the server
  // default. code-pane.spec.ts turns it on per page (e2e/codePane.ts `withCodePane`).
  code_pane: { enabled: false },
  // Surfaced in the Runtime panel — the extensibility features.
  skills: { enabled: true, count: 3, top_k: 4 },
  mcp: {
    enabled: true,
    servers: [{ name: "echo", transport: "stdio", tool_count: 2 }],
    tool_count: 2,
  },
  plugins: [
    { id: "demo", name: "Demo Plugin", version: "1.0.0", enabled: true, loaded: true, tools: ["demo_tool"], skills: 1 },
    { id: "zzz-off", name: "Zzz Disabled", version: "0.1.0", enabled: false, loaded: false, tools: [], skills: 0 },
    // Workflows is an opt-in plugin (lean core); enabled here so the gated Studio surface shows.
    { id: "workflows", name: "Workflows", version: "0.1.0", enabled: true, loaded: true, tools: ["run_workflow", "save_workflow"], skills: 0 },
    // A plugin that contributes a console view (ADR 0026) → a dynamic rail icon + iframe.
    {
      id: "boardy", name: "Boardy", version: "0.1.0", enabled: true, loaded: true, tools: [], skills: 0,
      views: [
        {
          id: "board", label: "Board", icon: "LayoutDashboard", path: "/plugins/boardy/board",
          tabs: [
            { id: "open", label: "Open", path: "/plugins/boardy/board?tab=open" },
            { id: "done", label: "Done", path: "/plugins/boardy/board?tab=done" },
          ],
        },
        { id: "stats", label: "Stats", icon: "BarChart3", path: "/plugins/boardy/stats" },
        // A right-rail panel (ADR 0026 placement:"right") — sits with Notes/Tasks/Goals.
        { id: "scratch", label: "Scratch", icon: "FileText", path: "/plugins/boardy/scratch", placement: "right" },
        // A utility-bar widget (2026-06 IA pass): a bottom-left pill → dialog, with hover info.
        { id: "snap", label: "Boardy Snapshot", icon: "Gauge", path: "/plugins/boardy/snap", utility: { info: "A quick board snapshot" } },
      ],
      // Manifest-DECLARED palette commands (ADR 0057 §3), compiled by the console adapter.
      // `gotoboard` names a rail view — a live row. `gotosnap` names the utility WIDGET
      // above, which the console gives no rail/dock surface: it must compile to no row at
      // all, not a "go to" that strands the operator on chat. (A real backend drops this
      // one at parse time; the fixture ships it raw on purpose, because the console's
      // mirror is what has to hold when the payload never passed the parser.)
      commands: [
        { id: "gotoboard", title: "Boardy Board", action: { type: "navigate", view: "board" } },
        { id: "gotosnap", title: "Boardy Snapshot Go", action: { type: "navigate", view: "snap" } },
      ],
    },
  ],
};

export const SUBAGENTS = [
  {
    name: "researcher",
    description: "Researches a topic and reports findings",
    enabled: true,
    tools: ["web_search", "fetch_url"],
    default_tools: ["web_search", "fetch_url"],
    max_turns: 6,
    default_max_turns: 6,
    allow_skill_emission: true,
  },
];

export const ACTIVITY_HISTORY = {
  context_id: "system:activity",
  entries: [
    { id: 1, created_at: "2026-06-05T09:00:00+00:00", origin: "scheduler", trigger: "daily-brief", priority: "", state: "completed", text: "3 PRs merged overnight, CI green.", task_id: "t1", stimulus: "Summarize overnight repo activity and CI status." },
    { id: 2, created_at: "2026-06-05T09:05:00+00:00", origin: "inbox", trigger: "ci", priority: "now", state: "completed", text: "Build failed on main — investigating.", task_id: "t2", stimulus: "CI webhook: build #4821 failed on main (test_a2a_handler)." },
  ],
  messages: [
    { role: "user", content: "morning standup" },
    { role: "assistant", content: "3 PRs merged overnight, CI green." },
  ],
};

export const INBOX_ITEMS = {
  items: [
    // Operator-class (needs_human): only such a page still renders as a blocked-page alert —
    // a merely queued now page retries on its own once the agent is free.
    { id: 1, created_at: "2026-05-30T09:00:00+00:00", priority: "now", source: "ci", text: "build failed on main", dedup_key: null, delivered_at: null, needs_human: true },
    { id: 2, created_at: "2026-05-30T09:05:00+00:00", priority: "next", source: "webhook", text: "new signup: acme.co", dedup_key: null, delivered_at: null },
  ],
};

// Fleet (ADR 0042) — mutable so create/start/stop/remove round-trip in e2e. The host (this
// instance) self-registers (host:true); `active: null` = the host is focused.
export const FLEET = {
  agents: [
    { name: "main", id: "main", port: 7871, pid: 3000, running: true, bundle: "", host: true },
    { name: "ava", id: "ava", port: 7890, pid: 4001, running: true, bundle: "" },
    { name: "roxy", id: "roxy", port: 7891, pid: null, running: false, bundle: "https://github.com/protoLabsAI/project-manager-archetype" },
  ],
  active: null,
  // Settings ▸ Devices (ADR 0087 + 0113): paired clients of THIS instance. Lives on the fleet
  // scope so a revoke in one spec can't leak into another (reset restores it). One phone,
  // one other agent's hub — the kind badge is the difference.
  devices: [
    { id: "dev-phone1", name: "Josh's iPhone", created_at: 1780000000, last_seen_at: null, kind: "device" },
    { id: "dev-hub001", name: "studio-hub", created_at: 1780000500, last_seen_at: null, kind: "agent" },
  ],
};

// Remote members in each ADR 0113 D5 auth state, seeded on demand via
// POST /api/__test__/fleet/seed-remotes (not in the baseline — other specs count rows).
export const PAIRED_REMOTES = [
  { name: "rex", id: "rex-re02", port: null, pid: null, running: true, bundle: "", remote: true, url: "http://100.64.0.21:7870", a2a: "http://127.0.0.1:7871/agents/rex-re02/a2a", auth: "rejected" },
  { name: "nova", id: "nova-re03", port: null, pid: null, running: true, bundle: "", remote: true, url: "http://100.64.0.22:7870", a2a: "http://127.0.0.1:7871/agents/nova-re03/a2a", auth: "none" },
  { name: "opal", id: "opal-re05", port: null, pid: null, running: true, bundle: "", remote: true, url: "http://100.64.0.24:7870", a2a: "http://127.0.0.1:7871/agents/opal-re05/a2a", auth: "open" },
  { name: "orbit", id: "orbit-re04", port: null, pid: null, running: true, bundle: "", remote: true, url: "http://100.64.0.23:7870", a2a: "http://127.0.0.1:7871/agents/orbit-re04/a2a", auth: "ok" },
];

// GET /api/archetypes — the picker's catalog (ADR 0100). Bundle ids follow the
// `<name>-archetype` repo convention of config/archetype-catalog.json ("stack" is retired).
// `project-manager` is the advanced, contract-carrying one: `requires_tools` is the
// capability contract the card shows at choose-time (#2979), and its preview below
// declares `config_inputs` whose REQUIRED answers hard-gate Create (#2977).
export const ARCHETYPES = [
  { id: "basic", label: "Basic", icon: "Sparkles", blurb: "A plain agent — add tools later.", bundle: null, soul: "# Identity\n\nI am a general-purpose agent." },
  { id: "product-archetype", label: "Product Manager", icon: "Compass", blurb: "Research, strategy, and specs — rendered inline.", bundle: "https://github.com/protoLabsAI/product-archetype", soul: "# Identity\n\nI am a product-management agent." },
  {
    id: "project-manager", label: "Project Manager", icon: "ClipboardList",
    blurb: "Single-repo project manager — ships every change through a board of coding agents.",
    bundle: "https://github.com/protoLabsAI/project-manager-archetype",
    soul: "# Identity\n\nI am a project-management agent.",
    tier: "advanced",
    requires_tools: ["github_create_issue"],
  },
  { id: "custom", label: "Custom", icon: "PenLine", blurb: "Write your own — fill in a template.", bundle: null, soul: "# Identity\n\n_Describe your agent in one paragraph._" },
];

// The catalog's `held` entries — only on GET /api/archetypes?include_held=1 (the New-agent
// picker's "Show preview archetypes" opt-in), each flagged `held: true` → a "Preview" badge.
export const HELD_ARCHETYPES = [
  {
    id: "analyst", label: "Analyst", icon: "ChartColumn",
    blurb: "Answers questions from your own data files — CSV, Parquet, Excel, SQLite — with SQL and a live chart.",
    bundle: "https://github.com/protoLabsAI/analyst-archetype",
    soul: "# Identity\n\nI am a data analyst.",
    tier: "standard",
    requires_tools: ["data_query", "data_chart"],
    held: true,
  },
];

// GET /api/archetypes/from-url — the "From a bundle URL" peek. Shaped after the real
// analyst-archetype v0.1.0: one fetched plugin pinned at a ref, two built-ins it turns on,
// and a required config_inputs prompt. A non-protoLabsAI URL answers `trusted: false` → the ack.
export function archetypeFromUrl(url, ref) {
  const source = url.replace(/^https:\/\//, "").replace(/\.git$/, "").replace(/\/$/, "");
  return {
    id: "analyst-archetype",
    archetype: {
      id: "analyst-archetype", label: "Analyst", icon: "ChartColumn",
      blurb: "Answers questions from your own data files with SQL and a live chart.",
      bundle: url, soul: "# Identity\n\nI am a data analyst.", tier: "standard",
      requires: [], requires_tools: ["data_query", "data_chart"],
      ...(ref ? { ref } : {}),
    },
    bundle: {
      kind: "bundle", id: "analyst-archetype", name: "Analyst",
      description: "A read-only data analyst over the folders you allow.",
      enabled: ["data", "artifact", "notes"],
      members: [
        { id: "data", builtin: false, ref: "v0.1.0", url: "https://github.com/protoLabsAI/data-plugin", name: "Data", version: "0.1.0", description: "SQL over CSV / Parquet / Excel / SQLite, plus charts.", skills: [{ name: "analyze", description: "Answer a question from data" }] },
        { id: "artifact", builtin: true, name: "Artifact", version: "0.4.0", description: "Publish charts and reports as artifacts." },
        { id: "notes", builtin: true, name: "Notes", version: "0.6.0", description: "Markdown notes beside chat." },
      ],
      mcp: [],
      secrets: [],
      config_inputs: [
        { key: "data.data_dirs", label: "Data folders", type: "path", required: true, help: "Only these folders are readable." },
      ],
    },
    trusted: source.toLowerCase().startsWith("github.com/protolabsai/"), // official org → no ack
    source,
  };
}

// GET /api/archetypes/{id}/preview — the read-only bundle peek (#2041). product-archetype
// asks for a GitHub MCP server (needs a token) + a standalone Brave secret, so it exercises
// the enriched preview dialog AND the new-agent Configure step's SOFT gate (skip → env).
// project-manager declares `config_inputs` (#2934): two hard-required answers (a repo path
// + a coding delegate), an optional string, and a defaulted boolean — the HARD gate.
// Code-free ids return bundle:null.
export const ARCHETYPE_PREVIEWS = {
  "product-archetype": {
    id: "product-archetype",
    bundle: {
      kind: "bundle",
      id: "product-archetype",
      name: "Product Manager",
      description: "Research, strategy, and specs.",
      enabled: ["github"],
      members: [
        {
          id: "github",
          builtin: false,
          ref: "v1.2.0",
          name: "GitHub",
          version: "1.2.0",
          description: "GitHub issues + PR tools.",
          skills: [{ name: "pr-review", description: "Review a pull request" }],
        },
      ],
      mcp: [
        {
          id: "github",
          name: "GitHub",
          category: "Dev",
          tagline: "GitHub issues + PRs over MCP.",
          requires: "token",
          template: {
            name: "github",
            transport: "stdio",
            command: "npx",
            args: ["-y", "@modelcontextprotocol/server-github"],
            env: { GITHUB_PERSONAL_ACCESS_TOKEN: "${github_token}" },
          },
          inputs: [
            { key: "github_token", label: "GitHub token", placeholder: "ghp_…", secret: true, required: true },
          ],
        },
      ],
      secrets: [{ key: "BRAVE_API_KEY", label: "Brave API key", placeholder: "brv_…", secret: true, required: false }],
    },
  },
  "project-manager": {
    id: "project-manager",
    bundle: {
      kind: "bundle",
      id: "project-manager-archetype",
      name: "Project Manager",
      description: "Single-repo project manager over a board of coding agents.",
      enabled: ["github", "project-board"],
      members: [
        { id: "github", builtin: false, ref: "v0.5.0", name: "GitHub", version: "0.5.0", description: "GitHub issues + PR tools.", skills: [] },
        { id: "project-board", builtin: false, ref: "v0.41.4", name: "Project Board", version: "0.41.4", description: "A board of coding agents.", skills: [] },
      ],
      mcp: [],
      secrets: [],
      config_inputs: [
        // `help` (optional) is the explanation line under the field — the label stays short.
        { key: "project_board.repo", label: "Repository path", type: "path", required: true, help: "The local checkout this board manages — registered as a project." },
        { key: "project_board.coder", label: "Coding delegate", type: "delegate", required: true },
        { key: "project_board.default_branch", label: "Default branch", type: "string", required: false },
        { key: "project_board.auto_merge", label: "Auto-merge green PRs", type: "boolean", default: false, help: "Off = the board stops at review; you merge." },
      ],
    },
  },
};

export const WORKFLOWS = [
  {
    name: "research-and-brief",
    description: "Research a topic, then write a brief.",
    inputs: [
      { name: "topic", required: true },
      { name: "depth", required: false, default: "deep" },
    ],
    steps: [
      { id: "gather", subagent: "researcher", depends_on: [] },
      { id: "brief", subagent: "researcher", depends_on: ["gather"] },
    ],
  },
];

export const WORKFLOW_RUN_RESULT = {
  output: "## Brief on AI\n\nKey findings…",
  steps: {
    gather: "raw research notes",
    brief: "## Brief on AI\n\nKey findings…",
  },
  failed: [],
};

// The Studio's detached-run record (#2829): POST /{name}/start returns the run_id,
// GET /runs/{run_id} serves this — terminal immediately so the timeline renders
// its done state without the e2e having to poll through intermediate states.
export const WORKFLOW_RUN_RECORD = {
  run_id: "run-e2e-1",
  recipe_name: "research-and-brief",
  inputs: { topic: "AI" },
  steps: [
    { id: "gather", subagent: "researcher", depends_on: [] },
    { id: "brief", subagent: "researcher", depends_on: ["gather"] },
  ],
  step_outputs: {
    gather: "raw research notes",
    brief: "## Brief on AI\n\nKey findings…",
  },
  step_meta: {
    gather: { status: "done", started_at: "2026-05-30T12:00:00Z", finished_at: "2026-05-30T12:00:03Z", seconds: 3.2 },
    brief: { status: "done", started_at: "2026-05-30T12:00:03Z", finished_at: "2026-05-30T12:00:08Z", seconds: 5.1 },
  },
  status: "done",
  pending_step: null,
  created_at: "2026-05-30T12:00:00Z",
  updated_at: "2026-05-30T12:00:08Z",
  output: "## Brief on AI\n\nKey findings…",
  failed: [],
  degraded: [],
};

// GET /runs/all — the History list's summaries.
export const WORKFLOW_RUN_SUMMARIES = [
  {
    run_id: "run-e2e-1",
    recipe_name: "research-and-brief",
    status: "done",
    pending_step: null,
    created_at: "2026-05-30T12:00:00Z",
    updated_at: "2026-05-30T12:00:08Z",
    steps_total: 2,
    steps_done: 2,
    failed: [],
  },
];

// GET /{name}/recipe — the FULL document the builder loads to EDIT.
export const WORKFLOW_RECIPE_FULL = {
  name: "research-and-brief",
  description: "Research a topic, then write a brief.",
  version: 1,
  inputs: [
    { name: "topic", required: true },
    { name: "depth", required: false, default: "deep" },
  ],
  steps: [
    { id: "gather", subagent: "researcher", prompt: "Research {{inputs.topic}} ({{inputs.depth}})" },
    { id: "brief", subagent: "researcher", depends_on: ["gather"], prompt: "Write a brief from:\n{{steps.gather.output}}" },
  ],
  output: "{{steps.brief.output}}",
};

export const SLASH_COMMANDS = [
  { name: "goal", description: "Set a goal for this session", usage: "/goal <condition>" },
  { name: "clear", description: "Clear the conversation", usage: "/clear" },
  // Workflows surface as slash commands too (ADR 0002) — server lists them.
  { name: "research-and-brief", description: "Research a topic, then write a brief.", usage: "/research-and-brief <topic> [depth]" },
  // A user-facing SKILL (ADR 0052). Unlike a workflow it runs nothing: the server rewrites
  // the message on the next SEND, which is why the ⌘K row for one drafts into the composer
  // instead of executing (#3292). `kind` is what the resolver stamps and what tells the two
  // apart.
  { name: "triage", description: "Triage an incoming report.", usage: "/triage <report>", kind: "skill" },
];

export const SCHEDULER_JOBS = {
  backend: "local",
  jobs: [
    {
      id: "job-1",
      prompt:
        "Summarize overnight activity across all repos, then post the digest to the team channel and open issues for anything that needs follow-up before standup.",
      schedule: "0 9 * * *",
      agent_name: "protoAgent",
      enabled: true,
      next_fire: "2026-05-30T09:00:00Z",
      timezone: "America/Chicago",
    },
    {
      // A UTC job (no timezone) stored with a leading-zero cron hour — the two edit-dialog
      // regressions from the #2439 review: editing must not adopt the local zone, and the
      // builder's cosmetic re-format of "0 09" must not count as an edit.
      id: "job-2",
      prompt: "Rotate the weekly digest cache.",
      schedule: "0 09 * * *",
      agent_name: "protoAgent",
      enabled: true,
      next_fire: "2026-05-31T09:00:00Z",
    },
    {
      // A one-off already in the past — the builder can't validate it, but prompt/timezone
      // edits must still be possible: an untouched schedule saves the stored string, so
      // builder validity must not lock the whole job (#2439 review round 3).
      id: "job-3",
      prompt: "One-off: compile the launch retrospective.",
      schedule: "2026-05-01T09:00:00Z",
      agent_name: "protoAgent",
      enabled: true,
    },
  ],
};

export const GOALS = {
  enabled: true,
  goals: [
    {
      session_id: "operator-default",
      condition: "All tests pass",
      status: "active",
      verifier: { type: "command", command: "pytest -q" },
      // Completion contract (ADR 0073) — surfaced read-back in the detail drawer.
      outcome: "The suite is green on main",
      constraints: ["no new network calls", "public API unchanged"],
      boundaries: ["graph/goals/"],
      stop_when: "the fix needs a schema migration",
      iteration: 1,
      max_iterations: 6,
      no_progress_streak: 0,
      last_reason: "3 tests still failing",
      history: [
        { iteration: 1, at: 1751000100, status: "continue", reason: "2 tests still failing" },
      ],
      started_at: 1751000000,
    },
  ],
};

// The durable plan artifact (`.plan.md`, ADR 0079) the goal detail route serves alongside
// the fixture goal — markdown, rendered in the drawer.
export const GOAL_PLAN = [
  "# Plan",
  "",
  "## Tried",
  "- Ran the suite; 3 failures in `test_goal_controller`.",
  "",
  "## Next",
  "1. Fix the no-progress streak assertion.",
  "2. Re-run `pytest -q`.",
].join("\n");

// Watches (ADR 0067) — varied statuses so the Work overview card renders an active
// count, a met-today pulse fragment, and tinted status badges. Times are epoch SECONDS.
/** The watches roster, with every timestamp relative to `nowMs` — built PER REQUEST.
 *
 * Never at module load. The mock server is one long-lived process, so a constant
 * computed at import drifts from the browser's clock for as long as the run lasts: the
 * panel's "expires in 2h" decays toward 1h, and once a real midnight falls between the
 * import and the render, "met today" is simply gone. That is not hypothetical —
 * work-overview.spec.ts went red at 00:02Z with 389 other specs passing, and the
 * previous fix (clamping the offset into "today") could not help, because the day it
 * clamped into was the day the module loaded, not the day the assertion runs.
 *
 * A spec pins both ends by sending `x-e2e-now` (see `nowFor` in mock-server.mjs) and
 * setting the page clock to the same instant; without the header this is request time,
 * which leaves only the response→render gap (milliseconds).
 */
export function buildWatches(nowMs = Date.now()) {
  const nowSec = Math.floor(nowMs / 1000);
  const dayStartSec = Math.floor(new Date(nowMs).setHours(0, 0, 0, 0) / 1000);
  // Mirror the controller's write order: the met path sets `finished_at` and skips the
  // `last_checked` update, so a finished watch's last_checked is the PREVIOUS check.
  // "met today" derives from finished_at on the LOCAL day of the render, so the offset is
  // clamped into that day — in the first 10 minutes after local midnight a bare
  // `now - 600` lands on yesterday and the pulse fragment vanishes.
  const metAtSec = Math.max(nowSec - 600, dayStartSec);
  return {
    enabled: true,
    watches: [
      {
        id: "watch-1",
        condition: "CI is green on main",
        status: "active",
        verifier: { type: "llm" },
        last_checked: nowSec - 120,
        // Lifetime knobs (ADR 0067 / #2325) so the panel's meta line is exercised.
        // Relative to now so the rendered spans stay stable whenever the suite runs.
        // Deliberately on the EXISTING active watch rather than a new row — an extra
        // watch would shift the card's badge count and pulse, which other assertions in
        // work-overview pin.
        interval_s: 1800,
        deadline: nowSec + 7200,
        stall_after: 3,
      },
      {
        id: "watch-2",
        condition: "The staging deploy finishes",
        status: "met",
        verifier: { type: "llm" },
        last_checked: metAtSec - 300,
        finished_at: metAtSec,
        // Knobs deliberately SET on a terminal watch: the panel must suppress them (a met
        // watch has nothing left to expire), so the spec proves suppression rather than
        // just the absence of data.
        interval_s: 600,
        stall_after: 2,
      },
      {
        id: "watch-3",
        condition: "Inbox zero before Friday",
        status: "expired",
        verifier: { type: "llm" },
        last_checked: nowSec - 7500,
        finished_at: nowSec - 7200,
      },
    ],
  };
}

export const NOTES_WORKSPACE = {
  version: 1,
  workspaceVersion: 1,
  activeTabId: "tab-1",
  tabOrder: ["tab-1"],
  tabs: {
    "tab-1": {
      id: "tab-1",
      name: "Notes",
      content: "e2e note",
      permissions: { agentRead: true, agentWrite: true },
      metadata: {},
    },
  },
};

// Settings schema the Settings surface renders. Exercises every input type
// plus a restart-flagged field.
// Each field carries the ADR 0047 cascade tags: `scope` (where a "save to default"
// edit is written — "agent" leaf or the box-shared "host" file) and `source` (where
// the live value came from — "agent" set / "host" inherited / "default" App default).
export const SETTINGS_SCHEMA = [
  {
    section: "Model",
    category: "Model",
    fields: [
      // model.name is host-scoped + inherited from the host layer (inheritance badge). Its
      // Primary model options are QUALIFIED and span every connection (options_source
      // "slot_models", ADR 0106). `model.provider` / `model.api_base` / `model.api_key`
      // are deliberately absent: they are `ui_hidden` in the real schema now — Settings ▸
      // Model ▸ Connections owns endpoints and keys — so a fixture that still served them
      // would be testing a page the backend cannot produce. The "Get models" action they
      // fed is gone with them.
      { key: "model.name", label: "Primary model", type: "select", section: "Model", restart: false, description: "", options: ["prod-gateway:protolabs/reasoning", "prod-gateway:protolabs/fast", "local-vllm:qwen3-32b"], options_source: "slot_models", value: "prod-gateway:protolabs/reasoning", default: "prod-gateway:protolabs/reasoning", scope: "host", source: "host" },
      // host-scoped but overridden in this agent (overridden-here badge + reset link).
      { key: "model.temperature", label: "Temperature", type: "number", section: "Model", restart: false, description: "", options: [], value: 0.2, default: 0.2, minimum: 0, maximum: 2, scope: "host", source: "agent" },
    ],
  },
  {
    // Favorite models (#1957) — the /model quick-switch pins. PINNED ORDER deliberately
    // REVERSES the gateway options order, so an e2e can prove the picker is favorites-driven
    // (cards fast-first) and exercise the up/down reorder buttons (a 2-item ordered list).
    section: "Favorite models",
    category: "Model",
    fields: [
      { key: "model.favorites", label: "Favorites", type: "string_list", section: "Favorite models", restart: false, description: "Pinned go-to models for the chat /model quick-switch.", options: ["protolabs/reasoning", "protolabs/fast"], options_source: "models", value: ["protolabs/fast", "protolabs/reasoning"], default: [], scope: "agent", source: "agent" },
    ],
  },
  {
    section: "Routing",
    category: "Model",
    fields: [
      // App default (inherited-from-default badge).
      { key: "routing.aux_model", label: "Auxiliary (fast) model", type: "string", section: "Routing", restart: false, description: "Cheap alias for aux calls.", options: [], value: "protolabs/fast", default: "", scope: "host", source: "default" },
      // a plain per-agent setting — no badge.
      { key: "routing.fallback_models", label: "Fallback models", type: "string_list", section: "Routing", restart: false, description: "", options: [], value: [], default: [], scope: "agent", source: "agent" },
    ],
  },
  {
    section: "Compaction",
    category: "Behavior",
    fields: [
      { key: "compaction.enabled", label: "Enable compaction", type: "bool", section: "Compaction", restart: false, description: "", options: [], value: true, default: true, scope: "host", source: "host" },
    ],
  },
  {
    section: "Background",
    category: "Behavior",
    fields: [
      { key: "background.retention_days", label: "Finished job retention (days)", type: "number", section: "Background", restart: true, description: "", options: [], value: 0, default: 0, minimum: 0, scope: "agent", source: "agent" },
    ],
  },
  {
    section: "Runtime",
    category: "Box",
    fields: [
      { key: "runtime.autostart_on_boot", label: "Start this agent when you sign in", type: "bool", section: "Runtime", restart: true, description: "Start this agent when you sign in to this computer.", info: "Installs or removes a macOS LaunchAgent.", options: [], value: false, default: false, scope: "agent", source: "agent" },
    ],
  },
  // The per-agent run_command controls + the operator tool denylist — edited via the
  // Tools panel's QuickSetting chips (no generic Capabilities panel renders these).
  {
    section: "Filesystem",
    category: "Capabilities",
    fields: [
      { key: "filesystem.enabled", label: "Filesystem tools", type: "bool", section: "Filesystem", restart: false, description: "", options: [], value: true, default: true, scope: "agent", source: "agent" },
      { key: "filesystem.allow_run", label: "Allow shell commands", type: "bool", section: "Filesystem", restart: false, description: "", options: [], value: true, default: true, scope: "agent", source: "agent", depends_on: { key: "filesystem.enabled" } },
      { key: "filesystem.run_requires_approval", label: "Require approval per command", type: "bool", section: "Filesystem", restart: false, description: "", options: [], value: true, default: true, scope: "agent", source: "agent", depends_on: { key: "filesystem.allow_run" } },
      { key: "filesystem.bypass_allowed", label: "Allow /bypass", type: "bool", section: "Filesystem", restart: false, description: "", options: [], value: true, default: true, scope: "agent", source: "agent", depends_on: { key: "filesystem.run_requires_approval" } },
      { key: "filesystem.run_auto_approve", label: "Commands that skip approval", type: "string_list", section: "Filesystem", restart: false, description: "", options: [], value: [], default: [], scope: "agent", source: "agent", depends_on: { key: "filesystem.run_requires_approval" } },
      { key: "filesystem.code_pane", label: "Code pane", type: "bool", section: "Filesystem", restart: false, description: "", options: [], value: false, default: false, scope: "agent", source: "default", depends_on: { key: "filesystem.enabled" } },
    ],
  },
  {
    section: "Tools",
    category: "Capabilities",
    fields: [
      { key: "tools.disabled", label: "Turned-off tools", type: "string_list", section: "Tools", restart: false, description: "", options: [], value: [], default: [], scope: "agent", source: "agent" },
    ],
  },
  // A plugin-contributed group (ADR 0019/0059) — tagged with plugin_id so the
  // Plugins surface folds it into the "Demo Plugin" Installed row (Configure).
  {
    section: "Demo Plugin",
    category: "Plugins",
    plugin_id: "demo",
    fields: [
      { key: "demo.greeting", label: "Greeting", type: "string", section: "Demo Plugin", restart: false, description: "Shown by the demo tool.", options: [], value: "hello", default: "hello", scope: "agent", source: "agent" },
      // A `multiple: true` path setting (the data plugin's "Data folders" shape) — the legacy
      // comma-separated value must load as one row per folder.
      { key: "demo.data_dirs", label: "Data folders", type: "path", path_kind: "dir", multiple: true, section: "Demo Plugin", restart: false, description: "Folders the demo reads.", options: [], value: "/home/op/Documents, /srv/data", default: "", scope: "agent", source: "agent" },
    ],
  },
  {
    // Box ▸ Telemetry's contextual controls (#3032). Keep the scopes honest: the
    // box-shared telemetry/prompt policy and per-agent fleet export must never share
    // one QuickSetting write.
    section: "Telemetry",
    category: "Box",
    fields: [
      { key: "telemetry.fleet_trace_export", label: "Fleet trace export", type: "bool", section: "Telemetry", restart: true, description: "", options: [], value: false, default: false, scope: "agent", source: "agent" },
      { key: "telemetry.enabled", label: "Store telemetry locally", type: "bool", section: "Telemetry", restart: true, description: "", options: [], value: true, default: true, scope: "host", source: "host" },
      { key: "telemetry.retention_days", label: "Telemetry retention (days)", type: "number", section: "Telemetry", restart: true, description: "", options: [], value: 90, default: 90, minimum: 0, scope: "host", source: "host" },
      { key: "prompts.capture", label: "Capture system prompts", type: "bool", section: "Telemetry", restart: true, description: "", options: [], value: true, default: true, scope: "host", source: "host" },
      { key: "prompts.retention_days", label: "Prompt retention (days)", type: "number", section: "Telemetry", restart: true, description: "", options: [], value: 30, default: 30, minimum: 0, scope: "host", source: "host" },
      { key: "prompts.max_calls", label: "Prompt retention (calls)", type: "number", section: "Telemetry", restart: true, description: "", options: [], value: 5000, default: 5000, minimum: 0, scope: "host", source: "host" },
    ],
  },
  {
    // Langfuse tracing (#3017) — its own "Observability" category / sidenav section, in the
    // AGENT group. Agent-scoped on purpose: these are per-agent credentials, and the Box group
    // (where the telemetry rollup lives) is host-console-only, so a fleet member could never
    // reach them there. depends_on keeps the host + key pair folded until the toggle is on.
    section: "Tracing",
    category: "Observability",
    fields: [
      { key: "tracing.enabled", label: "Send traces to Langfuse", type: "bool", section: "Tracing", restart: true, description: "Emit the per-turn trace tree to Langfuse.", options: [], value: false, default: false, scope: "agent", source: "agent" },
      { key: "tracing.host", label: "Langfuse host", type: "string", section: "Tracing", restart: true, description: "", options: [], value: "", default: "", scope: "agent", source: "agent", depends_on: { key: "tracing.enabled" } },
      { key: "tracing.public_key", label: "Langfuse public key", type: "secret", section: "Tracing", restart: true, description: "Stored in secrets.yaml, never echoed back.", options: [], value: "", is_set: false, scope: "agent", source: "agent", depends_on: { key: "tracing.enabled" } },
      { key: "tracing.secret_key", label: "Langfuse secret key", type: "secret", section: "Tracing", restart: true, description: "Stored in secrets.yaml, never echoed back.", options: [], value: "", is_set: false, scope: "agent", source: "agent", depends_on: { key: "tracing.enabled" } },
    ],
  },
  {
    // External secrets manager (ADR 0080) — its own "Secrets" category / sidenav section.
    section: "Secrets manager",
    category: "Secrets",
    fields: [
      { key: "secrets_manager.enabled", label: "Pull secrets from a manager", type: "bool", section: "Secrets manager", restart: false, description: "", options: [], value: true, default: false, scope: "agent", source: "agent" },
      { key: "secrets_manager.host", label: "Server URL", type: "string", section: "Secrets manager", restart: false, description: "", options: [], value: "https://us.infisical.com", default: "https://us.infisical.com", scope: "agent", source: "agent", depends_on: { key: "secrets_manager.enabled" } },
      { key: "secrets_manager.project_id", label: "Project ID", type: "string", section: "Secrets manager", restart: false, description: "", options: [], value: "proj-1", default: "", scope: "agent", source: "agent", depends_on: { key: "secrets_manager.enabled" } },
      { key: "secrets_manager.client_secret", label: "Machine identity client secret", type: "secret", section: "Secrets manager", restart: false, description: "Saved in local secret storage and never shown back. You can set it as an environment variable instead. This ID and secret are the only secrets that must stay on this computer. Everything else can live in Infisical.", info: "Stored in secrets.yaml. Environment variable: INFISICAL_CLIENT_SECRET.", options: [], value: "", is_set: true, scope: "agent", source: "agent", depends_on: { key: "secrets_manager.enabled" } },
    ],
  },
];

// External secrets manager (ADR 0080) — GET /api/secrets/status. Sync (POST) answers
// with one more owned var (ROTATED_KEY) so the e2e can observe a reconcile.
export const SECRETS_STATUS = {
  enabled: true,
  provider: "infisical",
  host: "https://us.infisical.com",
  project_id: "proj-1",
  environment: "prod",
  path: "/",
  ok: true,
  error: "",
  error_kind: "",
  fetched_at: "2026-07-12T00:00:00+00:00",
  applied: 2,
  shadowed: [],
  refresh_seconds: 300,
  vars: ["DISCORD_BOT_TOKEN", "OPENAI_API_KEY"],
};

/** The model list a freshly-probed gateway returns from POST /api/config/models (#1386) — a
 *  DIFFERENT set than model.name's saved options, so the e2e can prove "Get models" refreshes
 *  the dropdown with the new provider's models. */
export const GATEWAY_MODELS = ["protolabs/smart", "protolabs/micro", "protolabs/nano"];

/** What the same probe returns when the FORM's provider is anthropic-oauth (#2518) — the
 *  subscription account's models, disjoint from every gateway id above. */
export const CLAUDE_MODELS = ["claude-opus-4-5", "claude-sonnet-4-5"];

/** restart_required for a flat updates payload, per the schema. */
export function settingsRestartRequired(updates) {
  const flagged = new Set();
  for (const g of SETTINGS_SCHEMA) for (const f of g.fields) if (f.restart) flagged.add(f.key);
  return Object.keys(updates || {}).filter((k) => flagged.has(k));
}

const MARKDOWN_ANSWER = [
  "## Summary",
  "",
  "Here are the **key** findings:",
  "",
  "- First point",
  "- Second point",
  "",
  "```js",
  "const x = 1;",
  "```",
].join("\n");

// A full-surface markdown smoke doc — exercises EVERY construct the chat renderer must
// handle so we can eyeball the whole brand/style surface in one turn (and feed concrete
// gaps to protoContent#297/#298). Kept in sync with scratch markdown-smoke.md.
const MARKDOWN_SMOKE_ANSWER = [
  "# H1 — Markdown smoke test",
  "",
  "## H2 heading",
  "### H3 heading",
  "",
  "A paragraph with **bold**, *italic*, `inline code`, ~~strike~~, and a [link](https://example.com).",
  "",
  // An inline image on the production shape — a server-relative signed /media URL
  // (data: URLs are stripped by the renderer's URL hardening) — so the DS MarkdownImage
  // chrome (#1960 action cluster + Lightbox) AND the mediaUrls rehype rewrite get e2e
  // coverage. The mock serves a 320×180 lavender PNG for any GET /media/*.
  "![a lavender rectangle](/media/e2e-image.png?sig=mock)",
  "",
  "> A blockquote.",
  "> > Nested blockquote.",
  "",
  "- Unordered item",
  "  - Nested item",
  "- Item with `code`",
  "",
  "1. Ordered item",
  "2. Second item",
  "",
  "- [ ] Open task",
  "- [x] Done task",
  "",
  "Inline math $E = mc^2$ and a block:",
  "",
  "$$a^2 + b^2 = c^2$$",
  "",
  // A MULTI-LINE fence — its rendered <pre> must keep each line on its own row (guards the
  // white-space:pre re-assertion in chat.css; a [data-streamdown] schema drift that drops it
  // collapses all four lines onto one forever-scrolling line — see markdown-smoke.spec.ts).
  "```ts",
  "function demo(items: string[]) {",
  "  if (items.length) {",
  "    return items.map((s) => s.trim());",
  "  }",
  "  return [];",
  "}",
  "export const add = (a: number, b: number): number => a + b;",
  "export const sub = (a: number, b: number): number => a - b;",
  "export const mul = (a: number, b: number): number => a * b;",
  "export const div = (a: number, b: number): number => a / b;",
  "```",
  "",
  "```mermaid",
  "flowchart LR",
  "  A[Start] --> B[End]",
  "```",
  "",
  "| Column A | Column B | Numeric |",
  "| -------- | -------- | ------: |",
  "| alpha    | first    |    1024 |",
  "| beta     | second   |    2048 |",
  "",
  "![alt text](https://example.com/image.png)",
  "",
  "---",
  "",
  "Final paragraph after a horizontal rule.",
].join("\n");

const DEFAULT_SEARCH_OUTPUT = [
  "8 result(s) for 'AI coding agents latest news':",
  "1. First Result — https://example.com/a",
  "   A snippet about coding agents.",
  "2. Second Result — https://example.com/b",
  "   Another snippet.",
].join("\n");

// The addressed delegate's reply, verbatim off the live wire that surfaced #3449
// (jobCoach's `a2a-tasks.db`, task 15561c12) — the answer whose two copies Josh saw.
const MENTION_ANSWER =
  "The current bundled Artifact plugin version is **`0.17.0`**.\n\n" +
  "It is no longer distributed as a standalone plugin release; it ships in-tree with " +
  "protoAgent at `plugins/artifact/`.";

// The ROOM's own copy about its own bounds (#3449). The catch-up window clipped on the
// DEFAULT caps (40 messages / 8000 chars), which is what an ordinary long chat does — the
// case that kept doubling while the claim was per-TURN instead of per-EXCHANGE.
const MENTION_ROOM_NOTE =
  "_Older messages were left out of the catch-up for @protoEngineer — the room since they " +
  "last spoke is longer than the window. Raise `room.catchup_max_messages` to widen it._";
// A failed address's line: composed by the server for the answer, and in NO bubble — the
// addressed member said nothing, so there is nothing to attribute to them.
const MENTION_FAILURE_LINE = "Delegate @protoEngineer failed: connection refused";

// Map a prompt keyword to a tool scenario so specs drive each renderer path.
// Each scenario's input is an object (rendered as key/value fields) and output
// matches the real starter-tool string format the per-tool renderer expects.
function scenarioFor(prompt) {
  const t = (prompt || "").toUpperCase();
  // artifact-ref (#3617): an artifact create/revise tool appends a pointer to the version it
  // wrote — a chip in the transcript that (live, desktop) opens the Artifact panel on it.
  // `ARTIFACTREF V<n>` points at v<n> of `art-chain`; `ARTIFACTREF GONE` at a deleted one.
  // The store it points into is artifact-chip.spec.ts's own (it routes /history + /refs).
  // Inline placement (ADR 0118 D2): the create tool wrote `placement="inline"`, so the
  // artifact-ref carries `inline: true` (+ a height hint) and the chip hosts the artifact's own
  // embed frame right in the transcript. Points at `art-inline` in artifact-inline.spec.ts's
  // own html store (it routes /history + /refs).
  if (t.includes("ARTIFACTREF INLINE")) {
    return {
      events: [
        { id: "art-i", name: "show_artifact", phase: "start", input: JSON.stringify({ kind: "html", placement: "inline", title: "Inline calc", code: "<html/>" }) },
        { id: "art-i", name: "show_artifact", phase: "end", output: "Created inline html artifact art-inline — showing in the transcript." },
      ],
      component: {
        component: "artifact-ref",
        props: { artifact_id: "art-inline", version: 1, versions_total: 1, title: "Inline calc", kind: "html", inline: true, height: 160 },
      },
      answer: "Here's the inline calculator.",
    };
  }
  // ARTIFACTREF STREAM (ADR 0118 D3 / S8c): an inline show_artifact whose `code` arrives LIVE as
  // tool-args-v1 slices BEFORE the tool ends — so the WorkBlock shows a sandboxed live PREVIEW
  // while the model writes, then hands over to the real inline frame once the artifact-ref lands.
  // Reasoning is included so the turn folds into the WorkBlock (where the spotlight preview lives).
  // Points at `art-inline` (artifact-streaming-preview.spec.ts routes its own html store). Pair
  // with "PARK THE TOOL" to hold the turn mid-tool so the preview is observable before the end.
  //
  // The tool START frame carries input "" — exactly as the real server does: it streams only the
  // `code` arg (server/turn_stream.py), leaving the call's full args (kind/placement/title) for a
  // second tool_start at model end. So the console has NOTHING to parse for placement while the
  // code streams, and the preview MUST come from the decoded buffer alone — the path the console
  // bug fixed in S8c broke by keying the preview on `input`. The kind rides the markup (html), the
  // handover reads the artifact-ref component below, not the args.
  // ARTIFACTREF STREAM NOREASON (#4121): the SAME streamed inline show_artifact as ARTIFACTREF
  // STREAM, but with NO reasoning part — the shape Claude on the OAuth lane emits (it sends no
  // thinking). foldPlan needs BOTH a tool call AND reasoning to fold, so this turn stays UNFOLDED:
  // it exercises the unfolded live-preview path in ChatMessageView, where the WorkBlock — and the
  // spotlight preview it used to host — never mount. Everything else matches ARTIFACTREF STREAM.
  // Checked BEFORE the plain ARTIFACTREF STREAM branch because this prompt also contains that
  // substring. Pair with "PARK THE TOOL" to hold the turn mid-tool so the preview is observable.
  if (t.includes("ARTIFACTREF STREAM NOREASON")) {
    return {
      events: [
        { id: "art-i", name: "show_artifact", phase: "start", input: "" },
        { id: "art-i", name: "show_artifact", phase: "end", output: "Created inline html artifact art-inline — showing in the transcript." },
      ],
      toolArgs: {
        id: "art-i",
        arg: "code",
        chunks: ['<style>#live{color:#09f}</style><div id="live">', "live preview ", "streaming…</div>"],
      },
      component: {
        component: "artifact-ref",
        props: { artifact_id: "art-inline", version: 1, versions_total: 1, title: "Streamed page", kind: "html", inline: true, height: 160 },
      },
      answer: "Here's the streamed page.",
    };
  }
  if (t.includes("ARTIFACTREF STREAM")) {
    return {
      reasoning: "Writing the page…",
      events: [
        { id: "art-i", name: "show_artifact", phase: "start", input: "" },
        { id: "art-i", name: "show_artifact", phase: "end", output: "Created inline html artifact art-inline — showing in the transcript." },
      ],
      // The first slice closes a <style>, so the preview gate opens at once (never flashes unstyled).
      toolArgs: {
        id: "art-i",
        arg: "code",
        chunks: ['<style>#live{color:#09f}</style><div id="live">', "live preview ", "streaming…</div>"],
      },
      component: {
        component: "artifact-ref",
        props: { artifact_id: "art-inline", version: 1, versions_total: 1, title: "Streamed page", kind: "html", inline: true, height: 160 },
      },
      answer: "Here's the streamed page.",
    };
  }
  const artRef = t.match(/ARTIFACTREF (GONE|V(\d+))/);
  if (artRef) {
    const gone = artRef[1] === "GONE";
    const version = gone ? 1 : Number(artRef[2]);
    const id = gone ? "art-deleted" : "art-chain";
    return {
      events: [
        { id: "art-1", name: "rewrite_artifact", phase: "start", input: JSON.stringify({ artifact_id: id, code: "<svg/>" }) },
        { id: "art-1", name: "rewrite_artifact", phase: "end", output: `Rewrote artifact ${id} → version ${version}.` },
      ],
      component: {
        component: "artifact-ref",
        props: { artifact_id: id, version, versions_total: version, title: "Signal chart", kind: "svg" },
      },
      answer: `Revised the chart (v${version}).`,
    };
  }
  // MERMAID_LINKS (ADR 0038 amendment): show_artifact creates a code-linked mermaid sequence
  // diagram — `art-links` in artifact-code-links.spec.ts's own store (it routes /history) —
  // and leaves an artifact-ref chip that (live, desktop) opens the Artifact panel on it.
  if (t.includes("MERMAID_LINKS"))
    return {
      events: [
        {
          id: "mm-1",
          name: "show_artifact",
          phase: "start",
          input: JSON.stringify({ kind: "mermaid", title: "authorize() flow", code: "sequenceDiagram" }),
        },
        {
          id: "mm-1",
          name: "show_artifact",
          phase: "end",
          output: "Created mermaid artifact art-links — now showing in the Artifact panel.\nLinked 3 diagram element(s) to code.",
        },
      ],
      component: {
        component: "artifact-ref",
        props: { artifact_id: "art-links", version: 1, versions_total: 1, title: "authorize() flow", kind: "mermaid" },
      },
      answer: "Here's the request flow — click a message to see its code.",
    };
  // code-ref edge states (ADR 0112): a secret-like path (403), a vanished file (404), a binary.
  // …and a 20k-line file (virtualized, plain past the highlight cap) pointed deep inside.
  for (const [key, path, line] of [
    ["SHOWSECRET", ".env", 1],
    ["SHOWGONE", "src/gone.ts", 1],
    ["SHOWBINARY", "assets/logo.png", 1],
    ["SHOWHUGE45", "src/huge45.ts", 30000],
    ["SHOWHUGE", "src/huge.ts", 15000],
    ["SHOWALIAS", "lib-link/server.ts", 23],
    ["SHOWDIR", "src", 1],
    ["SHOWMINIFIED", "src/minified.js", 2],
  ]) {
    if (t.includes(key))
      return {
        events: [],
        component: { component: "code-ref", props: { project: "app", path, line } },
        answer: `Pointed at ${path}.`,
      };
  }
  if (t.includes("SHOWCODE"))
    // show_code (ADR 0112): the tool emits a `code-ref` component-v1 part — a chip in the
    // transcript that (on the LIVE stream, desktop) also opens the code pane at the range.
    return {
      events: [
        {
          id: "code-1",
          name: "show_code",
          phase: "start",
          input: JSON.stringify({ project: "app", path: "src/server.ts", line: 23, end_line: 29 }),
        },
        { id: "code-1", name: "show_code", phase: "end", output: "Showing app/src/server.ts:23-29 to the operator." },
      ],
      component: {
        component: "code-ref",
        props: {
          project: "app",
          path: "src/server.ts",
          line: 23,
          end_line: 29,
          note: "The token check is constant-time now: a length mismatch bails early, then every byte is XOR-folded.",
        },
      },
      answer: "Here's the auth check I changed.",
    };
  if (t.includes("FOLLOWREAD"))
    // Follow mode (ADR 0112): completed read_file calls move the pane when follow is ON.
    return {
      events: [
        {
          id: "fr-1",
          name: "read_file",
          phase: "start",
          input: JSON.stringify({ project: "app", path: "src/big.ts", offset: 2400, limit: 20 }),
        },
        {
          id: "fr-1",
          name: "read_file",
          phase: "end",
          output: "export const row2400 = 2400; // generated row 2400\n… (showing lines 2400-2419 of 3000)",
        },
      ],
      answer: "Read the generated rows.",
    };
  if (t.includes("READBIG"))
    // A read_file with NO offset — its path link carries no line, so the pane opens at the top.
    return {
      name: "read_file",
      input: { project: "app", path: "src/big.ts" },
      output: "export const row1 = 1; // generated row 1",
      answer: "Read the whole file.",
    };
  if (t.includes("READFILE"))
    // A plain read_file result — its path renders as a link (pane by default, ⌘-click editor).
    return {
      name: "read_file",
      input: { project: "app", path: "src/server.ts", offset: 34, limit: 12 },
      output: "export async function handle(req, res, token) {\n  if (!authorize(req, token)) {",
      answer: "That's the request handler.",
    };
  if (t.includes("DELEGATE_BG"))
    // A BACKGROUND delegate_to: the server emits ONE outgoing-ask room frame carrying the
    // lead's summary, the full brief and the job id — no tool card, no reply (that arrives
    // later through the background drain, #3051).
    return {
      events: [],
      room: [
        {
          addressed_to: "sonnet",
          text: DELEGATE_BRIEF,
          summary: "Land PR #13 and close #12",
          background: true,
          job_id: "bg-4109c71161eb",
          ok: true,
        },
      ],
      answer: "Started it — sonnet will report back.",
    };
  if (t.includes("HITL_OUTSIDE_ROOT"))
    // register_local_project on a folder OUTSIDE onboarding.root: an approval with its
    // OWN choices (the server binds each allow value to the folder's realpath) and
    // session_allow:false — the console must render exactly these buttons and never
    // offer "Approve & don't ask again" (it would move the fence for good).
    return {
      events: [],
      answer: "That folder is outside the onboarding root — asking you first.",
      hitl: {
        kind: "approval",
        title: "Allow access to a folder outside the onboarding root?",
        detail:
          "Folder:     /Users/op/dev/mundamanager\nRepository: git checkout, origin git@github.com:acme/munda.git\n" +
          "Name:       'mundamanager'\nAgent asks: read-only\nOutside:    onboarding root ~/code",
        tool: "register_local_project",
        path: "/Users/op/dev/mundamanager",
        session_allow: false,
        options: [
          { value: "allow-read-only@0123456789ab", label: "Allow read-only", kind: "allow_once", primary: true },
          { value: "allow-read-write@0123456789ab", label: "Allow read-write", kind: "allow_once" },
          { value: "deny", label: "Deny", kind: "reject_once" },
        ],
      },
    };
  if (t.includes("HITL_ASK"))
    // ask_human free-text interrupt: the turn parks input-required with a hitl-v1
    // DataPart carrying a plain `question` — the console shows the floating
    // free-text card (#1973). No tool frames; the terminal artifact text is the
    // agent's lead-in, then the final frame is `input-required` instead of
    // `completed` (see buildFrames).
    return {
      events: [],
      answer: "I need one detail before I continue.",
      hitl: { question: "Which environment should I deploy to — staging or production?" },
    };
  if (t.includes("HITL_PLAN"))
    // B4: a one-question choice form (request_user_input). The answer must read as what the
    // operator picked ("Plan: Plan C"), never the raw JSON the graph resumes with.
    return {
      events: [],
      answer: "Which plan do you want?",
      hitl: {
        kind: "form",
        title: "Pick a plan",
        steps: [
          {
            schema: {
              type: "object",
              required: ["plan"],
              properties: {
                plan: {
                  type: "string",
                  title: "Plan",
                  oneOf: [
                    { const: "A", title: "Plan A" },
                    { const: "B", title: "Plan B" },
                    { const: "C", title: "Plan C" },
                  ],
                },
              },
            },
          },
        ],
      },
    };
  if (t.includes("HITL_FORM_PREFILL"))
    // #1978: an agent form whose schemas carry `default`s — the card opens prefilled
    // (a default IS an answer, so required-with-default doesn't gate), the proposed
    // choice card is selected AND focused, and confirming untouched returns the
    // proposal. Matched BEFORE the bare HITL_FORM (substring).
    return {
      events: [],
      answer: "Confirm the deployment plan.",
      hitl: {
        kind: "form",
        title: "Confirm deployment",
        description: "I propose these settings — adjust anything, or just confirm.",
        steps: [
          {
            schema: {
              type: "object",
              required: ["environment", "strategy"],
              properties: {
                environment: { type: "string", title: "Environment", default: "staging" },
                strategy: {
                  type: "string",
                  title: "Strategy",
                  default: "rolling",
                  oneOf: [
                    { const: "blue-green", title: "Blue/green", description: "Swap whole environments" },
                    { const: "rolling", title: "Rolling", description: "Gradual, zero-downtime" },
                  ],
                },
              },
            },
          },
        ],
      },
    };
  if (t.includes("HITL_FORM"))
    // request_user_input structured interrupt: a two-step wizard (required text
    // input, then an optional confirm) — exercises the stepper + Back/Next path
    // in the floating card.
    return {
      events: [],
      answer: "I need a couple of details before I continue.",
      hitl: {
        kind: "form",
        title: "Deployment details",
        description: "Tell me where and how to deploy.",
        steps: [
          {
            title: "Target",
            schema: {
              type: "object",
              properties: { environment: { type: "string", title: "Environment" } },
              required: ["environment"],
            },
          },
          {
            title: "Confirm",
            schema: {
              type: "object",
              properties: { dry_run: { type: "boolean", title: "Dry run first" } },
            },
          },
        ],
      },
    };
  if (t.includes("@LONGROOM"))
    // The SAME addressed turn in a long chat (#3449 B). The catch-up window truncated on
    // DEFAULT caps, so the answer carries the room's note as well as the reply — and the
    // note is in NO bubble. The server claims the reply per-exchange anyway and sends the
    // note as its own `note: true` frame, so the console can render every word of the
    // answer exactly once. Claiming per TURN dropped the claim here and doubled the reply.
    return {
      events: [
        { id: "mention:protoEngineer", name: "@protoEngineer", phase: "start", input: "what ver?" },
        { id: "mention:protoEngineer", name: "@protoEngineer", phase: "end", output: "1 replied" },
      ],
      room: [
        { author: "protoEngineer", from: "operator", text: MENTION_ANSWER, ok: true, catchup: 12, truncated: true, in_answer: true },
        { note: true, from: "room", text: MENTION_ROOM_NOTE, ok: true },
      ],
      answer: `${MENTION_ANSWER}\n\n${MENTION_ROOM_NOTE}`,
    };
  if (t.includes("FORKCLAIM"))
    // The LOST-ANSWER direction (#3449 G). A room reply the LEAD addressed
    // (`delegate_to`, `from: "assistant"`) that nonetheless claims `in_answer` — the shape
    // a fork or plugin room-frame producer could emit, since nothing stops one. The lead's
    // answer is its OWN synthesis and is in no bubble, so honouring the claim here would
    // DELETE it. `claimsAnswer` requires `from === "operator"`, and this is what proves it.
    return {
      events: [
        { id: "run-e2e-1", name: "delegate_to", phase: "start", input: '{"target":"proto"}' },
        { id: "run-e2e-1", name: "delegate_to", phase: "end", output: "proto replied" },
      ],
      room: [{ author: "proto", from: "assistant", text: "patched the parser", ok: true, in_answer: true }],
      answer: "I asked proto to look at it and the parser is fixed now.",
    };
  if (t.includes("@DEADROOM"))
    // An addressed turn where NOTHING is claimed (#3449): the address failed, so the
    // participant has no words and gets a byline-only frame. The answer's failure line
    // exists only in the answer — so the console must land it, exactly as before the fix,
    // and the server sends no note frame (it would be the duplicate).
    return {
      events: [
        { id: "mention:protoEngineer", name: "@protoEngineer", phase: "start", input: "what ver?" },
        { id: "mention:protoEngineer", name: "@protoEngineer", phase: "end", output: "1 failed" },
      ],
      room: [{ author: "protoEngineer", from: "operator", text: "", ok: false, catchup: 0, truncated: false }],
      answer: MENTION_FAILURE_LINE,
    };
  if (t.includes("@PROTOENGINEER"))
    // An `@<name>`-ADDRESSED turn (#3042/#3051/#3151), the live shape behind #3449:
    // jobCoach → protoEngineer over A2A. The address short-circuits the lead — it never
    // runs the model, so there is no streamed text of its own — and the server
    //   1. opens ONE work card for the address, so a slow delegate still shows progress,
    //   2. publishes the participant's reply as a room-v1 authorship frame carrying the
    //      whole answer AND `in_answer`, its statement that the answer text below
    //      restates this reply,
    //   3. finalizes the turn with that same text as the canonical answer artifact —
    //      the whole for A2A / `/v1` consumers, which get no room frames at all.
    // Two renderings of one answer on one wire. A console that draws both shows it
    // twice, verbatim, one copy under the other.
    return {
      events: [
        {
          id: "mention:protoEngineer",
          name: "@protoEngineer",
          phase: "start",
          input: "what ver is the latest artifact plugin?",
        },
        { id: "mention:protoEngineer", name: "@protoEngineer", phase: "end", output: "1 replied" },
      ],
      room: [
        {
          author: "protoEngineer",
          from: "operator",
          text: MENTION_ANSWER,
          ok: true,
          catchup: 0,
          truncated: false,
          in_answer: true,
        },
      ],
      answer: MENTION_ANSWER,
    };
  if (t.includes("CALC"))
    return { name: "calculator", input: { expression: "19 * 23" }, output: "19 * 23 = 437", answer: "19 × 23 = 437." };
  if (t.includes("FRAMEKIND"))
    // Frame-rendered plugin component (ADR 0118 D5 / S12b): a component-v1 kind the console has
    // NO built-in renderer for. It resolves through the live catalog (GET /api/components) to the
    // plugin's FRAME page and hosts it inline — so the component renders with no console rebuild.
    // frame-component.spec.ts routes the catalog + the frame page.
    return {
      events: [
        { id: "fc-1", name: "show_component", phase: "start", input: JSON.stringify({ component: "pl-demo-widget" }) },
        { id: "fc-1", name: "show_component", phase: "end", output: "Rendered the demo widget for the user." },
      ],
      component: {
        component: "pl-demo-widget",
        props: { greeting: "hello from the plugin" },
      },
      answer: "Here's the demo widget.",
    };
  if (t.includes("COMPONENT"))
    // show_component (#1323): the tool fires AND emits a component-v1 part. The tool card is
    // suppressed (it's a render directive); the table renders inline below the answer.
    return {
      events: [
        { id: "comp-1", name: "show_component", phase: "start", input: JSON.stringify({ component: "table" }) },
        { id: "comp-1", name: "show_component", phase: "end", output: "Rendered a table component for the user." },
      ],
      component: {
        component: "table",
        props: { title: "Fleet", columns: ["Ship", "Status"], rows: [["Hauler", "active"], ["Scout", "idle"]] },
      },
      answer: "Here's the fleet breakdown.",
    };
  if (t.includes("TIME"))
    return {
      name: "current_time",
      input: { timezone: "Asia/Tokyo" },
      output: "2026-05-29T21:00:00+09:00 (Asia/Tokyo)\nHuman: Thursday, May 29 2026, 21:00:00 JST",
      answer: "It is 21:00 in Tokyo.",
    };
  if (t.includes("FETCH"))
    return {
      name: "fetch_url",
      input: { url: "https://example.com" },
      output: "[200] https://example.com\n\nExample Domain. This domain is for use in examples.",
      answer: "Fetched example.com.",
    };
  if (t.includes("MDFLASH"))
    // A tool turn with a markdown answer, on a fresh page — two launch-demo flashes:
    //   1. the answer is the page's FIRST Markdown mount, and the lazy renderer's fallback once
    //      painted it as raw source (`- **bold** … \`code\`` on one line — LazyMarkdown.tsx);
    //   2. the answer STREAMS, and its very first delta is a bare `**` (then `- `, a lone
    //      backtick): a marker with nothing after it yet, which streamdown's incomplete-markdown
    //      repair leaves as a literal (danglingMarker.ts).
    // The answer must never show markdown syntax on any frame. No reasoning: a tool-only turn
    // doesn't fold, so its answer streams INLINE below the tool card (a folded turn keeps the
    // streaming answer inside the collapsed WorkBlock until it settles — parts.ts foldPlan).
    return {
      name: "append_note",
      input: { text: "protoAgent summary" },
      output: "Appended to the note.",
      streamChunks: ["**", "Done** — appended to your notes:\n\n- ", "**", "protoAgent** — private, plugin-extensible desktop agent\n- ", "**", "Extended via plugins** — pinned in `", "plugins.lock`, no fork needed"],
      answer: "**Done** — appended to your notes:\n\n- **protoAgent** — private, plugin-extensible desktop agent\n- **Extended via plugins** — pinned in `plugins.lock`, no fork needed",
    };
  if (t.includes("THINKPRE"))
    // A reasoning model's turn: think → stream a sentence → call a tool → answer. The sentence
    // renders unfolded (no tool yet), so when the tool call folds the reason+tool turn into the
    // WorkBlock the sentence must STAY in the bubble above it — never vanish into the collapsed
    // "Working…" block (the launch-demo glitch; parts.ts foldPlan's lead).
    return {
      reasoning: "The operator wants a sentence, then a note.",
      preText: "I am protoAgent, a plugin-extensible desktop agent.",
      name: "append_note",
      input: { text: "hi" },
      output: "Appended to the note.",
      answer: "\n\nDone — the note says hi.",
    };
  if (t.includes("PREAMBLE"))
    // Pre-tool narration (`preText`) streams as an answer artifact BEFORE the tool —
    // it must render ABOVE the tool card, with the final answer BELOW it (ordering fix).
    return {
      preText: "Let me look that up.",
      name: "web_search",
      input: { query: "agent client protocol" },
      output: "1 result(s): Agent Client Protocol — https://agentclientprotocol.com",
      // The post-tool answer is the NEXT model call, so the server opens its first delta
      // with a paragraph break (server/turn_stream.py _run_turn_stream) and the terminal replace
      // — the whole turn's text — carries the same break. The client's parts drop a
      // run's leading whitespace, so that replace must still read as "nothing diverged"
      // and keep the interleaving (parts.ts replaceText).
      streamChunks: ["\n\nFound it — Agent Client Protocol."],
      answer: "\n\nFound it — Agent Client Protocol.",
    };
  if (t.includes("SUBAGENT"))
    return {
      answer: "Delegated research to a subagent and summarized.",
      // Explicit nested order: the child web_search starts while the `task`
      // tool is still running, so the client groups it under the task.
      events: [
        { id: "task-1", name: "task", phase: "start", input: JSON.stringify({ description: "Research coding agents", prompt: "Find the major coding agents." }) },
        { id: "child-1", name: "web_search", phase: "start", input: JSON.stringify({ query: "coding agents" }) },
        { id: "child-1", name: "web_search", phase: "end", output: "1 result(s) for 'coding agents':\n1. Example — https://example.com/x\n   A snippet." },
        { id: "task-1", name: "task", phase: "end", output: "Subagent finished: found 1 result." },
      ],
    };
  if (t.includes("NESTLATE"))
    // Out-of-order delegation: the `task` card CLOSES before the subagent's child frames
    // arrive (the real detached-delegation ordering). Only the explicit parentToolCallId
    // lets the console still nest the child under the task — the timing heuristic can't.
    return {
      answer: "Delegated; the child frame arrived after the task closed.",
      events: [
        { id: "task-late", name: "task", phase: "start", input: JSON.stringify({ description: "Research", prompt: "Find it." }) },
        { id: "task-late", name: "task", phase: "end", output: "Subagent finished." },
        { id: "kid-late", name: "web_search", phase: "start", input: JSON.stringify({ query: "late" }), parentId: "task-late" },
        { id: "kid-late", name: "web_search", phase: "end", output: "1 result(s) for 'late':\n1. Ex — https://example.com/x\n   snip.", parentId: "task-late" },
      ],
    };
  if (t.includes("BGFAN"))
    // Three background delegate_to dispatches (#2896) → they fold into ONE muted
    // "3 background jobs" chip (never full-height cards), so the answer stays on screen.
    return {
      answer: "Dispatched three background jobs.",
      events: [
        { id: "bg-1", name: "delegate_to", phase: "start", input: JSON.stringify({ agent: "researcher", task: "Dig into A.", background: true }) },
        { id: "bg-1", name: "delegate_to", phase: "end", output: "Started a background delegation (id: dl-1)." },
        { id: "bg-2", name: "delegate_to", phase: "start", input: JSON.stringify({ agent: "writer", task: "Draft B.", background: true }) },
        { id: "bg-2", name: "delegate_to", phase: "end", output: "Started a background delegation (id: dl-2)." },
        { id: "bg-3", name: "delegate_to", phase: "start", input: JSON.stringify({ agent: "reviewer", task: "Check C.", background: true }) },
        { id: "bg-3", name: "delegate_to", phase: "end", output: "Started a background delegation (id: dl-3)." },
      ],
    };
  if (t.includes("BGMIX"))
    // Mixed turn (#2896): a foreground search plus one background task dispatch — the fg
    // card renders normally (lone settled tool = inline card, no "1 tool" chip) while the
    // bg dispatch folds into its own "1 background job" chip.
    return {
      answer: "Searched, and kicked off a background job.",
      events: [
        { id: "mix-fg", name: "web_search", phase: "start", input: JSON.stringify({ query: "coding agents" }) },
        { id: "mix-fg", name: "web_search", phase: "end", output: "1 result(s) for 'coding agents':\n1. Example — https://example.com/x\n   A snippet." },
        { id: "mix-bg", name: "task", phase: "start", input: JSON.stringify({ description: "Deep dive", prompt: "Research deeply.", run_in_background: true }) },
        { id: "mix-bg", name: "task", phase: "end", output: "Started a background delegation (id: bg-1)." },
      ],
    };
  if (t.includes("FANOUT"))
    // Two INDEPENDENT top-level tool calls (no task wrapping them) → both settle, so the
    // console folds them behind a single "2 tools" summary chip (clutter cleanup).
    return {
      answer: "Ran a search and a calculation.",
      events: [
        { id: "fan-1", name: "web_search", phase: "start", input: JSON.stringify({ query: "coding agents" }) },
        { id: "fan-1", name: "web_search", phase: "end", output: "1 result(s) for 'coding agents':\n1. Example — https://example.com/x\n   A snippet." },
        { id: "fan-2", name: "calculator", phase: "start", input: JSON.stringify({ expression: "2 + 2" }) },
        { id: "fan-2", name: "calculator", phase: "end", output: "2 + 2 = 4" },
      ],
    };
  if (t.includes("NOEND"))
    // A tool whose `end` frame never arrives (e.g. a workflow card whose end
    // races with the terminal `done`). The turn still completes — the client
    // must flip the lingering card running→done, not spin forever.
    return {
      answer: "Workflow finished.",
      events: [
        { id: "wf-1", name: "workflow:research-and-brief", phase: "start", input: JSON.stringify({ topic: "quantum computing" }) },
      ],
    };
  if (t.includes("TOOLERR"))
    return { name: "web_search", input: { query: "x" }, output: "Error: DuckDuckGo search failed: rate limited", answer: "Search failed." };
  if (t.includes("OVERFLOW"))
    return { name: "web_search", input: { token: "x".repeat(400) }, output: "y".repeat(400), answer: "done" };
  if (t.includes("BIGRESULT"))
    // A fat tool result — the shape the per-call context-cost chip exists for (#2282).
    // 8000 chars ≈ 2000 estimated tokens, well over MIN_SHOWN_TOKENS; every other
    // scenario here returns far too little to cross it, which is the point.
    return {
      name: "fetch_url",
      input: { url: "https://example.com/big" },
      output: `[200] https://example.com/big\n\n${"z".repeat(8000)}`,
      answer: "Fetched a large page.",
    };
  if (t.includes("STREAM"))
    return {
      name: "web_search",
      input: { query: "stream" },
      output: DEFAULT_SEARCH_OUTPUT,
      // Streamed token-by-token as append:true deltas, then reconciled by the
      // terminal append:false frame (mirrors the real output-streaming path).
      streamChunks: ["Testing ", "catches bugs ", "before users do."],
      answer: "Testing catches bugs before users do.",
    };
  if (t.includes("MARKDOWN_SMOKE"))
    // Pure markdown render (no tool card — `events: []`) of the full-surface smoke doc.
    return { events: [], answer: MARKDOWN_SMOKE_ANSWER };
  if (t.includes("MARKDOWN"))
    return { name: "web_search", input: { query: "md" }, output: DEFAULT_SEARCH_OUTPUT, answer: MARKDOWN_ANSWER };
  return { name: "web_search", input: { max_results: 8, query: "AI coding agents latest news" }, output: DEFAULT_SEARCH_OUTPUT, answer: "Done — found 8 results." };
}

/**
 * Build the ordered A2A SSE frames for a streamed turn. The tool scenario is
 * chosen from the prompt text (see scenarioFor) so specs can exercise every
 * tool-value renderer + the overflow/markdown paths off one mock server.
 */
export function buildFrames({ rpcId, contextId, taskId, prompt }) {
  const scenario = scenarioFor(prompt);
  const wrap = (result) => ({ jsonrpc: "2.0", id: rpcId, result });

  // A status-update frame carrying optional text + a tool-call DataPart.
  // Emit the REAL a2a-sdk tool-call-v1 wire payload, not the frontend ToolEvent
  // shape. The backend sends `{toolCallId, name, phase: "started"|"completed",
  // args, result}`; the fixtures author events in the readable frontend shape
  // (`{id, phase: "start"|"end", input, output}`), so map here. (An LF-style gap
  // — fixtures in the frontend shape — is exactly what hid the client's field-
  // mapping bug from CI; the mock must mirror the wire shape so the e2e guards it.)
  const toWire = (ev) => ({
    toolCallId: ev.id,
    name: ev.name,
    phase: ev.phase === "start" ? "started" : "completed",
    args: ev.input,
    result: ev.output,
    // A subagent's own tool frame carries its parent `task` id so the console nests it.
    ...(ev.parentId ? { parentToolCallId: ev.parentId } : {}),
  });
  const statusFrame = (text, toolEvent) =>
    wrap({
      kind: "status-update",
      taskId,
      contextId,
      status: {
        state: "working",
        message: {
          role: "agent",
          parts: [{ kind: "text", text }],
          // tool-call-v1 rides the MESSAGE METADATA keyed by extension URI
          // (protolabs-a2a 0.3.0), not a DataPart in parts[].
          ...(toolEvent ? { metadata: { [TOOL_CALL_EXT_URI]: toWire(toolEvent) } } : {}),
        },
      },
      final: false,
    });

  // A tool-args-v1 slice (ADR 0118 D3): one contiguous chunk of a tool's declared string arg on a
  // WORKING frame, decoded by toolArgsFromParts into the live preview buffer (chat/toolArgsBuffer).
  const toolArgsFrame = (data) =>
    wrap({
      kind: "status-update",
      taskId,
      contextId,
      status: {
        state: "working",
        message: { role: "agent", parts: [{ kind: "data", data, metadata: { mimeType: TOOL_ARGS_MIME } }] },
      },
      final: false,
    });

  // Single-tool scenarios synthesize a start/end pair; multi-tool scenarios
  // (e.g. SUBAGENT) provide their own ordered event list.
  const toolEvents =
    scenario.events || [
      { id: "run-e2e-1", name: scenario.name, phase: "start", input: JSON.stringify(scenario.input) },
      { id: "run-e2e-1", name: scenario.name, phase: "end", output: scenario.output },
    ];

  const frames = [
    wrap({ kind: "task", id: taskId, contextId, status: { state: "submitted" }, artifacts: [] }),
    statusFrame("working…", null),
  ];
  // Streamed reasoning ("thinking") ahead of everything else — a reasoning-v1 DataPart on a
  // working status frame, as a2a_impl's executor emits it.
  if (scenario.reasoning) {
    frames.push(
      wrap({
        kind: "status-update",
        taskId,
        contextId,
        status: {
          state: "working",
          message: { role: "agent", parts: [{ kind: "data", data: { text: scenario.reasoning }, metadata: { mimeType: REASONING_MIME } }] },
        },
        final: false,
      }),
    );
  }
  // Pre-tool answer text (ordering scenario) — streamed as an artifact BEFORE the
  // tool frames, mirroring the backend flushing buffered text before a tool frame.
  if (scenario.preText) {
    frames.push(
      wrap({
        kind: "artifact-update",
        taskId,
        contextId,
        artifact: { artifactId: taskId, parts: [{ kind: "text", text: scenario.preText }] },
        append: true,
        lastChunk: false,
      }),
    );
  }
  for (const ev of toolEvents) {
    const text = ev.phase === "start" ? `🔧 ${ev.name}: ${ev.input ?? ""}` : `✅ ${ev.name} → ${ev.output ?? ""}`;
    frames.push(statusFrame(text, ev));
    // After the matching tool's START frame, stream its declared argument as tool-args-v1 slices
    // (ADR 0118 D3): contiguous chunks on WORKING frames, offsets in CODE POINTS like the server.
    if (ev.phase === "start" && scenario.toolArgs && scenario.toolArgs.id === ev.id) {
      const { id, arg, chunks } = scenario.toolArgs;
      let offset = 0;
      chunks.forEach((chunk, i) => {
        frames.push(toolArgsFrame({ id, arg, offset, chunk, done: i === chunks.length - 1 }));
        offset += [...chunk].length;
      });
    }
  }
  // Room frames (room-v1, #3042): a delegation's outgoing ask / a participant's reply, each
  // its own status frame carrying the room DataPart — decoded by roomReplyFromParts.
  for (const room of scenario.room || []) {
    frames.push(
      wrap({
        kind: "status-update",
        taskId,
        contextId,
        status: {
          state: "working",
          message: { role: "agent", parts: [{ kind: "data", data: room, metadata: { mimeType: ROOM_MIME } }] },
        },
        final: false,
      }),
    );
  }
  // Inline component (component-v1, #1323): a status frame carrying the {component,props}
  // DataPart — decoded by componentFromParts → rendered by the console registry.
  if (scenario.component) {
    frames.push(
      wrap({
        kind: "status-update",
        taskId,
        contextId,
        status: {
          state: "working",
          message: {
            role: "agent",
            parts: [{ kind: "data", data: scenario.component, metadata: { mimeType: COMPONENT_MIME } }],
          },
        },
        final: false,
      }),
    );
  }
  // Stream the answer as append:true deltas when the scenario asks for it,
  // then always send the authoritative append:false terminal artifact.
  for (const chunk of scenario.streamChunks || []) {
    frames.push(
      wrap({
        kind: "artifact-update",
        taskId,
        contextId,
        artifact: { artifactId: taskId, parts: [{ kind: "text", text: chunk }] },
        append: true,
        lastChunk: false,
      }),
    );
  }
  // The terminal answer artifact also carries the cost-v1 DataPart (token usage + cost),
  // exactly as a2a_impl's executor emits it — so the per-turn usage footer (#1372) renders.
  frames.push(
    wrap({
      kind: "artifact-update",
      taskId,
      contextId,
      artifact: {
        artifactId: taskId,
        parts: [
          // The real terminal frame re-sends the FULL turn text — including any
          // pre-tool narration (the executor's `accumulated` spans the whole
          // turn) — not just the post-tool answer.
          { kind: "text", text: (scenario.preText || "") + scenario.answer },
          // context-v1 is a template-local extension and stays a DataPart.
          {
            kind: "data",
            data: {
              contextTokens: 12_340,
              compactionAtTokens: 120_000,
              trigger: "tokens:120000",
              enabled: true,
            },
            metadata: { mimeType: CONTEXT_MIME },
          },
        ],
        // cost-v1 rides the ARTIFACT METADATA keyed by extension URI (protolabs-a2a
        // 0.3.0), exactly as a2a_impl's executor now emits it — so the per-turn usage
        // footer (#1372) still renders.
        metadata: {
          [COST_EXT_URI]: {
            usage: {
              input_tokens: 12_340,
              output_tokens: 1_200,
              cache_read_input_tokens: 8_000,
              cache_creation_input_tokens: 0,
            },
            costUsd: 0.0412,
            durationMs: 2300,
            success: true,
          },
        },
      },
      // No `append` key: proto3 omits the bool at false on the real wire, so the
      // terminal REPLACE frame arrives with `append` absent (#1709). Mirroring that
      // keeps e2e guarding the console's absent→replace mapping.
      lastChunk: true,
    }),
    // A HITL scenario parks instead of completing: the final frame is
    // `input-required` carrying the hitl-v1 DataPart (form/question payload), the
    // shape a2a_impl emits when the graph interrupts on ask_human /
    // request_user_input — the console opens the floating HITL card off it (#1973).
    scenario.hitl
      ? wrap({
          kind: "status-update",
          taskId,
          contextId,
          status: {
            state: "input-required",
            message: {
              role: "agent",
              parts: [{ kind: "data", data: scenario.hitl, metadata: { mimeType: HITL_MIME } }],
            },
          },
          final: true,
        })
      : wrap({ kind: "status-update", taskId, contextId, status: { state: "completed" }, final: true }),
  );
  return frames;
}

// One captured model call (#2243) — shape mirrors /api/prompts/*. Served for
// the canned turn (taskId "task-e2e-1") so the "View prompt" dialog and the
// /prompt note render deterministic content.
export const PROMPT_CALL = {
  call_index: 0,
  ts: "2026-07-24T10:00:00+00:00",
  model: "claude-opus-4-8",
  system: {
    stable: "SOUL: mock stable prefix — you are the e2e console agent.\n\n# Operating model\nBe deterministic.",
    context: "\n\n# Context\n\n<injected_memory>\nThe operator prefers dark mode.\n</injected_memory>",
  },
  // Composer-labeled budget rows (#2243 P2), in prompt order.
  sections: [
    { label: "SOUL", chars: 57, approx_tokens: 14, scope: "stable" },
    { label: "Operating model", chars: 36, approx_tokens: 9, scope: "stable" },
    { label: "Injected memory (1 memories)", chars: 76, approx_tokens: 19, scope: "context" },
  ],
  usage: { input_tokens: 1200, output_tokens: 80, cache_read_tokens: 1000, cache_creation_tokens: 0 },
};

// Telemetry fixtures (ADR 0006 Slice 3) — shape mirrors /api/telemetry/*.
export const TELEMETRY_SUMMARY = {
  turns: 3,
  input_tokens: 12000,
  output_tokens: 1800,
  total_tokens: 13800,
  cache_read_input_tokens: 7200,
  cache_creation_input_tokens: 0,
  cost_usd: 0.2154,
  llm_calls: 7,
  tool_calls: 4,
  avg_duration_ms: 4200,
  p50_duration_ms: 3800,
  p95_duration_ms: 8100,
  success_rate: 0.6667,
  cache_hit_ratio: 0.6,
  by_model: [
    // Each lane carries its OWN cache operands and ratio (#3342) — the store-wide
    // 0.6 above is their blend, which is exactly what hides a lane that caches
    // nothing. The haiku leg genuinely read no cache; opus read 7200 of 12000.
    {
      model: "claude-opus-4-8", turns: 2, cost_usd: 0.21, total_tokens: 12000,
      input_tokens: 4800, cache_read_input_tokens: 7200, cache_creation_input_tokens: 0,
      cache_hit_ratio: 0.6, p95_context_tokens: 96000,
    },
    {
      model: "claude-haiku-4-5", turns: 1, cost_usd: 0.0054, total_tokens: 1800,
      input_tokens: 1800, cache_read_input_tokens: 0, cache_creation_input_tokens: 0,
      cache_hit_ratio: 0.0, p95_context_tokens: 1800,
    },
  ],
  by_tool: [
    { tool: "web_search", calls: 3, p50_duration_ms: 800, p95_duration_ms: 2200, p99_duration_ms: 3000 },
    { tool: "calculator", calls: 1, p50_duration_ms: 20, p95_duration_ms: 40, p99_duration_ms: 60 },
  ],
};

export const TELEMETRY_TURNS = [
  {
    task_id: "task-3", session_id: "s1", state: "completed", success: 1,
    model: "claude-opus-4-8", input_tokens: 6000, output_tokens: 900, total_tokens: 6900,
    cache_read_input_tokens: 3600, cache_creation_input_tokens: 0, cost_usd: 0.12,
    duration_ms: 8100, llm_calls: 3, tool_calls: 2,
    created_at: "2026-06-01T05:00:00+00:00", ended_at: "2026-06-01T05:00:08+00:00",
    trace_id: "0f9c1d2e3a4b5c6d7e8f90a1b2c3d4e5",
  },
  {
    task_id: "task-2", session_id: "s1", state: "failed", success: 0,
    model: "claude-haiku-4-5", input_tokens: 1800, output_tokens: 0, total_tokens: 1800,
    cache_read_input_tokens: 0, cache_creation_input_tokens: 0, cost_usd: 0.0054,
    duration_ms: 700, llm_calls: 1, tool_calls: 0,
    created_at: "2026-06-01T04:59:00+00:00", ended_at: "2026-06-01T04:59:01+00:00",
  },
];

export const TELEMETRY_INSIGHTS = {
  turns: 3,
  flagged_count: 1,
  flagged: [
    {
      ...TELEMETRY_TURNS[0],
      reasons: ["cost 0.12 ≥ 5× claude-opus-4-8 median 0.012", "latency 8100ms ≥ 5× claude-opus-4-8 median 700ms"],
    },
  ],
  levers: {
    cache: { hit_ratio: 0.6, read_tokens: 7200, est_savings_usd: 0.0972 },
    routing: {
      by_model: [
        { model: "claude-opus-4-8", turns: 2, cost_usd: 0.21, total_tokens: 12000 },
      ],
    },
    success_rate: 0.6667,
  },
  unproven_levers: [],
};

// Fleet telemetry (ADR 0006 fleet extension, Slice 2) — the MULTI-BOX shape of
// GET /api/telemetry/fleet the console's Fleet section renders. Served only when a
// spec opts in via the `x-e2e-fleet-telemetry: multi` header; the default read
// (mock-server.mjs) is single-box (`fleet: false`) so the section stays hidden for
// every other spec and the existing per-instance telemetry.spec is untouched.
//
// The `members` map is keyed by ROUTING SLUG (a member's immutable id, ADR 0042),
// while each entry carries a DISPLAY `label`. The two DELIBERATELY differ for the
// host (slug "host" / label "main") AND a peer (slug "protoEngineer-ba4c" / label
// "protoEngineer") — the live shape — so the surface's flag rows are proven to
// render the label, never the slug. `ava` (slug == label) is the control case: it
// alone can't distinguish label-rendering from slug-rendering (identical strings).
const FLEET_TRACE_TEMPLATE = "https://langfuse.example.com/project/p1/traces/{trace_id}";
const fleetTrace = (id) => FLEET_TRACE_TEMPLATE.replace("{trace_id}", id);
// One flagged problem: `reasons` lives on the flag, the per-turn `row` (minus
// reasons) is the evidence — the exact split operator_api/telemetry_routes.py emits.
const fleetFlag = (slug, reasons, row) => ({
  member: slug,
  reasons,
  evidence: {
    member: slug,
    turn: row,
    trace_id: row.trace_id,
    trace_url: row.trace_id ? fleetTrace(row.trace_id) : null,
    timestamp: row.ended_at,
  },
});

export const FLEET_TELEMETRY = {
  enabled: true,
  summary: TELEMETRY_SUMMARY,
  insights: TELEMETRY_INSIGHTS,
  fleet: true,
  langfuse_trace_url_template: FLEET_TRACE_TEMPLATE,
  members: {
    // The host reads locally under the proxy's reserved "host" slug; its DISPLAY
    // label is "main". The host's advise-only outlier (same turn TELEMETRY_INSIGHTS
    // flags) — the slug != label case this regression guard exists for.
    host: {
      name: "main", label: "main", host: true, remote: false, running: true,
      reachable: true, telemetry_enabled: true,
      rollup: { turns: 3, cost_usd: 0.2154, success_rate: 0.6667, cache_hit_ratio: 0.6 },
      flags: [
        fleetFlag(
          "host",
          ["cost 0.12 ≥ 5× claude-opus-4-8 median 0.012", "latency 8100ms ≥ 5× claude-opus-4-8 median 700ms"],
          {
            task_id: "task-3", session_id: "s1", state: "completed", success: 1,
            model: "claude-opus-4-8", cost_usd: 0.12, duration_ms: 8100,
            input_tokens: 6000, output_tokens: 900, total_tokens: 6900,
            ended_at: "2026-06-01T05:00:08+00:00",
            trace_id: "0f9c1d2e3a4b5c6d7e8f90a1b2c3d4e5",
          },
        ),
      ],
    },
    // A reachable peer whose slug (immutable id) differs from its label — live
    // members are keyed like "protoEngineer-ba4c" while displaying "protoEngineer".
    "protoEngineer-ba4c": {
      name: "protoEngineer", label: "protoEngineer", host: false, remote: false, running: true,
      reachable: true, telemetry_enabled: true,
      rollup: { turns: 12, cost_usd: 0.88, success_rate: 0.9167, cache_hit_ratio: 0.71 },
      flags: [
        fleetFlag(
          "protoEngineer-ba4c",
          ["latency 15200ms ≥ 5× claude-sonnet-4-6 median 900ms"],
          {
            task_id: "pe-turn-9", session_id: "s9", state: "completed", success: 1,
            model: "claude-sonnet-4-6", cost_usd: 0.31, duration_ms: 15200,
            input_tokens: 20000, output_tokens: 2400, total_tokens: 22400,
            ended_at: "2026-06-01T06:12:00+00:00",
            trace_id: "aa11bb22cc33dd44ee55ff6607182930",
          },
        ),
      ],
    },
    // The slug == label control case (both "ava"): fine as a SECOND case, but on its
    // own it can't tell a label-rendering component from a slug-rendering one.
    ava: {
      name: "ava", label: "ava", host: false, remote: false, running: true,
      reachable: true, telemetry_enabled: true,
      rollup: { turns: 5, cost_usd: 0.04, success_rate: 1.0, cache_hit_ratio: 0.5 },
      flags: [
        fleetFlag(
          "ava",
          ["cost 0.09 ≥ 5× claude-haiku-4-5 median 0.008"],
          {
            task_id: "ava-turn-2", session_id: "sa", state: "completed", success: 1,
            model: "claude-haiku-4-5", cost_usd: 0.09, duration_ms: 2100,
            input_tokens: 4000, output_tokens: 500, total_tokens: 4500,
            ended_at: "2026-06-01T04:30:00+00:00",
            trace_id: "beefcafe0011223344556677889900aa",
          },
        ),
      ],
    },
    // An unreachable member — reported informationally, never restarted. No rollup,
    // no flags; the surface shows a "did not respond" state with NO action controls.
    roxy: {
      name: "roxy", label: "roxy", host: false, remote: false, running: false,
      reachable: false, telemetry_enabled: false, rollup: null, flags: [],
    },
  },
};

// The single-box degradation (no peers): `fleet: false` + just the host member, so
// the Fleet section renders nothing and the per-instance view is unchanged.
export const FLEET_TELEMETRY_SINGLE = {
  enabled: true,
  summary: TELEMETRY_SUMMARY,
  insights: TELEMETRY_INSIGHTS,
  fleet: false,
  langfuse_trace_url_template: FLEET_TRACE_TEMPLATE,
  members: {
    host: {
      name: "main", label: "main", host: true, remote: false, running: true,
      reachable: true, telemetry_enabled: true,
      rollup: { turns: 3, cost_usd: 0.2154, success_rate: 0.6667, cache_hit_ratio: 0.6 },
      flags: [],
    },
  },
};

// Playbooks fixtures (ADR 0009) — shape mirrors /api/playbooks (skills.db).
export const PLAYBOOKS = [
  {
    id: 1, name: "web-research", description: "Plan → search → read → synthesize → cite.",
    tools_used: ["web_search", "fetch_url"], source: "disk", confidence: 1.0,
    last_used: "2026-06-01T18:00:00+00:00", created_at: "2026-05-29T00:00:00+00:00",
    tier: "commons",   // layered index (ADR 0041): already in the shared commons
  },
  {
    id: 2, name: "pr-triage-flow", description: "Learned: how to triage a PR review backlog.",
    tools_used: ["github_get_pr", "github_list_issues"], source: "emitted", confidence: 0.62,
    last_used: "2026-05-31T12:00:00+00:00", created_at: "2026-05-30T00:00:00+00:00",
    tier: "private",   // private to this agent → eligible for Promote
  },
];

// Knowledge → Store (ADR 0020): chunks from the knowledge base (findings, notes).
export const KNOWLEDGE_CHUNKS = [
  {
    id: 11, heading: "Release cadence", content: "Releases are cut manually via workflow_dispatch.",
    preview: "Release cadence: Releases are cut manually via workflow_dispatch.",
    domain: "process", source: "daily-log", source_type: "log", finding_type: "fact",
    created_at: "2026-06-03T12:00:00+00:00",
    tier: "commons",   // layered store (ADR 0041): already in the shared commons
  },
  {
    id: 12, heading: "", content: "The gateway alias for the live model is protolabs/reasoning.",
    preview: "The gateway alias for the live model is protolabs/reasoning.",
    domain: "general", source: null, source_type: null, finding_type: null,
    created_at: "2026-06-02T09:00:00+00:00",
    tier: "private",   // private to this agent → eligible for Share (promote)
  },
  // A multi-chunk ingested source (#1575) → renders as one collapsible section
  // ("… · 3 chunks"). ids 11/12 above stay flat (single/no source), so the
  // list + promote/unshare specs are unaffected.
  { id: 13, heading: "", content: "Switchbacks keep the grade walkable.", preview: "Switchbacks keep the grade walkable.",
    domain: "media", source: "Hiking with Kevin — Christina Mariani", source_type: "youtube", finding_type: null,
    created_at: "2026-06-04T10:00:00+00:00", tier: null },
  { id: 14, heading: "", content: "Bring more water than you think.", preview: "Bring more water than you think.",
    domain: "media", source: "Hiking with Kevin — Christina Mariani", source_type: "youtube", finding_type: null,
    created_at: "2026-06-04T10:01:00+00:00", tier: null },
  { id: 15, heading: "", content: "The summit view pays off the climb.", preview: "The summit view pays off the climb.",
    domain: "media", source: "Hiking with Kevin — Christina Mariani", source_type: "youtube", finding_type: null,
    created_at: "2026-06-04T10:02:00+00:00", tier: null },
];

// Memory inspector (ADR 0069 D7) — session-summary digest rows, hot-memory chunks,
// and the per-turn injection record the Memory surface renders.
// Delivery-truth fields are MIXED on purpose: in_digest/injecting true, false,
// and ABSENT (a backend predating the fields) — the badge specs assert that only
// an explicit `false` draws a badge and absent fields degrade gracefully.
export const MEMORY_SESSIONS = [
  {
    session_id: "chat-1750000000000-abc123",
    timestamp: "2026-06-30T18:00:00+00:00",
    surface: "chat",
    topic: "plan the memory hardening rollout",
    message_count: 12,
    size_bytes: 2048,
    in_digest: true,
  },
  {
    session_id: "sched-hourly-report",
    timestamp: "2026-06-30T17:00:00+00:00",
    surface: "background",
    topic: "compile the hourly ops report",
    message_count: 4,
    size_bytes: 512,
    in_digest: false,
  },
  {
    // Legacy row: no in_digest / size_bytes — renders with no badge, no size.
    session_id: "a2a-legacy-noflags",
    timestamp: "2026-06-29T12:00:00+00:00",
    surface: "a2a",
    topic: "row from a backend without delivery flags",
    message_count: 2,
  },
];

export const MEMORY_SESSION_RENDERED =
  '<session id="chat-1750000000000-abc123" timestamp="2026-06-30T18:00:00+00:00">\n' +
  "  <messages>\n" +
  "    <user>plan the memory hardening rollout</user>\n" +
  "    <assistant>Here is the phased plan…</assistant>\n" +
  "  </messages>\n" +
  "</session>";

export const MEMORY_HOT = [
  {
    id: 31, heading: "Operator timezone", content: "The operator works in US/Pacific.",
    preview: "The operator works in US/Pacific.",
    domain: "hot", source: "chat-1750000000000-abc123", source_type: "extracted", finding_type: null,
    created_at: "2026-06-29T10:00:00+00:00", injecting: true,
  },
  {
    id: 32, heading: "", content: "Weekly report goes out Fridays at 9am.",
    preview: "Weekly report goes out Fridays at 9am.",
    domain: "hot", source: "console", source_type: "operator", finding_type: null,
    created_at: "2026-06-28T09:00:00+00:00", injecting: false,
  },
  {
    // Legacy row: no `injecting` field — renders with no badge.
    id: 33, heading: "", content: "Legacy row predating the injection-window field.",
    preview: "Legacy row predating the injection-window field.",
    domain: "hot", source: null, source_type: null, finding_type: null,
    created_at: "2026-06-27T08:00:00+00:00",
  },
];

export const MEMORY_INJECTIONS = [
  {
    id: 7,
    ts: "2026-06-30T18:05:00+00:00",
    session_id: "chat-1750000000000-abc123",
    digest_session_ids: ["sched-hourly-report"],
    hot_chunk_ids: [31, 32],
    rag_chunk_ids: [11],
    approx_tokens: 420,
  },
  {
    id: 6,
    ts: "2026-06-30T17:01:00+00:00",
    session_id: "sched-hourly-report",
    digest_session_ids: [],
    hot_chunk_ids: [31],
    rag_chunk_ids: [],
    approx_tokens: 120,
  },
];

// Resolved detail (GET /api/memory/injections/{id}) keyed by record id — the ids
// above turned into their referenced content for the click-through dialog. Row 7
// exercises every group (a pruned doc is marked unavailable).
export const MEMORY_INJECTION_DETAILS = {
  7: {
    ts: "2026-06-30T18:05:00+00:00",
    session_id: "chat-1750000000000-abc123",
    approx_tokens: 420,
    past_sessions: [{ id: "sched-hourly-report", title: "send the hourly report" }],
    memories: [
      { id: 31, heading: "Operator timezone", snippet: "The operator works in US/Pacific.", unavailable: false },
      { id: 32, heading: null, snippet: "Weekly report goes out Fridays at 9am.", unavailable: false },
    ],
    docs: [{ id: 11, source: null, snippet: null, unavailable: true }],
  },
  6: {
    ts: "2026-06-30T17:01:00+00:00",
    session_id: "sched-hourly-report",
    approx_tokens: 120,
    past_sessions: [],
    memories: [
      { id: 31, heading: "Operator timezone", snippet: "The operator works in US/Pacific.", unavailable: false },
    ],
    docs: [],
  },
};

// Review pass (ADR 0125 P3 D6/D7) — the core MemoryStore rows the operator curates in
// the Review tab. Migrated rows carry `legacy_domain` (the old chunk domain); one row is
// superseded (shown only with include_superseded, and offers Revert). Mutated by the
// review specs, so reset via POST /api/__test__/memory/reset. Ids are disjoint from the
// hot fixtures (31–33) so the shared review POST route can't confuse the two stores.
const REVIEW_ROW = (over) => ({
  id: 0, kind: "fact", subject: null, heading: null, content: "", delivery: "retrieved",
  review_state: "pending", provenance: "agent", scope: null, legacy_domain: null,
  valid_from: null, superseded_by: null, expires_at: null, source_session: null,
  thread_id: null, invalidated_at: null, invalidation_reason: null,
  created_at: "2026-06-29T10:00:00+00:00", updated_at: "2026-06-29T10:00:00+00:00", ...over,
});
export const MEMORY_REVIEW = [
  REVIEW_ROW({ id: 201, kind: "profile", subject: "time zone", heading: "Operator timezone",
    content: "The operator works in US/Pacific.", provenance: "extracted", legacy_domain: "preferences",
    source_session: "chat-1750000000000-abc123" }),
  REVIEW_ROW({ id: 202, kind: "fact", content: "The staging deploy runs at 2am.",
    provenance: "agent", legacy_domain: "hot", delivery: "always" }),
  REVIEW_ROW({ id: 203, kind: "standing", subject: "tone", content: "Prefer terse replies.",
    provenance: "operator", legacy_domain: "preferences", review_state: "confirmed" }),
  // A superseded row (retired by an automatic subject consolidation): hidden until
  // include_superseded, then it offers Revert.
  REVIEW_ROW({ id: 204, kind: "fact", content: "An old note that got consolidated.",
    provenance: "agent", legacy_domain: "hot", delivery: "always", superseded_by: 202 }),
  REVIEW_ROW({ id: 205, kind: "decision", content: "We chose SQLite over Postgres.",
    provenance: "agent", review_state: "rejected" }),
];

// Shared-profile candidates (GET /api/memory/profile-candidates) — the newest profile
// memory per subject, each flagged whether a live shared row already covers it.
export const MEMORY_PROFILE_CANDIDATES = [
  REVIEW_ROW({ id: 301, kind: "profile", subject: "time zone",
    content: "The operator is based in Portland, Oregon.", provenance: "extracted", already_shared: false }),
  REVIEW_ROW({ id: 302, kind: "profile", subject: "name",
    content: "The operator is Jordan.", provenance: "agent", already_shared: true }),
];

// History view (ADR 0125 D6) — the conversation `history` table surfaced in the
// Memory inspector's History tab: a per-session rollup (surface / span / kind counts),
// search hits, the full entries, and the memory/history size split. Mutated by the
// delete specs, so reset via POST /api/__test__/memory/reset.
export const HISTORY_SESSIONS = [
  {
    session_id: "chat-1750000000000-abc123",
    surface: "chat",
    span_start: "2026-06-28",
    span_end: "2026-06-30",
    first_at: "2026-06-28T09:00:00+00:00",
    last_at: "2026-06-30T18:00:00+00:00",
    total: 2,
    kinds: { archive: 1, summary: 1, report: 0 },
  },
  {
    session_id: "sched-hourly-report",
    surface: "background",
    span_start: null,
    span_end: null,
    first_at: "2026-06-30T17:00:00+00:00",
    last_at: "2026-06-30T17:00:00+00:00",
    total: 1,
    kinds: { archive: 0, summary: 0, report: 1 },
  },
];

// Full entries keyed by id (GET /api/memory/history/entries/{id}) — the open-an-entry
// reader shows `content` verbatim.
export const HISTORY_ENTRIES = {
  101: {
    id: 101,
    session_id: "chat-1750000000000-abc123",
    thread_id: "a2a:chat-1750000000000-abc123",
    surface: "chat",
    kind: "summary",
    heading: "Conversation summary (memory hardening rollout)",
    content:
      "The operator planned the memory hardening rollout: split memory, knowledge and history into separate stores, and audit each in the console.",
    span_start: null,
    span_end: "2026-06-30",
    created_at: "2026-06-30T18:00:00+00:00",
    namespace: null,
  },
  102: {
    id: 102,
    session_id: "chat-1750000000000-abc123",
    thread_id: "a2a:chat-1750000000000-abc123",
    surface: "chat",
    kind: "archive",
    heading: "Conversation archive (chat-1750000000000-abc123, messages 2026-06-28 to 2026-06-30)",
    content: "[Conversation archive]\nUser: plan the memory hardening rollout\nAssistant: here is the phased plan…",
    span_start: "2026-06-28",
    span_end: "2026-06-30",
    created_at: "2026-06-28T09:00:00+00:00",
    namespace: "chat-archive:chat-1750000000000-abc123",
  },
};

// Search hits (GET /api/memory/history/search) — keyed on a matched term; the mock
// matches a case-insensitive substring of the heading/excerpt, like FTS would.
export const HISTORY_SEARCH = [
  {
    id: 101,
    session_id: "chat-1750000000000-abc123",
    thread_id: "a2a:chat-1750000000000-abc123",
    surface: "chat",
    kind: "summary",
    heading: "Conversation summary (memory hardening rollout)",
    span_start: null,
    span_end: "2026-06-30",
    created_at: "2026-06-30T18:00:00+00:00",
    excerpt:
      "The operator planned the memory hardening rollout: split memory, knowledge and history into separate stores.",
  },
];

// Memory vs history size split (GET /api/memory/stats).
export const MEMORY_STATS = {
  memory: { hot: 3, general: 9, total: 12 },
  history: { archive: 1, summary: 1, report: 1, total: 3, sessions: 2 },
};

// Delegate registry (ADR 0025) — types schema + a sample roster for the panel. Every
// type carries the shared `env` (envmap) editor field (#2114) — the per-delegate env
// map + env_remove list + per-row secret toggle.
// Mirrors the real schema: the backend marks the env editor `advanced`, so it renders
// inside the collapsible group rather than inline (see plugins/delegates/base.py).
const ENV_FIELD = {
  key: "env", label: "Environment", kind: "envmap", required: false,
  help: "Extra environment variables. Values are verbatim (no ${VAR} expansion) and merge over the inherited env after the removals below.",
  placeholder: "", options: [], default: null, advanced: true,
};
export const DELEGATE_TYPES = {
  types: [
    {
      type: "a2a", label: "A2A agent", blurb: "A fleet peer over the A2A protocol.",
      fields: [
        { key: "url", label: "URL", kind: "text", required: true, help: "", placeholder: "https://peer/a2a", options: [], default: null },
        { key: "auth.scheme", label: "Auth scheme", kind: "select", required: false, help: "", placeholder: "", options: ["", "bearer", "apiKey"], default: null },
        { key: "auth.token", label: "Auth token", kind: "secret", required: false, help: "Stored in secrets.yaml.", placeholder: "", options: [], default: null },
        ENV_FIELD,
      ],
    },
    {
      type: "openai", label: "Model endpoint", blurb: "Ask another OpenAI-compatible model.",
      fields: [
        { key: "url", label: "Base URL", kind: "text", required: true, help: "", placeholder: "https://api/v1", options: [], default: null },
        { key: "model", label: "Model", kind: "text", required: true, help: "", placeholder: "protolabs/reasoning", options: [], default: null },
        { key: "api_key", label: "API key", kind: "secret", required: false, help: "", placeholder: "", options: [], default: null },
        ENV_FIELD,
      ],
    },
    {
      type: "acp", label: "Coding agent (ACP)", blurb: "A CLI coding agent over ACP.",
      fields: [
        { key: "command", label: "Command", kind: "text", required: true, help: "", placeholder: "proto", options: [], default: null },
        { key: "args", label: "Args", kind: "args", required: false, help: "", placeholder: "--acp", options: [], default: null },
        { key: "workdir", label: "Workdir", kind: "path", required: true, help: "", placeholder: "~/dev/repo", options: [], default: null },
        { key: "permissions", label: "Permissions", kind: "select", required: false, help: "", placeholder: "", options: ["auto", "allowlist", "readonly"], default: "auto" },
        { key: "timeout_s", label: "Timeout (s)", kind: "number", required: false, help: "", placeholder: "", options: [], default: 600, advanced: true },
        { key: "manage_git", label: "Managed git", kind: "select", required: false, help: "", placeholder: "", options: ["false", "true"], default: "false", advanced: true },
        ENV_FIELD,
      ],
    },
  ],
};

export const DELEGATES = {
  delegates: [
    {
      name: "opus", type: "openai", description: "Heavy reasoning model.",
      configured: true, error: null, has_secret: true,
      url: "https://api.proto-labs.ai/v1", model: "protolabs/reasoning",
      health: { ok: true, latency_ms: 42, detail: "endpoint reachable" },
    },
    // An env-carrying ACP coder (#2114) — a secret env value comes back masked
    // ("***") so the edit form seeds that row set-but-masked; env_remove is a list.
    {
      name: "coder", type: "acp", description: "Claude Code via an alternate gateway.",
      configured: true, error: null, has_secret: false, has_env_secrets: true,
      command: "claude-agent-acp", args: [], workdir: "~/dev/repo",
      env: { ANTHROPIC_BASE_URL: "https://gw/v1", ANTHROPIC_AUTH_TOKEN: "***" },
      env_remove: ["PROTOAGENT_", "A2A_AUTH_TOKEN"],
      health: { ok: true, latency_ms: 30, detail: "ACP handshake OK" },
    },
    // An A2A peer — NOT a coder. The archetype Configure step's `type: delegate` dropdown
    // must list only acp delegates (#2934), so this one proves the filter.
    {
      name: "peer-pm", type: "a2a", description: "A sibling agent over A2A.",
      configured: true, error: null, has_secret: false,
      url: "http://127.0.0.1:7891/a2a",
      health: { ok: true, latency_ms: 12, detail: "agent card fetched" },
    },
  ],
};

// The verifier catalog (`GET /api/verifiers`, ADR 0028/0067) — core types plus two plugin
// checks, so the creators' pickers exercise BOTH sources. One check carries a description
// and one doesn't, which is the real-world split: `description` was added to
// register_goal_verifier after plugins already shipped without it.
export const VERIFIERS = {
  types: [
    { value: "command", description: "A shell command that exits 0", source: "core" },
    { value: "test", description: "A test command that exits 0", source: "core" },
    { value: "ci", description: "GitHub checks are green (PR # or branch)", source: "core" },
    { value: "data", description: "Assert over a file's contents", source: "core" },
    { value: "llm", description: "Fuzzy LLM judgment (the default)", source: "core" },
    { value: "plugin", description: "A check contributed by an installed plugin", source: "core" },
  ],
  plugin_checks: [
    {
      name: "spacetraders:credits",
      plugin_id: "spacetraders",
      description: "Credits at or above args.min",
      source: "plugin",
    },
    { name: "careercoach:new_matches", plugin_id: "careercoach", description: "", source: "plugin" },
  ],
};

/** A mid-turn steer the agent has FOLDED IN: a working status frame carrying the
 *  steer-consumed-v1 DataPart, exactly as a2a_impl emits it when the graph reads a
 *  queued message. The console splits its live assistant bubble at this frame to
 *  place the operator's interjection where the agent actually consumed it (#3150) —
 *  after which the terminal frame's FULL-turn text must not re-land the prose the
 *  frozen half already shows (turnText.ts). */
export function steerConsumedFrame({ rpcId, contextId, taskId, items }) {
  return {
    jsonrpc: "2.0",
    id: rpcId,
    result: {
      kind: "status-update",
      taskId,
      contextId,
      status: {
        state: "working",
        message: {
          role: "agent",
          parts: [{ kind: "data", data: { items }, metadata: { mimeType: STEER_CONSUMED_MIME } }],
        },
      },
      final: false,
    },
  };
}

// ── Artifact panel (artifact-panel.spec.ts) ─────────────────────────────────
// A canned artifact store for the REAL plugin shell (the mock serves
// plugins/artifact/shell.html + shell.js). One artifact per srcdoc path the shell
// builds: a full HTML document (a resume-shaped page — the careercoach field case), a
// doctype-only document, an HTML fragment, and the other kinds. Every artifact carries
// a marker element the spec waits for inside the frame.
const artifact = (id, kind, title, code) => ({
  id,
  kind,
  title,
  versions: [{ code, ts: 1, by: "agent" }],
  version_count: 1,
  created: 1,
  updated: 1,
});
export const ARTIFACT_STORE = {
  current: "art-doc",
  artifacts: [
    artifact(
      "art-doc",
      "html",
      "Resume (full document)",
      '<!doctype html>\n<html lang="en"><head data-template="resume"><meta charset="utf-8"><title>Resume</title>' +
        "<style>body{font:15px/1.4 Georgia,serif;padding:0 24px}</style></head>" +
        '<body><h1 id="resume">Ada Lovelace</h1><p>Analyst &middot; London</p></body></html>',
    ),
    artifact(
      "art-doc-bare",
      "html",
      "Doctype-only document",
      '<!-- generated -->\n<!DOCTYPE html>\n<meta charset="utf-8"><title>Bare</title><p id="bare">No html/head tags.</p>',
    ),
    artifact(
      "art-frag",
      "html",
      "Fragment",
      '<button class="pl-btn" type="button">Go</button><p id="frag">An HTML fragment.</p>',
    ),
    artifact("art-md", "markdown", "Markdown", "# Markdown title\n\nSome *prose*."),
    artifact(
      "art-svg",
      "svg",
      "SVG",
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><circle id="dot" cx="5" cy="5" r="4"/></svg>',
    ),
    artifact("art-mermaid", "mermaid", "Mermaid", "graph TD\n  A-->B"),
    artifact("art-react", "react", "React", 'function App() { return <h1 id="hello">Hello</h1>; }'),
  ],
};
