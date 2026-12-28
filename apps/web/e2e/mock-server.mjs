// Deterministic mock backend for the operator-console E2E harness.
//
// Serves the built SPA (apps/web/dist, base "/app/") AND the subset of the
// operator API + the A2A stream that the console calls — with canned data from
// fixtures.mjs. This lets Playwright drive the *real* compiled frontend with
// zero Python / langgraph / model / network, so the rendering contract (tool
// cards, markdown, slash commands, runtime panel) is tested in isolation.
//
// Run: node e2e/mock-server.mjs [port]   (defaults to 4319)

import { createServer } from "node:http";

import { CODE_ROOTS, fsDiffResponse, fsFileResponse } from "./codeFixtures.mjs";
import { HEAVY_PDF_ID, heavyPdf } from "./pdfFixture.mjs";
import { readFile, stat } from "node:fs/promises";
import { appendFileSync, mkdirSync, readFileSync } from "node:fs";
import { extname, join, normalize } from "node:path";
import { fileURLToPath } from "node:url";

import {
  ACTIVITY_HISTORY,
  ARCHETYPES,
  ARCHETYPE_PREVIEWS,
  archetypeFromUrl,
  HELD_ARCHETYPES,
  ARTIFACT_STORE,
  buildFrames,
  buildWatches,
  DELEGATES,
  DELEGATE_TYPES,
  FLEET,
  PAIRED_REMOTES,
  GOALS,
  GOAL_PLAN,
  INBOX_ITEMS,
  NOTES_WORKSPACE,
  RUNTIME_STATUS,
  SCHEDULER_JOBS,
  SETTINGS_SCHEMA,
  GATEWAY_MODELS,
  CLAUDE_MODELS,
  settingsRestartRequired,
  SLASH_COMMANDS,
  PLAYBOOKS,
  KNOWLEDGE_CHUNKS,
  MEMORY_HOT,
  MEMORY_INJECTIONS,
  MEMORY_INJECTION_DETAILS,
  MEMORY_REVIEW,
  MEMORY_PROFILE_CANDIDATES,
  MEMORY_SESSIONS,
  MEMORY_SESSION_RENDERED,
  MEMORY_STATS,
  HISTORY_SESSIONS,
  HISTORY_ENTRIES,
  HISTORY_SEARCH,
  PROMPT_CALL,
  SECRETS_STATUS,
  SUBAGENTS,
  FLEET_TELEMETRY,
  FLEET_TELEMETRY_SINGLE,
  TELEMETRY_INSIGHTS,
  TELEMETRY_SUMMARY,
  TELEMETRY_TURNS,
  TOOL_CALL_EXT_URI,
  HITL_MIME,
  VERIFIERS,
  WORKFLOW_RECIPE_FULL,
  WORKFLOW_RUN_RECORD,
  WORKFLOW_RUN_RESULT,
  WORKFLOW_RUN_SUMMARIES,
  WORKFLOWS,
  steerConsumedFrame,
} from "./fixtures.mjs";

const PORT = Number(process.argv[2] || process.env.E2E_PORT || 4319);
const DIST = fileURLToPath(new URL("../dist", import.meta.url));
// The console CSP (bd-9ih.13), ENFORCED here: the server reports it by default, but the e2e suite
// runs the whole console under the policy, so anything it would break fails a test. Built with
// the console (dist/csp.json); `E2E_CSP=off` serves without it. A violation that breaks nothing
// visible still fails the run: every report is appended to CSP_VIOLATIONS, which the global
// teardown (e2e/csp-teardown.mjs) checks.
const CSP_VIOLATIONS = fileURLToPath(new URL("../test-results/csp-violations.jsonl", import.meta.url));
try {
  mkdirSync(fileURLToPath(new URL("../test-results", import.meta.url)), { recursive: true });
} catch {
  /* exists */
}
const CONSOLE_CSP = (() => {
  if (process.env.E2E_CSP === "off") return "";
  try {
    const { directives } = JSON.parse(readFileSync(join(DIST, "csp.json"), "utf8"));
    return `${Object.entries(directives).map(([k, v]) => [k, ...v].join(" ")).join("; ")}; report-uri /csp-report`;
  } catch {
    return "";
  }
})();
// The in-tree artifact plugin (plugins/artifact) — its shell page, shell.js and vendored libs
// are served as-is so artifact-panel.spec.ts drives the REAL srcdoc builder.
const ARTIFACT_PLUGIN = fileURLToPath(new URL("../../../plugins/artifact/", import.meta.url));

// ── Plugin preview harness (#4809, ADR 0034/0039) ────────────────────────────────────────
// `protoagent plugin preview <dir>` serves a plugin's REAL views + routers host-free, through
// THIS mock. Two entry points drive the SAME hooks, both inert unless opted into (so every
// existing spec is byte-for-byte unaffected):
//   • the CLI exports PLUGIN_PREVIEW_URL (its uvicorn app mounting the plugin's real routers),
//     PLUGIN_PREVIEW_PLUGIN (a JSON view descriptor the console discovers), and
//     PLUGIN_PREVIEW_LAYOUT (the localStorage layout seed to inject at boot);
//   • the plugin-preview e2e names a built-in fixture via the `x-e2e-preview` header and lets
//     the mock serve the fixture's real page straight off apps/web/e2e/fixtures — so CI needs
//     no Python, and seeds the layout itself via addInitScript.
const FIXTURES = fileURLToPath(new URL("./fixtures/", import.meta.url));
const PLUGIN_PREVIEW_URL = (process.env.PLUGIN_PREVIEW_URL || "").replace(/\/$/, "");
// View descriptor from the CLI's env file (id, name, version, views, public_paths), else null.
const PLUGIN_PREVIEW_ENV = readJsonEnvFile(process.env.PLUGIN_PREVIEW_PLUGIN);
// {key, value} the CLI wants seeded into localStorage before the SPA boots (value is the
// JSON-encoded zustand `protoagent.ui:<id>` blob). Injected into index.html by serveStatic.
const PLUGIN_PREVIEW_LAYOUT_SEED = readJsonEnvFile(process.env.PLUGIN_PREVIEW_LAYOUT);
const _previewDescCache = new Map();

function readJsonEnvFile(path) {
  if (!path) return null;
  try {
    return JSON.parse(readFileSync(path, "utf8"));
  } catch {
    return null;
  }
}

// The view descriptor for the plugin under preview on THIS request — the CLI's env descriptor,
// or (in the e2e) the fixture the `x-e2e-preview` header names, read off disk beside its page.
function previewDescFor(req) {
  if (PLUGIN_PREVIEW_ENV) return PLUGIN_PREVIEW_ENV;
  const id = String(req.headers["x-e2e-preview"] || "");
  if (!id || !/^[\w-]+$/.test(id)) return null;
  if (!_previewDescCache.has(id)) {
    _previewDescCache.set(id, readJsonEnvFile(join(FIXTURES, id, "preview.json")));
  }
  return _previewDescCache.get(id);
}

// The runtime-status plugin entry the console discovers the preview plugin's views through.
function previewPluginEntry(desc) {
  return {
    id: desc.id,
    name: desc.name || desc.id,
    version: desc.version || "0.0.0",
    enabled: true,
    loaded: true,
    tools: [],
    skills: 0,
    views: desc.views || [],
  };
}

// Forward one request to the CLI's uvicorn app (the plugin's REAL routers). Only reached when
// PLUGIN_PREVIEW_URL is set, so the e2e + every other spec never touch it.
async function proxyToPreview(pathname, search, req, res) {
  const target = PLUGIN_PREVIEW_URL + pathname + (search || "");
  const headers = {};
  for (const [k, v] of Object.entries(req.headers)) {
    if (k === "host" || k === "connection" || k === "content-length") continue;
    headers[k] = v;
  }
  const hasBody = req.method !== "GET" && req.method !== "HEAD";
  try {
    const upstream = await fetch(target, {
      method: req.method,
      headers,
      body: hasBody ? await readRawBody(req) : undefined,
    });
    const buf = Buffer.from(await upstream.arrayBuffer());
    const out = {};
    upstream.headers.forEach((val, key) => {
      if (key !== "content-encoding" && key !== "transfer-encoding") out[key] = val;
    });
    res.writeHead(upstream.status, out);
    res.end(buf);
  } catch (e) {
    sendJson(res, { detail: "plugin preview upstream unreachable", error: String(e) }, 502);
  }
}

// Frames a plugin VIEW page published back through the bridge (POST /api/events/publish),
// keyed by the tap the browser context opened (x-e2e-bus-tap) — read via GET /api/__test__/bus.
const busReceived = new Map();

// ---------------------------------------------------------------------------
// Optional bearer gate (auth-gated-views.spec.ts, #2886). The default mock is
// OPEN — every existing spec runs ungated. A spec opts in by booting with
// `?gated=1`: that first (public) document response arms a cookie, so every
// subsequent same-origin request from that browser context — <script src>
// module loads, API fetches, the EventSource — arrives gated, exactly like a
// token-gated deployment. Cookie scoping is what keeps parallel spec files
// hermetic: only the context that booted gated ever sees a 401, with no shared
// server-side mode to leak across workers.
//
// Mirrors a2a_impl/auth.py's default-deny + public allowlist (NOT imported —
// the mock stays Node-only): static SPA chrome is anonymous (the console must
// load enough to SHOW the auth dialog), plugin view PAGES are anonymous chrome
// (the manifest `public_paths` / `set_public_prefixes` pattern — a plugin can
// only exempt its own /plugins/<id>/ namespace; its DATA still rides /api/*
// with the bearer), and everything else 401s without the operator bearer.
const GATE_TOKEN = "e2e-operator-token";
const GATE_COOKIE = "pa_e2e_gated";
// The `/api/events` query token minted by GET /api/sse-token (which is itself
// bearer-gated, like the real route) — EventSource can't send an Authorization
// header, so it authenticates via `?token=` (auth.py's HMAC sse-token contract).
const GATE_SSE_TOKEN = "e2e-sse-token";
// The routes that accept that query token: auth.py's _SSE_QUERY_TOKEN_PATHS.
const GATE_SSE_PATHS = ["/api/events", "/api/chat/attend"];
// auth.py's _PUBLIC_PREFIXES, minus routes the mock doesn't serve. `/media/` is
// exempt like the real signed-media route (#1929): an <img> can't carry a bearer;
// the URL's signature is its credential.
const GATE_PUBLIC_PREFIXES = [
  "/app",
  "/healthz",
  "/.well-known/",
  "/manifest.json",
  "/sw.js",
  "/favicon.svg",
  "/favicon.ico",
  "/static/",
  "/_ds/",
  "/media/",
];
// The mock's "plugin-declared public_paths": boardy's view pages (the fixture
// view plugin) are public page chrome, matching what set_public_prefixes accepts.
const GATE_PLUGIN_PUBLIC = ["/plugins/boardy/"];

function gateIsPublic(pathname) {
  return (
    GATE_PUBLIC_PREFIXES.some((p) => pathname.startsWith(p)) ||
    GATE_PLUGIN_PUBLIC.some((p) => pathname.startsWith(p))
  );
}

function gateActive(req, url) {
  if (url.searchParams.get("gated") === "1") return true;
  return (req.headers.cookie || "").split(/;\s*/).includes(`${GATE_COOKIE}=1`);
}

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".webmanifest": "application/manifest+json",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".ico": "image/x-icon",
  ".woff": "font/woff",
  ".woff2": "font/woff2",
  ".map": "application/json; charset=utf-8",
};

// A task PARKED on operator input (#3082, #3930): input-required, its status message
// carrying the pending approval gate. contextId matches the seeded session so the frame
// dispatcher's foreign-context guard passes it through. Served by GetTask AND as the
// opening frame of the (held-open) SubscribeToTask stream, as the real server does.
function pausedTask(id) {
  // An id carrying "paused-ask_human" is parked in an `ask_human` call (#3946): its history replays the
  // card's START frame and never an end — the call is in flight until the operator answers.
  const ask = String(id).includes("paused-ask_human");
  // A turn parked LIVE ("PARK_ASK_HUMAN <label>", #3956) belongs to the session that sent it and
  // asks its own question — two parked at once must each come back as themselves.
  const live = liveParks.get(String(id));
  const question = live?.question ?? "Which fruit should I pick?";
  // A live park keeps the history its task really has — a re-parked one (#3963) only the
  // held message that re-parked it, and no ask_human card of its own.
  if (live?.history) {
    return {
      id, contextId: live.sessionId,
      status: {
        state: "TASK_STATE_INPUT_REQUIRED",
        message: { parts: [{ metadata: { mimeType: "application/vnd.protolabs.hitl-v1+json" }, data: { question } }] },
      },
      artifacts: [],
      history: live.history,
    };
  }
  return {
    id, contextId: live?.sessionId ?? "s-stuck",
    status: {
      state: "TASK_STATE_INPUT_REQUIRED",
      message: {
        parts: [{
          metadata: { mimeType: "application/vnd.protolabs.hitl-v1+json" },
          data: ask
            ? { question }
            : { kind: "approval", title: "Approve the deploy?", detail: "kubectl apply -f prod.yaml" },
        }],
      },
    },
    artifacts: [],
    ...(ask
      ? {
          history: [
            { role: "ROLE_USER", parts: [{ text: "pick a fruit" }] },
            {
              role: "ROLE_AGENT",
              parts: [],
              metadata: {
                "https://proto-labs.ai/a2a/ext/tool-call-v1": {
                  toolCallId: "ask-1", name: "ask_human", phase: "started",
                  args: JSON.stringify({ question }),
                },
              },
            },
          ],
        }
      : {}),
  };
}
function sendJson(res, body, status = 200) {
  const data = JSON.stringify(body);
  res.writeHead(status, { "content-type": "application/json; charset=utf-8" });
  res.end(data);
}

// Developer-flag overrides the "agent" has stored (PUT /api/flags/<id>).
const FLAG_OVERRIDES = new Map();
function withFlagOverrides(payload) {
  return {
    ...payload,
    flags: payload.flags.map((f) =>
      FLAG_OVERRIDES.has(f.id)
        ? { ...f, default: f.enabled, enabled: FLAG_OVERRIDES.get(f.id), source: "override" }
        : { ...f, default: f.enabled },
    ),
  };
}

async function readBody(req) {
  const chunks = [];
  for await (const c of req) chunks.push(c);
  const raw = Buffer.concat(chunks).toString("utf8");
  try {
    return raw ? JSON.parse(raw) : {};
  } catch {
    return {};
  }
}

/** The raw request body as text. `readBody` JSON-parses; a multipart upload (the snapshot
 *  import) needs the bytes so the mock can read its form fields. */
async function readRawBody(req) {
  const chunks = [];
  for await (const c of req) chunks.push(c);
  return Buffer.concat(chunks).toString("utf8");
}

// GET API routes → canned fixtures.
// Git-installed plugins (ADR 0027) — mutable so install/uninstall round-trip in e2e.
let INSTALLED_PLUGINS = [];

// Open SSE streams that asked to be tapped (`x-e2e-bus-tap: <id>`), by tap id — POST
// /api/__test__/bus {tap, frames} writes the frames, in order, to that tap's streams (#4283).
const busTaps = new Map();
// Bus seq for /api/events frames (#1640) — module-global so it stays monotonic across
// SSE reconnects, matching the real bus (events/bus.py assigns one counter per process).
let eventSeq = 0;

// Steer ids the "agent" is pretending to have already read: their DELETE answers
// `removed: false` instead of the default happy path, so a spec can drive the
// already-drained branch (bubble restored, not dropped). Populated by the POST handler
// from a "too late" sentinel in the steer text — see the steer routes below (#3214).
const drainedSteers = new Set();
// Turns PARKED waiting to be interjected into, keyed by session id; the steer POST drops
// the operator's message into its own session's slot so that turn can announce it as
// consumed. Keyed rather than a single slot for two reasons: this mock is shared by every
// parallel worker, so the ✕-cancel / drained-steer specs post steers of their own that must
// never ride into a stream they have nothing to do with — and two parked turns at once
// (fullyParallel spreads even one file across workers) would otherwise steal each other's.
const parkedTurns = new Map();
// Turns parked MID-TOOL until their spec releases them ("PARK THE TOOL", see handleA2AStream),
// session id → release(). Keyed by session for the same reason as parkedTurns: one mock
// serves every parallel worker, and a release must only ever free its own spec's turn.
const releasableTurns = new Map();
// Turns PARKED LIVE on an `ask_human` question ("PARK_ASK_HUMAN <label>", #3956), task id →
// { sessionId, question }. The task id is per session (so parallel workers and two parked
// tabs never share one) and carries "paused-ask_human", so GetTask / SubscribeToTask serve it
// as the parked snapshot a reload's reattach replays. A `hitl_resume` answer naming the task
// continues it and releases the entry.
const liveParks = new Map();
// A pause RE-PARKED by a plain message (#3963), the real server's shape (#1560/#3930): a
// message with no hitl_resume sent to a session parked in "PARK_ASK_HUMAN" is held and parks
// the SAME question on a NEW task; the old task is then completed with a pointer to it
// ("Continued in task …" + protoagent_superseded_by metadata), stamped ~50 ms AFTER the new
// one parked. old task id → { sessionId, successor, history }.
const supersededTasks = new Map();
// The durable turns (ADR 0104 rows) of every session that parked LIVE, in CREATION order:
// session id → rows. Served, with the x-e2e-repark-session header, by the session index and
// GET …/turns — ordered by LAST CHANGE with no live marker, the way main served them before
// #3963, so the console is proven not to depend on the server's order.
const durableTurns = new Map();
let reparkSeq = 0;

function recordDurableTurn(sessionId, row) {
  const rows = durableTurns.get(sessionId) ?? [];
  const at = rows.findIndex((r) => r.task_id === row.task_id);
  if (at >= 0) rows[at] = { ...rows[at], ...row };
  else rows.push(row);
  durableTurns.set(sessionId, rows);
}

// ── Live-sync contract harness (ADR 0130 S0 / live-sync.spec.ts) ─────────────────────────
// One scope per spec, keyed by the `x-e2e-sync` request header: two browser contexts that
// share the id share ONE server-side world — durable turn rows, a durable seq'd change feed
// (replayable via `?since=` / `Last-Event-ID`, the D2 contract), and the set of open scoped
// `/api/events` streams. Scoped like fleet/memory/mcp above so parallel workers can never
// observe each other, and header-gated so every existing spec is byte-for-byte unaffected.
const syncScopes = new Map();

function syncFor(req) {
  const key = String(req.headers["x-e2e-sync"] || "");
  if (!key) return null;
  if (!syncScopes.has(key)) {
    syncScopes.set(key, {
      seq: 0, // the scope's change-feed cursor (ADR 0130 D2)
      log: [], // retained frames {topic, data, seq} — what `?since=` replays
      streams: new Set(), // open scoped /api/events connections: {write, res}
      a2aStreams: new Set(), // held scoped /a2a sockets — a restart drops them too
      sessions: new Map(), // session_id → { rows: [turn rows], liveTaskId }
      registry: new Map(), // session_id → { title, created_at, closed } — the S6 server-held LIST
      decisions: [], // decision rows (pending + settled) — the S5 Work/decisions feed
      turnSeq: 0,
      bootId: 1, // bumped by the restart simulation
    });
  }
  return syncScopes.get(key);
}

function syncSession(sync, sessionId) {
  if (!sync.sessions.has(sessionId)) sync.sessions.set(sessionId, { rows: [], liveTaskId: null });
  return sync.sessions.get(sessionId);
}

function syncRecordRow(session, row) {
  const at = session.rows.findIndex((r) => r.task_id === row.task_id);
  if (at >= 0) session.rows[at] = { ...session.rows[at], ...row };
  else session.rows.push(row);
}

/** Append a frame to the scope's change feed and push it to every open scoped stream.
 *  `retain: false` mirrors the real bus's live-only progress frames (events/bus.py):
 *  delivered if a stream is open, never replayed. */
function syncPublish(sync, topic, data, retain = true) {
  const frame = { topic, data, seq: ++sync.seq };
  if (retain) sync.log.push(frame);
  for (const stream of sync.streams) stream.write(frame);
  return frame.seq;
}

/** The server-held session state (ADR 0130 D1) — what S2 puts on the index and on
 *  `session.changed`. Today's console ignores it; the S3/S4 console renders it. */
function syncSessionState(sync, sessionId) {
  const session = syncSession(sync, sessionId);
  return {
    session_id: sessionId,
    status: session.liveTaskId ? "running" : "idle",
    live_task_id: session.liveTaskId,
    last_change_seq: sync.seq,
  };
}

function syncIndexPayload(sync, params) {
  // The parked pin read (#3957) — this harness parks nothing.
  if (params.get("parked") === "true") return { sessions: [] };
  // ADR 0130 S6: fold the server-held LIST over the turn index — titles applied, closed
  // sessions dropped from the open list and named in `closed`, and a registered turnless
  // session (a tab created on another device) included even with no durable turn.
  const seen = new Set();
  const sessions = [];
  for (const [sessionId, session] of sync.sessions.entries()) {
    if (!session.rows.length) continue;
    const meta = sync.registry.get(sessionId);
    if (meta?.closed) continue;
    seen.add(sessionId);
    sessions.push({
      session_id: sessionId,
      last_updated: session.rows.map((r) => r.last_updated).sort().at(-1) ?? null,
      turn_count: session.rows.length,
      last_task_id: session.rows.at(-1)?.task_id ?? null,
      title: meta?.title ?? null,
      ...syncSessionState(sync, sessionId),
    });
  }
  for (const [sessionId, meta] of sync.registry) {
    if (meta.closed || seen.has(sessionId)) continue;
    sessions.push({
      session_id: sessionId,
      last_updated: meta.created_at ?? null,
      turn_count: 0,
      last_task_id: null,
      title: meta.title ?? null,
      ...syncSessionState(sync, sessionId),
    });
  }
  sessions.sort((a, b) => String(b.last_updated).localeCompare(String(a.last_updated)));
  const closed = [...sync.registry].filter(([, meta]) => meta.closed).map(([id]) => id);
  return { sessions, closed };
}

/** The S6 server-held LIST writes: register (create/reopen/rename), rename, close, reopen,
 *  delete and the one-time migrate, each publishing its change-log event so the other client's
 *  sync client converges (sessionHydration.watchServerChangeFeed). */
function syncRegister(sync, sessionId, { title, created_at } = {}) {
  if (!sessionId) return;
  const clean = typeof title === "string" && title.trim() ? title.trim() : null;
  const existing = sync.registry.get(sessionId);
  if (!existing) {
    sync.registry.set(sessionId, { title: clean, created_at: created_at || new Date().toISOString(), closed: false });
    syncPublish(sync, "session.created", { session_id: sessionId, title: clean, kind: "created" });
  } else if (existing.closed) {
    existing.closed = false;
    if (clean !== null) existing.title = clean;
    syncPublish(sync, "session.reopened", { session_id: sessionId, title: existing.title, kind: "reopened" });
  } else if (clean !== null && clean !== existing.title) {
    existing.title = clean;
    syncPublish(sync, "session.renamed", { session_id: sessionId, title: clean, kind: "renamed" });
  }
}

function syncRenameSession(sync, sessionId, title) {
  const clean = typeof title === "string" && title.trim() ? title.trim() : null;
  const existing = sync.registry.get(sessionId);
  if (!existing) {
    sync.registry.set(sessionId, { title: clean, created_at: new Date().toISOString(), closed: false });
    syncPublish(sync, "session.created", { session_id: sessionId, title: clean, kind: "created" });
  } else if (clean !== existing.title) {
    existing.title = clean;
    syncPublish(sync, "session.renamed", { session_id: sessionId, title: clean, kind: "renamed" });
  }
}

function syncCloseSession(sync, sessionId) {
  const existing = sync.registry.get(sessionId) || { title: null, created_at: new Date().toISOString(), closed: false };
  if (existing.closed) return;
  existing.closed = true;
  sync.registry.set(sessionId, existing);
  syncPublish(sync, "session.closed", { session_id: sessionId, title: existing.title, kind: "closed" });
}

function syncReopenSession(sync, sessionId) {
  const existing = sync.registry.get(sessionId);
  if (!existing || !existing.closed) return;
  existing.closed = false;
  syncPublish(sync, "session.reopened", { session_id: sessionId, title: existing.title, kind: "reopened" });
}

function syncDeleteSession(sync, sessionId) {
  sync.registry.delete(sessionId);
  sync.sessions.delete(sessionId);
  syncPublish(sync, "session.deleted", { session_id: sessionId, kind: "deleted" });
}

function syncMigrate(sync, items) {
  let migrated = 0;
  for (const item of Array.isArray(items) ? items : []) {
    const sessionId = String(item?.session_id || "");
    if (!sessionId || sync.registry.has(sessionId)) continue;
    const clean = typeof item.title === "string" && item.title.trim() ? item.title.trim() : null;
    sync.registry.set(sessionId, { title: clean, created_at: item.created_at || new Date().toISOString(), closed: false });
    syncPublish(sync, "session.created", { session_id: sessionId, title: clean, kind: "created" });
    migrated += 1;
  }
  return migrated;
}

/** Settle a sync turn's durable row FROM the exact wire frames it streamed, so what a late
 *  or reconnecting client refetches is what the live client saw: the terminal artifact's
 *  full text, plus a history of the work frames (tool-call-v1 on message metadata, data
 *  parts — component-v1, reasoning-v1 — in member style), the ADR 0104 row shape. Plain
 *  narration/working frames are not history rows, matching the real store. */
function syncRowFromFrames(taskId, prompt, frames) {
  const results = frames.map((f) => f.result).filter(Boolean);
  const terminal = [...results].reverse().find((r) => r.kind === "artifact-update" && r.lastChunk);
  const text = terminal?.artifact?.parts?.find((p) => p.kind === "text")?.text ?? "";
  const history = [{ role: "ROLE_USER", parts: [{ text: prompt }] }];
  for (const result of results) {
    if (result.kind !== "status-update") continue;
    const message = result.status?.message;
    if (!message) continue;
    const dataParts = (message.parts || [])
      .filter((p) => p.kind === "data")
      .map((p) => ({ data: p.data, ...(p.metadata ? { metadata: p.metadata } : {}) }));
    if (message.metadata) history.push({ role: "ROLE_AGENT", parts: dataParts, metadata: message.metadata });
    else if (dataParts.length) history.push({ role: "ROLE_AGENT", parts: dataParts });
  }
  return {
    task_id: taskId,
    state: "TASK_STATE_COMPLETED",
    last_updated: new Date().toISOString(),
    text,
    status: { state: "TASK_STATE_COMPLETED" },
    artifacts: text ? [{ parts: [{ text }] }] : [],
    history,
  };
}

/** A scoped `POST /a2a` send (ADR 0130 S0): the turn is OWNED BY THE SERVER — it runs to
 *  completion and lands in the scope's durable rows + change feed even when the sending
 *  client disconnects mid-stream (the away/drop legs of live-sync.spec.ts). The feed
 *  carries identities, never payloads (D2 "entity fetches"): today's real server publishes
 *  NO bus event for a browser-streamed operator turn, so the only frames here are the
 *  S1/S2 vocabulary (`session.changed`, `turn.completed`) that today's console ignores —
 *  which is exactly why the cross-client case fails until S3 lands. */
async function handleSyncSend(req, res, body, sync) {
  const params = body.params || {};
  const prompt = (params.message?.parts || [])
    .filter((p) => p.kind === "text" || p.kind === undefined)
    .map((p) => p.text)
    .join("");
  const sessionId = params.message?.contextId || params.contextId || "e2e-ctx";
  const taskId = `task-sync-${++sync.turnSeq}`;
  const frames = buildFrames({ rpcId: body.id ?? "1", contextId: sessionId, taskId, prompt });
  const session = syncSession(sync, sessionId);
  syncRecordRow(session, {
    task_id: taskId,
    state: "TASK_STATE_WORKING",
    last_updated: new Date().toISOString(),
    text: "",
    status: { state: "TASK_STATE_WORKING" },
    artifacts: [],
    history: [{ role: "ROLE_USER", parts: [{ text: prompt }] }],
  });
  session.liveTaskId = taskId;
  syncPublish(sync, "session.changed", syncSessionState(sync, sessionId));
  res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-cache", connection: "keep-alive" });
  sync.a2aStreams.add(res);
  let gone = false;
  req.once("close", () => { gone = true; });
  res.once("error", () => { gone = true; });
  const gap = /SLOW/i.test(prompt) ? 300 : 40;
  for (const frame of frames) {
    if (gone) break; // the server still finishes the turn below — only the stream is over
    try {
      res.write(`data: ${JSON.stringify(frame)}\r\n\r\n`);
    } catch {
      gone = true;
      break;
    }
    await new Promise((r) => setTimeout(r, gap));
  }
  sync.a2aStreams.delete(res);
  // A restart that happened mid-turn already failed this row (and owns the feed's story);
  // only a turn the scope still considers live settles as completed.
  if (session.liveTaskId === taskId) {
    syncRecordRow(session, syncRowFromFrames(taskId, prompt, frames));
    session.liveTaskId = null;
    syncPublish(sync, "turn.completed", { session_id: sessionId, task_id: taskId });
    syncPublish(sync, "session.changed", syncSessionState(sync, sessionId));
  }
  if (!gone) res.end();
}

/** `POST /api/__test__/sync/server-turn` — a turn the SERVER starts (a background
 *  delegation result, a scheduled fire), bracketed exactly as the real bus brackets one
 *  (#1767/#2361/bd-k02): `turn.started` (+ its control), live-only `chat.progress`
 *  previews, then the terminal `chat.resumed` + `turn.finished`. `action: "start"` opens
 *  it, `"finish"` settles it, `"run"` (default) does both — the two-step form lets a spec
 *  interleave client state changes (hide, drop, restart) between the two. */
function handleSyncServerTurn(res, body, sync) {
  const sessionId = String(body.session_id || "");
  if (!sessionId) return sendJson(res, { detail: "session_id is required" }, 400);
  const action = String(body.action || "run");
  const origin = String(body.origin || "background-resume");
  const trigger = String(body.trigger || origin);
  const session = syncSession(sync, sessionId);
  const taskId = String(body.task_id || `task-sync-server-${++sync.turnSeq}`);
  if (action === "start" || action === "run") {
    session.liveTaskId = taskId;
    syncRecordRow(session, {
      task_id: taskId,
      state: "TASK_STATE_WORKING",
      last_updated: new Date().toISOString(),
      text: "",
      status: { state: "TASK_STATE_WORKING" },
      artifacts: [],
      history: [],
    });
    syncPublish(sync, "turn.started", {
      session_id: sessionId,
      task_id: taskId,
      origin,
      trigger,
      control: {
        session_id: sessionId,
        task_id: taskId,
        origin,
        trigger,
        controllable: true,
        operator_controllable: true,
      },
    });
    syncPublish(sync, "session.changed", syncSessionState(sync, sessionId));
    if (body.preview) {
      syncPublish(
        sync,
        "chat.progress",
        { session_id: sessionId, task_id: taskId, phase: "text", text: String(body.preview) },
        false, // live-only, like the real bus — a progress frame is never replayed
      );
    }
  }
  if (action === "finish" || action === "run") {
    const text = String(body.text || "");
    const state = String(body.state || "completed");
    syncRecordRow(session, {
      task_id: taskId,
      state: state === "completed" ? "TASK_STATE_COMPLETED" : "TASK_STATE_FAILED",
      last_updated: new Date().toISOString(),
      text,
      status: { state: state === "completed" ? "TASK_STATE_COMPLETED" : "TASK_STATE_FAILED" },
      artifacts: text ? [{ parts: [{ text }] }] : [],
      // A server-fired turn's prompt is machine text the live console never showed —
      // the real store keeps no visible user frame for it (the x-e2e-session-history shape).
      history: [],
    });
    if (session.liveTaskId === taskId) session.liveTaskId = null;
    syncPublish(sync, "chat.resumed", {
      session_id: sessionId,
      task_id: taskId,
      text,
      state,
      error: String(body.error || ""),
      origin,
      trigger,
    });
    syncPublish(sync, "turn.finished", { session_id: sessionId, task_id: taskId, state });
    syncPublish(sync, "session.changed", syncSessionState(sync, sessionId));
  }
  return sendJson(res, { ok: true, task_id: taskId, seq: sync.seq, boot_id: sync.bootId });
}

/** `POST /api/__test__/sync/restart` — the restart simulation (ADR 0130 D4): every open
 *  scoped stream drops dead (clients must reconnect and resume from their cursor), any
 *  in-flight turn is LOST — its terminal frames never happened — and the "rebooted" server
 *  derives state from its durable store: the lost turn is failed, the session idle, and the
 *  change feed records both transitions for replay. The feed itself survives (it is the
 *  durable log D2 promises). */
function handleSyncRestart(res, sync) {
  sync.bootId += 1;
  const lost = [];
  for (const [sessionId, session] of sync.sessions) {
    if (!session.liveTaskId) continue;
    lost.push({ sessionId, taskId: session.liveTaskId });
    syncRecordRow(session, {
      task_id: session.liveTaskId,
      state: "TASK_STATE_FAILED",
      last_updated: new Date().toISOString(),
      text: "",
      status: {
        state: "TASK_STATE_FAILED",
        message: { role: "ROLE_AGENT", parts: [{ text: "The server restarted mid-turn." }] },
      },
      artifacts: [],
    });
    session.liveTaskId = null;
  }
  for (const stream of sync.streams) stream.res.destroy();
  sync.streams.clear();
  for (const socket of sync.a2aStreams) socket.destroy();
  sync.a2aStreams.clear();
  // Boot reconciliation, appended AFTER the crash so only reconnecting clients see it.
  for (const { sessionId, taskId } of lost) {
    syncPublish(sync, "turn.failed", { session_id: sessionId, task_id: taskId });
    syncPublish(sync, "session.changed", syncSessionState(sync, sessionId));
  }
  return sendJson(res, { ok: true, boot_id: sync.bootId, failed: lost.length });
}

/** `POST /api/__test__/sync/seed` — pre-populate the scope's durable store with settled
 *  turns BEFORE any client boots, so both contexts hydrate the same server-side chat. */
function handleSyncSeed(res, body, sync) {
  const sessions = Array.isArray(body.sessions) ? body.sessions : [];
  let stamp = Date.now() - 60_000;
  for (const seed of sessions) {
    const sessionId = String(seed.session_id || "");
    if (!sessionId) continue;
    const session = syncSession(sync, sessionId);
    for (const turn of Array.isArray(seed.turns) ? seed.turns : []) {
      const taskId = `task-sync-seed-${++sync.turnSeq}`;
      const answer = String(turn.answer || "");
      syncRecordRow(session, {
        task_id: taskId,
        state: "TASK_STATE_COMPLETED",
        last_updated: new Date((stamp += 1000)).toISOString(),
        text: answer,
        status: { state: "TASK_STATE_COMPLETED" },
        artifacts: answer ? [{ parts: [{ text: answer }] }] : [],
        history: [{ role: "ROLE_USER", parts: [{ text: String(turn.prompt || "") }] }],
      });
    }
  }
  return sendJson(res, { ok: true, seq: sync.seq });
}

/** One decision row (the `/api/decisions` wire shape) for the scope's store. */
function syncDecisionRow(body) {
  return {
    id: String(body.id || ""),
    session_id: String(body.session_id || "job:sync"),
    agent: String(body.agent || "protoEngineer"),
    question: String(body.question || "Ship the sync release?"),
    options: Array.isArray(body.options) ? body.options : [],
    created_at: new Date().toISOString(),
    state: "pending",
    answer: null,
    answered_at: null,
    expires_at: null,
    default_option: null,
    thread_id: "",
    interrupt_id: "",
    context: "",
    default_action: null,
    withdraw_reason: null,
    answered_by: null,
    answered_surface: null,
    default_action_text: "",
    answer_label: null,
  };
}

/** `POST /api/__test__/sync/decision` — the S5 Work/decisions feed (ADR 0130 D2): raise or
 *  settle a decision in the scope's store and publish the identity-only `decision.changed`
 *  every client refetches on. `action: "raise"` (default) adds a pending row (an agent parking
 *  on request_decision); `"settle"` flips an existing row to a terminal state (answered
 *  elsewhere). The frame names ONLY the id — the console reacts by re-reading `/api/decisions`. */
function handleSyncDecision(res, body, sync) {
  const id = String(body.id || `dec-sync-${sync.decisions.length + 1}`);
  const at = sync.decisions.findIndex((d) => d.id === id);
  if (String(body.action || "raise") === "settle") {
    if (at >= 0) {
      sync.decisions[at] = {
        ...sync.decisions[at],
        state: String(body.state || "answered"),
        answer_label: String(body.answer_label || ""),
        answered_at: new Date().toISOString(),
        answered_surface: "console",
      };
    }
  } else {
    const row = syncDecisionRow({ ...body, id });
    if (at >= 0) sync.decisions[at] = row;
    else sync.decisions.push(row);
  }
  const seq = syncPublish(sync, "decision.changed", { id });
  return sendJson(res, { ok: true, id, seq });
}

function askHumanHistory(prompt, question) {
  return [
    { role: "ROLE_USER", parts: [{ text: prompt }] },
    {
      role: "ROLE_AGENT",
      parts: [],
      metadata: {
        "https://proto-labs.ai/a2a/ext/tool-call-v1": {
          toolCallId: "ask-1", name: "ask_human", phase: "started", args: JSON.stringify({ question }),
        },
      },
    },
  ];
}

function supersededTask(id) {
  const entry = supersededTasks.get(String(id));
  return {
    id,
    contextId: entry.sessionId,
    status: {
      state: "TASK_STATE_COMPLETED",
      message: {
        role: "ROLE_AGENT",
        parts: [{ text: `Continued in task ${entry.successor}.` }],
        metadata: { protoagent_superseded_by: entry.successor },
      },
    },
    artifacts: [],
    history: entry.history,
  };
}

// Per-plugin update fixtures, keyed by id — seeds non-default freshness states
// (behind / pinned / errored) for any pre-seeded plugin. After a successful
// `POST /{id}/update` the entry is cleared so the row flips to "up to date".
let PLUGIN_UPDATES = {};

// Playbooks are MUTATED by the promote spec (a skill flips private→commons), so
// serve a working copy that each playbooks test resets via
// POST /api/__test__/playbooks/reset — otherwise the promote leaks into the
// delete test (a commons skill is read-only, so its delete button is gone).
const clonePlaybooks = () => JSON.parse(JSON.stringify(PLAYBOOKS));
let playbooks = clonePlaybooks();

// Knowledge chunks are MUTATED by the promote/forget spec (a chunk flips
// private→commons, then a commons chunk is dropped), so serve a working copy each
// knowledge test resets via POST /api/__test__/knowledge/reset.
const cloneKnowledge = () => JSON.parse(JSON.stringify(KNOWLEDGE_CHUNKS));
let knowledgeChunks = cloneKnowledge();
// Bulk delete-by-source (#1770) is a reversible SOFT delete: matching chunks move
// to this staging area (out of the search response) so an Undo / restore-by-source
// can move them back. Reset with the knowledge fixture.
let knowledgeInvalidated = [];

// ADR 0080 — Sync now flips this so the status GET reflects the reconcile the
// panel refetches after invalidation (one new owned var).
let secretsSynced = false;
const secretsStatusNow = () =>
  secretsSynced
    ? { ...SECRETS_STATUS, fetched_at: "2026-07-12T00:00:30+00:00", applied: 3, vars: [...SECRETS_STATUS.vars, "ROTATED_KEY"] }
    : SECRETS_STATUS;

// Memory inspector (ADR 0069 D7) — sessions + hot chunks are MUTATED by the delete
// specs, so serve working copies each memory test resets via
// POST /api/__test__/memory/reset.
const cloneMemory = () => ({
  sessions: JSON.parse(JSON.stringify(MEMORY_SESSIONS)),
  hot: JSON.parse(JSON.stringify(MEMORY_HOT)).map((row) => ({ ...row, store: "memories", review_state: "pending" })),
  // History view (ADR 0125 D6): the per-session rollup + full entries the History
  // tab reads; deletes mutate these working copies.
  history: JSON.parse(JSON.stringify(HISTORY_SESSIONS)),
  historyEntries: JSON.parse(JSON.stringify(HISTORY_ENTRIES)),
  stats: JSON.parse(JSON.stringify(MEMORY_STATS)),
  // Review pass (ADR 0125 P3): the core-memory rows + shared-profile candidates the
  // Review tab curates; keep/edit/forget/reject/revert/promote mutate these copies.
  review: JSON.parse(JSON.stringify(MEMORY_REVIEW)),
  candidates: JSON.parse(JSON.stringify(MEMORY_PROFILE_CANDIDATES)),
});

// Degradation switches the memory spec flips via POST /api/__test__/memory/mode
// (merged; /api/__test__/memory/reset restores the defaults):
//   fail: "sessions"|"hot"|"injections"|"history"|"review" → that GET answers 500
//   sharedProfile: false                → profile-candidates reports the shared profile off
//   enabled: false                      → the hot + history routes report the store off
//                                         (GET list; PUT/DELETE drop the write)
//   empty: true                         → all four lists serve zero rows
//   replaced: false                     → the hot PUT reports the old revision survived
//   legacy: true                        → rows are served WITHOUT the delivery-truth
//                                         fields (in_digest/injecting/size_bytes), like
//                                         a backend predating them
// `policy` = the live `context.prior_sessions` the sessions listing is derived
// under (#3308); "" serves no digest_policy at all — the legacy backend shape.
const defaultMemoryMode = () => ({
  fail: "",
  enabled: true,
  empty: false,
  replaced: true,
  legacy: false,
  policy: "newest",
  // Review pass (ADR 0125 P3): false → the shared profile is off, so the
  // profile-candidates GET answers {enabled:false} and the whole section hides.
  sharedProfile: true,
});
// The memory state (fixtures + mode) is MUTATED by the memory specs, so isolate it
// PER SCOPE like fleet/mcp above: each `x-e2e-memory` request header gets its own lazy
// deep-clone of the fixtures and a fresh default mode. Requests with no header share
// the "default" scope — the memory-inspector spec mutates serially and sends no header,
// so the parallel review spec (its own `x-e2e-memory` scope) can't clobber its mode.
const memoryScopes = new Map();
function memoryFor(req) {
  const key = req.headers["x-e2e-memory"] || "default";
  if (!memoryScopes.has(key)) memoryScopes.set(key, { data: cloneMemory(), mode: defaultMemoryMode() });
  return memoryScopes.get(key);
}
const stripFields = (rows, keys) =>
  rows.map((r) => {
    const copy = { ...r };
    for (const k of keys) delete copy[k];
    return copy;
  });

// Fleet state is the one slice of the mock backend the specs MUTATE (create /
// stop / rename / add-remote). Isolate it PER SPEC so parallel files and serial-
// group retries can't observe each other's writes: every `x-e2e-fleet` request
// header gets its own lazy deep-clone of the FLEET baseline, and a spec resets
// its own scope between tests via POST /api/__test__/fleet/reset. Requests with
// no header share the "default" scope.
const fleetScopes = new Map();
const cloneFleet = (f) => JSON.parse(JSON.stringify(f));
// Fixture data that is RELATIVE TO NOW (watch deadlines, "met today") is built per
// request from this clock, never at module load — see `buildWatches`. `x-e2e-now`
// (epoch ms) lets a spec pin it and its own page clock to the same instant, which is
// what makes a midnight-crossing assertion testable instead of a 24-hourly coin flip.
function nowFor(req) {
  const pinned = Number(req.headers["x-e2e-now"]);
  return Number.isFinite(pinned) && pinned > 0 ? pinned : Date.now();
}

function fleetFor(req) {
  const scope = req.headers["x-e2e-fleet"] || "default";
  if (!fleetScopes.has(scope)) fleetScopes.set(scope, cloneFleet(FLEET));
  return fleetScopes.get(scope);
}

// The MCP roster needs the SAME per-spec isolation, for a sharper reason: its writers
// disagree about shape. `POST /api/mcp/servers` (catalog/inline add) APPENDS to the roster,
// while `POST /api/__test__/mcp/layered` REPLACES it wholesale — so with one shared array
// the layered seed silently drops a server another test just added. `fullyParallel` spreads
// even a single file's tests across workers, so "runs last" is not a thing an e2e can
// assume: this raced inside mcp.spec.ts itself (the catalog test's `memory` vanishing
// mid-assert) and could leak the layered roster into any other spec that opens the MCP
// panel. Scope per spec + reset between tests, exactly as the fleet slice does.
const mcpScopes = new Map();
const cloneMcp = () => JSON.parse(JSON.stringify(RUNTIME_STATUS.mcp));
function mcpFor(req) {
  const scope = req.headers["x-e2e-mcp"] || "default";
  if (!mcpScopes.has(scope)) mcpScopes.set(scope, cloneMcp());
  return mcpScopes.get(scope);
}

// Drop a plugin's Settings group from the (mutable, in-place) schema fixture — used by
// install (replace-don't-duplicate) and uninstall so cross-test state stays clean (#1643).
function removePluginSchemaGroup(id) {
  for (let i = SETTINGS_SCHEMA.length - 1; i >= 0; i--) {
    if (SETTINGS_SCHEMA[i].plugin_id === id) SETTINGS_SCHEMA.splice(i, 1);
  }
}

/** Whole-TOKEN matching, mirroring the real store's FTS index (`knowledge/store.py` quotes
 *  each token as a phrase) rather than a substring scan — `rag` must not match "grade", or a
 *  spec searching for a Settings section would pull a hiking note in behind it. Every token
 *  must hit (AND), and with `prefix=1` the LAST token matches a word PREFIX, which is the
 *  type-ahead widening the palette asks for and the surface deliberately does not. */
function matchesKnowledge(chunk, q, prefix) {
  const hay = `${chunk.heading || ""} ${chunk.content || ""} ${chunk.source || ""}`.toLowerCase();
  const tokens = q.toLowerCase().split(/\s+/).filter(Boolean);
  return tokens.every((tok, i) => {
    const esc = tok.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const last = i === tokens.length - 1;
    return new RegExp(`\\b${esc}${prefix && last ? "" : "\\b"}`).test(hay);
  });
}

// `params` = the request URL's searchParams (empty by default) — the folder picker
// route reads ?path=/?files= from it to serve a NAVIGABLE tree.
function handleApiGet(
  pathname,
  fleet = FLEET,
  params = new URLSearchParams(),
  mcp = RUNTIME_STATUS.mcp,
  // `x-e2e-telemetry: off` switches THIS box's store off while leaving the fleet
  // rollup alone — the two are independent, and a hub can run with telemetry
  // disabled while its members are busy (#3329).
  telemetryOff = false,
  // Request time (`nowFor`) — the clock every now-relative fixture is built from.
  nowMs = Date.now(),
) {
  switch (pathname) {
    case "/api/runtime/status":
      // `mcp` is the caller's SCOPED roster (see mcpFor) — never the shared baseline.
      return { ...RUNTIME_STATUS, mcp };
    case "/api/runtime/python":
      // Like Node below, the default has no provisioning work. A missing route
      // triggers query retries unrelated to storage recovery.
      return {
        python: {
          needed: false, managed: false, managed_version: null, exe: null,
          baseline_installed: false, baseline_current: false, supported: true,
          target_version: "3.12.13",
        },
        install: { state: "idle", pct: 0, message: "", error: null },
      };
    case "/api/runtime/node":
      // Default: a system Node is present, so <NodeRuntimeCard> stays hidden and no
      // spec sees the banner unless it explicitly page.route()s the missing state.
      return {
        node: {
          source: "system",
          version: "v22.0.0",
          bin_dir: "/usr/bin",
          managed: false,
          managed_version: null,
          system: true,
          supported: true,
          target_version: "v24.18.0",
        },
        install: { state: "idle", pct: 0, message: "", error: null },
      };
    case "/api/config":
      return {
        // A configured endpoint: the wizard leaves a blank base/model blank (no internal
        // pre-fill), and the setup specs walk Brain → Finish without typing one.
        config: {
          identity: { name: "mock-agent", operator: "" },
          model: { provider: "openai", api_base: "https://api.proto-labs.ai/v1", name: "protolabs/reasoning" },
        },
        soul: "# Mock agent\nYou are a helpful test agent.",
      };
    case "/api/config/oauth-status":
      // The setup wizard's Brain step polls this on entry (ADR 0097); nobody is signed
      // in to a native OAuth provider in e2e, so the gateway path stays the default.
      return { providers: [] };
    case "/api/subagents":
      return { subagents: SUBAGENTS };
    case "/api/tools":
      // run_command ships toggled OFF (still listed — disabled tools stay in the
      // catalog); `disabled` is the RAW denylist and carries a stale name with no
      // live tool (ghost_tool) so specs can assert a row toggle preserves it.
      return {
        tools: [
          { name: "web_search", description: "Search the web.", source: "core", category: "General", enabled: true },
          { name: "memory_recall", description: "Search long-term memory.", source: "core", category: "Memory", enabled: true },
          { name: "run_command", description: "Run a shell command.", source: "core", category: "Filesystem", enabled: false },
          { name: "echo__ping", description: "Echo ping.", source: "mcp", category: "echo", enabled: true },
        ],
        count: 3,
        disabled: ["run_command", "ghost_tool"],
      };
    case "/api/settings/filesystem-projects":
      // Empty fenced-roots list → the Work-folders dialog renders its editor (Add folder / Save).
      return { enabled: true, projects: [] };
    case "/api/fs/browse": {
      // The server-side directory listing behind every path field's Browse… picker.
      // A real (if tiny) TREE, not a per-path guess: every directory this emits has its
      // own listing and a correct parent, so navigating anywhere the UI offers behaves
      // like the real endpoint. A fixture that answered the same two folders at every
      // depth would let broken navigation still look right.
      const TREE = {
        "/home/op": ["dev", "Documents"],
        "/home/op/dev": ["protoAgent"],
        "/home/op/dev/protoAgent": [],
        "/home/op/Documents": [],
      };
      const at = params.get("path") || "/home/op";
      if (!(at in TREE)) return null; // → 404, like the real endpoint's "no such folder"
      const dirs = TREE[at].map((name) => ({ name, path: `${at}/${name}`, kind: "dir" }));
      const files = params.get("files") === "true"
        ? [{ name: "chat.db", path: `${at}/chat.db`, kind: "file" }]
        : [];
      return {
        path: at,
        parent: at === "/home/op" ? "/home" : at.slice(0, at.lastIndexOf("/")),
        entries: [...dirs, ...files],
        truncated: false,
        roots: [{ label: "Home", path: "/home/op" }],
      };
    }
    case "/api/chat/commands":
      return { commands: SLASH_COMMANDS };
    case "/api/scheduler/jobs":
      return SCHEDULER_JOBS;
    case "/api/goals":
      return GOALS;
    case "/api/watches":
      return buildWatches(nowMs);
    // The Work view (#4955) is the default-open right-dock surface, so every `/app/` load
    // now fetches all eight of its sources — including these two, which no earlier surface
    // read by default. Serve them empty so the view loads clean: an unmocked source 404s
    // into a `role="alert"` "Couldn't load …" card (ambiguating `getByRole("alert")` in
    // unrelated specs like fleet) whose sub-44px "Retry" button also trips the tablet
    // touch-target sweep. Specs that drive background jobs still override via `page.route`.
    case "/api/decisions":
      return { decisions: [], pending: 0 };
    // `enabled: false` so the UtilityBar background-jobs pill stays hidden exactly as it did
    // when this route 404'd (BackgroundJobs.tsx shows the pill while `enabled`, even with no
    // jobs); the Work view reads only `jobs`, so an empty list keeps that section clean too.
    // The background-job specs still drive `enabled: true` via their own `page.route`.
    case "/api/background":
      return { enabled: false, jobs: [] };
    // Every non-Home chat transcript reads its per-turn undo journal now, code pane on or off
    // (#6070). Serve it empty so a chat loads with no 404 in the browser console.
    case "/api/fs/undo":
      return { session: params.get("session") ?? "", turns: [] };
    case "/api/verifiers":
      return VERIFIERS;
    case "/api/notes/workspace":
      return { workspace: NOTES_WORKSPACE };
    case "/api/tasks/status":
      return { initialized: true };
    case "/api/tasks/issues":
      return {
        issues: [
          {
            id: "bd-1",
            title: "Wire the telemetry rollup",
            status: "in_progress",
            priority: 1,
            issue_type: "task",
            created_at: "2026-06-02T09:00:00Z",
          },
        ],
      };
    case "/api/settings/schema":
      return { groups: SETTINGS_SCHEMA };
    // The provider registry (ADR 0106). Two openai-compat connections so the console's
    // Connections panel has the shape the single-gateway config could not express, plus
    // `in_use_by` on one so the delete guard is exercised.
    case "/api/config/providers":
      return {
        providers: [
          {
            id: "prod-gateway",
            type: "openai-compat",
            label: "Production gateway",
            base_url: "https://gateway.example/v1",
            display: "Production gateway",
            has_key: true,
            in_use_by: ["model.name=prod-gateway:protolabs/reasoning"],
          },
          {
            id: "local-vllm",
            type: "openai-compat",
            base_url: "http://localhost:8000/v1",
            display: "local-vllm",
            has_key: false,
            in_use_by: [],
          },
        ],
      };
    case "/api/secrets/status":
      return secretsStatusNow();
    case "/api/delegate-types":
      return DELEGATE_TYPES;
    case "/api/acp-agents":
      return {
        agents: [
          { id: "proto", label: "proto (protoCLI)", command: "proto", args: ["--acp"] },
          { id: "claude", label: "Claude Code", command: "npx", args: ["-y", "@agentclientprotocol/claude-agent-acp"] },
        ],
      };
    case "/api/delegates":
      return DELEGATES;
    case "/api/plugins/installed":
      return { plugins: INSTALLED_PLUGINS };
    case "/api/plugins/catalog":
      // Discover directory (ADR 0059) — official entries with mixed install state.
      return {
        plugins: [
          {
            id: "artifact", name: "Artifact", category: "Generative UI", official: true,
            repo: "https://github.com/protoLabsAI/artifact-plugin",
            tagline: "Render HTML/SVG/Mermaid/React into a sandboxed iframe.",
            adds: ["tool", "view"], docs: "https://agent.protolabs.studio/docs/guides/plugins",
            bundled: false, installed: false, enabled: false,
          },
          {
            // No adds/docs — the shape a fork's own plugin-catalog.json may still have.
            id: "discord", name: "Discord", category: "Communication", official: true,
            repo: "https://github.com/protoLabsAI/discord-plugin",
            tagline: "Run your agent as a Discord bot.",
            bundled: false, installed: true, enabled: true,
          },
          {
            // Ships in core and is on: a state pill, never an Install button.
            id: "cowork", name: "Cowork", category: "Knowledge work", official: true,
            repo: "https://github.com/protoLabsAI/protoAgent/tree/main/plugins/cowork",
            tagline: "Office-document skills and knowledge-work habits.",
            bundled: true, installed: false, enabled: true, enabled_by: [],
          },
          {
            // On only because cowork's `enables:` turned it on (#3450).
            id: "execute_code", name: "Execute Code", category: "Knowledge work", official: true,
            repo: "https://github.com/protoLabsAI/protoAgent/tree/main/plugins/execute_code",
            tagline: "Run Python in a child process with a scrubbed environment and a timeout.",
            bundled: true, installed: false, enabled: true, enabled_by: ["cowork"],
          },
          {
            // Ships in core and is off by default.
            id: "telegram", name: "Telegram", category: "Communication", official: true,
            repo: "https://github.com/protoLabsAI/protoAgent/tree/main/plugins/telegram",
            tagline: "Chat with your agent from Telegram.",
            bundled: true, installed: false, enabled: false, enabled_by: [],
          },
        ],
      };
    case "/api/mcp/catalog": {
      // Curated common-MCP-server directory (quick-add picker). `installed` mirrors
      // whatever is already in the runtime roster.
      const configured = new Set(mcp.servers.map((s) => s.name));
      return {
        servers: [
          {
            id: "memory", name: "Memory", category: "Reasoning",
            tagline: "A persistent knowledge-graph memory.", requires: "node", official: true,
            template: { name: "memory", transport: "stdio", command: "npx", args: ["-y", "@modelcontextprotocol/server-memory"] },
            installed: configured.has("memory"),
          },
          {
            id: "filesystem", name: "Filesystem", category: "Files",
            tagline: "Read and write files under a directory you allow.", requires: "node", official: true,
            template: { name: "filesystem", transport: "stdio", command: "npx", args: ["-y", "@modelcontextprotocol/server-filesystem", "${path}"] },
            inputs: [{ key: "path", label: "Allowed directory", placeholder: "/data", required: true }],
            installed: configured.has("filesystem"),
          },
        ],
      };
    }
    case "/api/plugins/updates":
      // Per-plugin freshness (ADR 0027). Console-installed plugins are up to date
      // (their resolved_sha is the latest); the seeded fixtures exercise the other
      // states so the badge renders behind/pinned/error in the e2e.
      return {
        plugins: INSTALLED_PLUGINS.map((p) => {
          const seeded = PLUGIN_UPDATES[p.id];
          if (seeded) return { id: p.id, ...seeded };
          return {
            id: p.id, source_url: p.source_url, requested_ref: p.requested_ref,
            current_sha: p.resolved_sha, latest_sha: p.resolved_sha,
            behind: false, pinned: false, error: null,
          };
        }),
      };
    case "/api/plugins/workflows/list":
      return { workflows: WORKFLOWS };
    case "/api/plugins/workflows/runs":
      return { runs: [] }; // Pending Gates queue — nothing parked in the e2e
    case "/api/plugins/workflows/runs/all":
      return { runs: WORKFLOW_RUN_SUMMARIES };
    case "/api/plugins/workflows/runs/run-e2e-1":
      return WORKFLOW_RUN_RECORD;
    case "/api/plugins/workflows/research-and-brief/recipe":
      return { recipe: WORKFLOW_RECIPE_FULL };
    case "/api/theme":
      return { theme: null }; // per-agent theme (ADR 0042); null → DS defaults
    case "/api/fleet":
      return { agents: fleet.agents };
    case "/api/devices":
      return { devices: fleet.devices ?? [] };
    case "/api/push/keys":
      // Settings ▸ Devices ▸ "Notification key": push never enabled on the mock agent.
      return { keys: [], rotation_window_seconds: 30 * 86400, bindings_by_version: {} };
    case "/api/fleet/discover":
      // One discoverable sibling on the LAN (not in the fleet) — candidates for
      // add-as-delegate or add-to-fleet (remote member).
      return { discovered: fleet.agents.some((a) => a.name === "remy") ? [] : [
        { name: "remy", url: "http://192.168.5.50:7871", host: "192.168.5.50", port: 7871 },
      ] };
    case "/api/archetypes":
      // Held (preview) archetypes ride only the explicit opt-in, before Custom (kept last).
      return params.get("include_held") === "1"
        ? { archetypes: [...ARCHETYPES.slice(0, -1), ...HELD_ARCHETYPES, ARCHETYPES[ARCHETYPES.length - 1]] }
        : { archetypes: ARCHETYPES };
    case "/api/activity":
      return ACTIVITY_HISTORY;
    case "/api/inbox":
      return INBOX_ITEMS;
    case "/api/prompts/last":
      return { enabled: true, call: PROMPT_CALL };
    case "/api/prompts/task-e2e-1": // the canned A2A turn's taskId
      return { enabled: true, calls: [PROMPT_CALL] };
    case "/api/runs/task-e2e-1": // the canned A2A turn's run (#4726): a subagent with a failed coder under it
      return {
        run_id: "task-e2e-1",
        resolved_from: "",
        edges: [
          { edge_id: 1, at: "2026-11-01T10:00:40Z", from_agent: "protoAgent", to_kind: "subagent", to_name: "research", what: "find the sources",
            session_id: "s", task_id: "", outcome: "ok", error: "", duration_ms: 30000, cost_usd: 0.21, origin: "task",
            edge_uuid: "e2e-edge-1", parent_uuid: "", run_id: "task-e2e-1", completion: "complete", nudges: 1 },
          { edge_id: 2, at: "2026-11-01T10:00:35Z", from_agent: "protoAgent", to_kind: "acp", to_name: "codex", what: "patch the parser",
            session_id: "s", task_id: "coder:codex:1", outcome: "failed", error: "timed out after 600s", duration_ms: 20000, cost_usd: 0.13,
            origin: "delegate_to", edge_uuid: "e2e-edge-2", parent_uuid: "e2e-edge-1", run_id: "task-e2e-1", completion: "", nudges: 0 },
        ],
        turns: [{ task_id: "task-e2e-1", session_id: "s", state: "completed", success: 1, model: "mock-model", input_tokens: 1200,
          output_tokens: 300, total_tokens: 1500, cache_read_input_tokens: 0, cache_creation_input_tokens: 0, cost_usd: 0.08,
          duration_ms: 4000, llm_calls: 2, tool_calls: 5, created_at: "2026-11-01T10:00:00Z", ended_at: "2026-11-01T10:03:12Z",
          trace_id: "", run_id: "task-e2e-1" }],
        live: [],
        langfuse_trace_url_template: null,
        tracing_enabled: false,
      };
    case "/api/telemetry/spend-cap":
      // Work's "Unattended spend today" block: a quiet running reading, well under both
      // limits, so the block draws no callout, alert or button in unrelated specs.
      return { day: new Date().toISOString().slice(0, 10), cost_usd: 2.1, total_tokens: 184000, enabled: true,
        meter_available: true, daily_cost_hard_limit: 10, daily_token_hard_limit: 1000000,
        daily_cost_soft_limit: 0, daily_token_soft_limit: 0, approved_today: false, decision_id: null, paused: false };
    case "/api/telemetry/summary":
      return telemetryOff ? { enabled: false, summary: null } : { enabled: true, summary: TELEMETRY_SUMMARY };
    case "/api/telemetry/recent":
      return telemetryOff
        ? { enabled: false, turns: [], langfuse_trace_url_template: null, tracing_enabled: false }
        : {
            enabled: true,
            turns: TELEMETRY_TURNS,
            langfuse_trace_url_template: "https://langfuse.example.com/project/p1/traces/{trace_id}",
            // #3017 — the surface renders "off" in the Trace column when this is false.
            tracing_enabled: true,
          };
    case "/api/telemetry/insights":
      return telemetryOff ? { enabled: false, insights: null } : { enabled: true, insights: TELEMETRY_INSIGHTS };
    case "/api/playbooks":
      return { enabled: true, playbooks };
    case "/api/knowledge/search": {
      // An empty `q` is a LISTING (what the Knowledge surface opens on); a non-empty one is
      // a SEARCH, and this mock has to actually perform it. Returning the whole store for
      // every query was survivable while only the surface called this route and only ever
      // with `q=""` — but the ⌘K provider (#3293) queries it on every keystroke in every
      // spec, so an unfiltered answer puts knowledge rows under queries like `shortcuts`
      // and `zzqqxx-nothing-matches-this`, stealing Enter from the row the spec meant to
      // run and turning "No matches" into a list. Two specs caught exactly that.
      const q = (params.get("q") || "").trim();
      const prefix = params.get("prefix") === "1";
      const results = q ? knowledgeChunks.filter((c) => matchesKnowledge(c, q, prefix)) : knowledgeChunks;
      return {
        enabled: true, query: q, results,
        stats: {
          total: results.length,
          commons: results.filter((c) => c.tier === "commons").length,
        },
      };
    }
    case "/api/flags":
      // Developer flags (ADR 0068). channel "dev" so the Developer panel is visible in e2e.
      // A stored override (PUT /api/flags/<id>, below) is applied the way the server does.
      return withFlagOverrides({
        channel: "dev",
        flags: [
          { id: "chat.new_dashboard", description: "Preview of the redesigned dashboard.", tier: "beta", owner: "kj", remove_by: "v1.0", enabled: true, source: "channel" },
          { id: "chat.experimental_widget", description: "An in-progress widget.", tier: "dev", owner: "kj", remove_by: "", enabled: true, source: "channel" },
          // The REAL chat.compact flag (runtime/flags.py) — enabled so commands.spec sees
          // /compact in the slash menu; the flag-off path is covered via ?flag:chat.compact=off.
          { id: "chat.compact", description: "/compact — summarize + archive a chat thread.", tier: "dev", owner: "kj", remove_by: "2026-09-01", enabled: true, source: "channel" },
          // The REAL secrets-panel flag (runtime/flags.py) — tier "dev", so it resolves ON in
          // this channel "dev" mock. Settings ▸ Secrets is visible in e2e exactly as on dev;
          // its flag-off (prod) path is covered by the source-level secretsGate.test unit test.
          { id: "secrets-panel", description: "Settings ▸ Secrets — external secrets manager panel.", tier: "dev", owner: "kj", remove_by: "2026-10-01", enabled: true, source: "channel" },
        ],
      });
    default:
      return null;
  }
}

// A held turn whose durable task reports a chosen state (#3972): the stalled-stream
// watchdog consults GetTask once the frames stop, so the state it reads there is what the
// spec drives — `rejected` must settle as an error, `unspecified` must not spin forever.
const HELD_TASK = /^task-e2e-held-([a-z_]+)$/;
function heldTaskId(prompt) {
  const m = /hold the turn open, task ([a-z_]+)/i.exec(prompt);
  return m ? `task-e2e-held-${m[1].toLowerCase()}` : null;
}

// A turn still RUNNING when the browser reloads (x-e2e-pretool-midturn): a reasoning model
// streamed a sentence, then called a tool that is still going. The durable task keeps the
// answer as ONE flattened artifact and the work frames in history, each stamped with the
// answer-text offset it streamed at (a2a_impl TEXT_OFFSET_META) — what lets the replay put
// the sentence back ABOVE the tool, as the live turn drew it, instead of folding it into
// "Working…". Served by the session turns route (cold hydration) and as the opening frame
// of the held-open SubscribeToTask stream (the reattach).
export const PRETOOL_SESSION = "chat-pretool";
export const PRETOOL_TASK = "task-pretool-live";
export const PRETOOL_SENTENCE = "I am protoAgent, a plugin-extensible desktop agent.";
function pretoolTask() {
  return {
    id: PRETOOL_TASK,
    contextId: PRETOOL_SESSION,
    status: { state: "TASK_STATE_WORKING" },
    artifacts: [{ parts: [{ text: PRETOOL_SENTENCE }] }],
    history: [
      { role: "ROLE_USER", parts: [{ text: "Introduce yourself, then note it" }] },
      {
        role: "ROLE_AGENT",
        parts: [{ data: { text: "A sentence first, then the note." }, metadata: { mimeType: "application/vnd.protolabs.reasoning-v1+json" } }],
        metadata: { "protoagent/textOffset": 0 },
      },
      {
        role: "ROLE_AGENT",
        parts: [],
        metadata: {
          "https://proto-labs.ai/a2a/ext/tool-call-v1": { toolCallId: "pretool-n1", name: "append_note", phase: "started", args: "{}" },
          "protoagent/textOffset": PRETOOL_SENTENCE.length,
        },
      },
    ],
  };
}

// POST /a2a message/stream → SSE of the canned frames for this prompt.
async function handleA2AStream(req, res, body) {
  const params = body.params || {};
  const prompt = (params.message?.parts || [])
    .filter((p) => p.kind === "text" || p.kind === undefined)
    .map((p) => p.text)
    .join("");
  // The console's session id — the contextId it stamps on the message, and the same id
  // the steer POST carries in its path. That correspondence is what lets a parked turn
  // pick up its OWN interjection and no one else's.
  const sessionId = params.message?.contextId || params.contextId || "e2e-ctx";
  if (await handleLivePark(res, body, prompt, sessionId)) return;
  const frames = buildFrames({
    rpcId: body.id ?? "1",
    // Echo the contextId the console sent (it rides on the MESSAGE, like the real server,
    // which mirrors message.context_id back onto every frame). The console now drops frames
    // whose contextId != its sessionId (frameIsForeign, #1399); a mock that didn't echo the
    // real contextId would have all its frames rejected and render nothing.
    contextId: sessionId,
    // "hold the turn open, task STATE": the held turn's task reports STATE on GetTask (see
    // HELD_TASK) — what the stalled-stream watchdog reads when the frames stop (#3972).
    taskId: heldTaskId(prompt) ?? "task-e2e-1",
    prompt,
  });

  res.writeHead(200, {
    "content-type": "text/event-stream",
    "cache-control": "no-cache",
    connection: "keep-alive",
  });
  // A turn a spec can HOLD OPEN: stream only the opening frames (so the surface
  // enters its "streaming" / steering state) and never the terminal frame, until
  // the client disconnects. Lets the mid-turn steering ✕-cancel e2e (#1103) keep a
  // turn running deterministically instead of racing the ~40ms-gapped frames.
  // Both hold-open branches arm the disconnect listener BEFORE writing anything: the
  // frames are ~40ms apart, so a client that closes mid-write would otherwise fire
  // `close` before the listener existed, and the await below would hang on an event
  // that already happened — a wedged mock handler for the rest of the run.
  const clientGone = new Promise((resolve) => req.once("close", resolve));
  const holdAfter = /hold the turn open/i.test(prompt)
    ? 2 // opening frames only — the surface enters its streaming/steering state (#1103)
    : /hold the tool open/i.test(prompt)
      ? 3 // ...through the tool's START frame, so a tool card stays RUNNING (#2348)
      : 0;
  if (holdAfter) {
    for (const frame of frames.slice(0, holdAfter)) {
      res.write(`data: ${JSON.stringify(frame)}\r\n\r\n`);
      await new Promise((r) => setTimeout(r, 40));
    }
    await clientGone;
    return res.end();
  }
  // A SLOW turn stretches the frame gaps so a spec can interleave real actions
  // mid-stream (reload a sibling tab, fire the self-heal) — the #1938 repro shape:
  // a 20–60s image-tool turn, scaled down to CI time.
  const gap = /SLOW/i.test(prompt) ? 300 : 40;
  // "STEER ME": a turn that WAITS for the operator to interject. It streams its
  // opening narration, parks until a steer arrives, announces it as CONSUMED — which
  // is what makes the console split its live bubble to place the interjection inline
  // (#3150) — then finishes normally, terminal full-turn frame and all. That whole
  // sequence in ONE turn is the shape behind the doubled-answer regression the
  // double-render specs guard, and parking is what makes it raceless: the spec never
  // has to land a keystroke inside a frame gap.
  // "STEER LATE" parks at the last moment instead — after the whole answer has
  // streamed, just before the terminal frame — so the split freezes EVERYTHING and
  // the continuation opens for text that never comes. That turn has to settle
  // without leaving a blank bubble under the answer.
  const parkBefore = /STEER LATE/i.test(prompt) ? frames.length - 2 : /STEER ME/i.test(prompt) ? 3 : -1;
  // "PARK THE TOOL": stream through the tool's START frame — its card is RUNNING in the live
  // spotlight — then park until the spec releases it (POST /api/__test__/turns/<session>/release),
  // and finish NORMALLY: tool end, answer, terminal frame. "hold the tool open" can't do this
  // (it only ends when the client disconnects, which is a stop, not a settle); this is the
  // ordinary live → settled transition on a card the spec has already touched, which is what
  // e2e/toolcard-settle.spec.ts needs. The release is registered BEFORE the first frame is
  // written, so a spec that releases the moment it sees the running card can never beat it.
  const toolEndIndex = frames.findIndex(
    (f) => f.result?.status?.message?.metadata?.[TOOL_CALL_EXT_URI]?.phase === "completed",
  );
  let released = null;
  if (/PARK THE TOOL/i.test(prompt) && toolEndIndex > 0) {
    released = new Promise((resolve) => releasableTurns.set(sessionId, resolve));
  }
  for (const [index, frame] of frames.entries()) {
    if (released && index === toolEndIndex) {
      // Bounded, like STEER ME's park: a spec that fails before releasing must not leave this
      // handler (and its timer) alive for the rest of the worker's run.
      await Promise.race([released, clientGone, new Promise((r) => setTimeout(r, 15_000))]);
      releasableTurns.delete(sessionId);
    }
    if (index === parkBefore) {
      const parked = { items: [] };
      parkedTurns.set(sessionId, parked);
      const until = Date.now() + 10_000;
      while (!parked.items.length && Date.now() < until) await new Promise((r) => setTimeout(r, 25));
      parkedTurns.delete(sessionId);
      const { items } = parked;
      if (items.length) {
        const marker = steerConsumedFrame({
          rpcId: body.id ?? "1",
          contextId: frame.result.contextId,
          taskId: frame.result.taskId ?? frame.result.id,
          items,
        });
        res.write(`data: ${JSON.stringify(marker)}\r\n\r\n`);
        await new Promise((r) => setTimeout(r, gap));
      }
    }
    // CRLF frame separator — the a2a-sdk emits SSE with `\r\n\r\n`, not `\n\n`.
    // The mock must mirror that so this e2e exercises the real wire shape: an
    // LF-only mock hid a browser-blanking CRLF parse bug in the client.
    res.write(`data: ${JSON.stringify(frame)}\r\n\r\n`);
    // Small gap so the "working/tool" frames are observably distinct from the
    // terminal artifact (mirrors real tool latency; lets running→done show).
    await new Promise((r) => setTimeout(r, gap));
  }
  res.end();
}

// "PARK_ASK_HUMAN <label>" parks the turn LIVE in an `ask_human` call (#3956), the real
// server's shape: the tool's START frame, then an input-required status carrying the
// question — and the stream CLOSES there (the SDK ends SendStreamingMessage at an interrupted
// state) with no end frame for the call. The answer (`hitl_resume` on that task id, A2A
// §3.4.3) continues the same task: the call ends and the turn completes, echoing the answer
// and the task it landed on so a spec can see the RIGHT task was resumed.
async function handleLivePark(res, body, prompt, sessionId) {
  const message = body.params?.message ?? {};
  const resumeTaskId = message.taskId ? String(message.taskId) : "";
  const answering = message.metadata?.hitl_resume === true && liveParks.has(resumeTaskId);
  const park = /PARK_ASK_HUMAN\s+(\S+)/.exec(prompt);
  // A plain message into a session parked here (#3963): held, and re-parked on a new task.
  const reparkFrom =
    !answering && !park && !resumeTaskId && message.metadata?.hitl_resume !== true
      ? [...liveParks.entries()].find(([, entry]) => entry.sessionId === sessionId)?.[0] ?? ""
      : "";
  if (!answering && !park && !reparkFrom) return false;
  const rpcId = body.id ?? "1";
  const wrap = (result) => ({ jsonrpc: "2.0", id: rpcId, result });
  const status = (taskId, state, extra = {}) =>
    wrap({ kind: "status-update", taskId, contextId: sessionId, status: { state, ...extra } });
  res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-cache", connection: "keep-alive" });
  const send = async (frame) => {
    res.write(`data: ${JSON.stringify(frame)}\r\n\r\n`);
    await new Promise((r) => setTimeout(r, 40));
  };
  if (answering) {
    const { sessionId: owner } = liveParks.get(resumeTaskId);
    liveParks.delete(resumeTaskId);
    await send(status(resumeTaskId, "working", {
      message: {
        role: "agent",
        parts: [{ kind: "text", text: "✅ ask_human" }],
        metadata: { [TOOL_CALL_EXT_URI]: { toolCallId: "ask-1", name: "ask_human", phase: "completed", result: prompt } },
      },
    }));
    await send(wrap({
      kind: "artifact-update",
      taskId: resumeTaskId,
      contextId: sessionId,
      artifact: { artifactId: resumeTaskId, parts: [{ kind: "text", text: `You like ${prompt}. (resumed ${resumeTaskId} in ${owner})` }] },
      lastChunk: true,
    }));
    await send(status(resumeTaskId, "completed"));
    recordDurableTurn(owner, {
      task_id: resumeTaskId,
      state: "TASK_STATE_COMPLETED",
      last_updated: new Date().toISOString(),
      text: `You like ${prompt}.`,
      status: { state: "TASK_STATE_COMPLETED" },
      artifacts: [{ parts: [{ text: `You like ${prompt}.` }] }],
    });
    res.end();
    return true;
  }
  if (reparkFrom) {
    const { question } = liveParks.get(reparkFrom);
    const successor = `task-paused-ask_human-repark${++reparkSeq}-${sessionId}`;
    liveParks.delete(reparkFrom);
    liveParks.set(successor, { sessionId, question, history: [{ role: "ROLE_USER", parts: [{ text: prompt }] }] });
    await send(wrap({ kind: "task", id: successor, contextId: sessionId, status: { state: "submitted" }, artifacts: [] }));
    await send(status(successor, "working"));
    await send(status(successor, "input-required", {
      message: { role: "agent", parts: [{ kind: "data", data: { question }, metadata: { mimeType: HITL_MIME } }] },
    }));
    const parkedAt = Date.now();
    recordDurableTurn(sessionId, {
      task_id: successor,
      state: "TASK_STATE_INPUT_REQUIRED",
      last_updated: new Date(parkedAt).toISOString(),
      text: "",
      status: {
        state: "TASK_STATE_INPUT_REQUIRED",
        message: { role: "ROLE_AGENT", parts: [{ data: { question }, metadata: { mimeType: HITL_MIME } }] },
      },
      artifacts: [],
      history: [{ role: "ROLE_USER", parts: [{ text: prompt }] }],
    });
    // The old task's settle lands just AFTER the new one parked — so its last change is later.
    await new Promise((r) => setTimeout(r, 50));
    const old = (durableTurns.get(sessionId) ?? []).find((r) => r.task_id === reparkFrom);
    supersededTasks.set(reparkFrom, { sessionId, successor, history: old?.history ?? [] });
    recordDurableTurn(sessionId, {
      task_id: reparkFrom,
      state: "TASK_STATE_COMPLETED",
      last_updated: new Date(parkedAt + 50).toISOString(),
      status: supersededTask(reparkFrom).status,
    });
    res.end();
    return true;
  }
  const taskId = `task-paused-ask_human-live-${sessionId}`;
  const question = `Which fruit goes with ${park[1]}?`;
  // "PARK_ASK_HUMAN PLUGINFORM": a plugin composer form (#1701) on the same input-required
  // frame. It parks no graph (its redeem completes the task server-side), so the console
  // must NOT leave the turn paused.
  if (park[1] === "PLUGINFORM") {
    const formTask = `task-plugin-form-${sessionId}`;
    await send(wrap({ kind: "task", id: formTask, contextId: sessionId, status: { state: "submitted" }, artifacts: [] }));
    await send(status(formTask, "input-required", {
      message: {
        role: "agent",
        parts: [{
          kind: "data",
          data: { question: "Plugin form question?", plugin_callback_id: "cb-e2e-1" },
          metadata: { mimeType: HITL_MIME },
        }],
      },
    }));
    res.end();
    return true;
  }
  liveParks.set(taskId, { sessionId, question });
  // "DROPNET" drops the socket only once its spec has SEEN the park (the form is up) and
  // releases it (POST /api/__test__/turns/<session>/release). A drop on a timer can reach the
  // browser before it has read the input-required frame, and Chromium then discards the
  // unread bytes: from the console's side the stream failed BEFORE the park, which is a
  // different case from the one the spec covers. Registered before the first frame is
  // written, so a spec that releases the moment the form paints can never beat it.
  const dropReleased =
    park[1] === "DROPNET" ? new Promise((resolve) => releasableTurns.set(sessionId, resolve)) : null;
  recordDurableTurn(sessionId, {
    task_id: taskId,
    state: "TASK_STATE_INPUT_REQUIRED",
    last_updated: new Date().toISOString(),
    text: "",
    status: {
      state: "TASK_STATE_INPUT_REQUIRED",
      message: { role: "ROLE_AGENT", parts: [{ data: { question }, metadata: { mimeType: HITL_MIME } }] },
    },
    artifacts: [],
    history: askHumanHistory(prompt, question),
  });
  await send(wrap({ kind: "task", id: taskId, contextId: sessionId, status: { state: "submitted" }, artifacts: [] }));
  await send(status(taskId, "working", {
    message: {
      role: "agent",
      parts: [{ kind: "text", text: "🔧 ask_human" }],
      metadata: { [TOOL_CALL_EXT_URI]: { toolCallId: "ask-1", name: "ask_human", phase: "started", args: JSON.stringify({ question }) } },
    },
  }));
  // "HOLDPARK" (#5514): the task is parked server-side, but the stream HOLDS before its
  // input-required frame until the browser drops it (a reload), bounded like DROPNET. The
  // console has the task id and nothing else, the shape a reload in a turn's first seconds
  // finds; only the saved task id can bring the question back.
  if (park[1] === "HOLDPARK") {
    await Promise.race([new Promise((r) => res.once("close", r)), new Promise((r) => setTimeout(r, 15_000))]);
    res.end();
    return true;
  }
  await send(status(taskId, "input-required", {
    message: { role: "agent", parts: [{ kind: "data", data: { question }, metadata: { mimeType: HITL_MIME } }] },
  }));
  // The stream fails AFTER the park (#3956 review): "DROPNET" drops the socket, "ERRFRAME"
  // sends a JSON-RPC error frame. The task is still parked server-side either way.
  if (dropReleased) {
    // Bounded, like PARK THE TOOL: a spec that fails before releasing must not leave this
    // handler (and its timer) alive for the rest of the worker's run.
    await Promise.race([dropReleased, new Promise((r) => res.once("close", r)), new Promise((r) => setTimeout(r, 15_000))]);
    releasableTurns.delete(sessionId);
    res.destroy();
    return true;
  }
  if (park[1] === "ERRFRAME") {
    await send({ jsonrpc: "2.0", id: rpcId, error: { code: -32000, message: "stream failed after the park" } });
  }
  res.end();
  return true;
}

// The policy is left off where production sends none: the desktop shell (`?__apiPort=` — the
// Tauri webview loads its bundled console, no header) and a test that asks (`x-e2e-csp: off`).
function wantsCsp(req, search) {
  return Boolean(CONSOLE_CSP) && !/[?&]__apiPort=/.test(search || "") && req?.headers?.["x-e2e-csp"] !== "off";
}

async function serveStatic(pathname, res, req = null, search = "") {
  // The SPA is built with base "/app/". Map "/app/x" → dist/x, root-level
  // assets pass through, unknown app routes fall back to index.html (SPA).
  let rel = pathname.startsWith("/app/") ? pathname.slice("/app/".length) : pathname.replace(/^\//, "");
  if (rel === "" || rel === "app") rel = "index.html";
  let filePath = normalize(join(DIST, rel));
  if (!filePath.startsWith(DIST)) {
    res.writeHead(403).end("forbidden");
    return;
  }
  try {
    const info = await stat(filePath);
    if (info.isDirectory()) filePath = join(filePath, "index.html");
  } catch {
    filePath = join(DIST, "index.html"); // SPA fallback
  }
  try {
    const data = await readFile(filePath);
    // Plugin preview (#4809): seed the layout into localStorage BEFORE the SPA boots, so the
    // preview mounts the view(s) the operator asked for. Only when the CLI exported a seed
    // (PLUGIN_PREVIEW_LAYOUT) — the e2e seeds via addInitScript, so the default stays untouched.
    if (PLUGIN_PREVIEW_LAYOUT_SEED && filePath.endsWith("index.html")) {
      const { key, value } = PLUGIN_PREVIEW_LAYOUT_SEED;
      const seed = `<script>try{localStorage.setItem(${JSON.stringify(key)},${JSON.stringify(value)});}catch(e){}</script>`;
      let html = data.toString("utf8");
      html = html.includes("<head>") ? html.replace("<head>", "<head>" + seed) : seed + html;
      res.writeHead(200, { "content-type": MIME[".html"] });
      res.end(html);
      return;
    }
    const head = { "content-type": MIME[extname(filePath)] || "application/octet-stream" };
    if (filePath.endsWith("index.html") && wantsCsp(req, search)) head["content-security-policy"] = CONSOLE_CSP;
    // The push worker and the manifest, with the headers src/operator_api/web.py sends
    // (`_INSTALL_ASSETS`): revalidated every time, and the worker under its own policy.
    if (rel === "sw.js" || rel === "manifest.webmanifest") head["cache-control"] = "no-cache";
    if (rel === "sw.js") head["content-security-policy"] = "default-src 'none'; img-src 'self'";
    res.writeHead(200, head);
    res.end(data);
  } catch {
    res.writeHead(404).end("not found");
  }
}

// 320×180 solid-lavender PNG served for GET /media/* (markdown image chrome e2e).
const E2E_MEDIA_PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAUAAAAC0CAIAAABqhmJGAAABk0lEQVR42u3TAQkAAAzDsLm/iLu8gusYBKKg0OwcUCoSgIEBAwMGBgMDBgYMDBgYDAwYGDAwGBgwMGBgwMBgYMDAgIEBA4OBAQMDBgYDAwYGDAwYGAwMGBgwMGBgMDBgYMDAYGDAwICBAQODgQEDAwYGA6sABgYMDBgYDAwYGDAwYGAwMGBgwMBgYMDAgIEBA4OBAQMDBgYMDAYGDAwYGAwMGBgwMGBgMDBgYMDAgIHBwICBAQODgQEDAwYGDAwGBgwMGBgMDBgYMDBgYDAwYGDAwICBwcCAgQEDg4EBAwMGBgwMBgYMDBgYMDAYGDAwYGAwMGBgwMCAgcHAgIEBAwMGBgMDBgYMDAYGDAwYGDAwGBgwMGBgMDBgYMDAgIHBwICBAQMDBgYDAwYGDAwGBgwMGBgwMBgYMDBgYMDAYGDAwICBwcCAgQEDAwYGAwMGBgwMBlYBDAwYGDAwGBgwMGBgwMBgYMDAgIHBwICBAQMDBgYDAwYGDAwYGAwMGBgwMBgYMDBgYMDAYGDAwICBAQNDtwd61K9e9p0rRQAAAABJRU5ErkJggg==",
  "base64",
);

// Opt-in reload diagnostics: bounded per-test scopes, no bodies or credentials.
const requestLifecycles = new Map();
let lifecycleId = 0;
function recordLifecycle(req, res, pathname) {
  const scope = req.headers["x-e2e-lifecycle"];
  if (typeof scope !== "string" || !/^[a-zA-Z0-9-]{1,80}$/.test(scope)) return;
  if (!requestLifecycles.has(scope)) {
    if (requestLifecycles.size >= 32) requestLifecycles.delete(requestLifecycles.keys().next().value);
    requestLifecycles.set(scope, []);
  }
  const events = requestLifecycles.get(scope);
  const id = ++lifecycleId;
  res.setHeader("x-e2e-request-id", String(id));
  const record = (event) => {
    if (events.length >= 2000) events.shift();
    events.push({
      id, event, time: Date.now(), method: req.method, pathname,
      origin: req.headers.origin ?? null,
      preflightMethod: req.headers["access-control-request-method"] ?? null,
      preflightHeaders: req.headers["access-control-request-headers"] ?? null,
      status: res.headersSent ? res.statusCode : null,
      headersSent: res.headersSent, finished: res.writableFinished,
      allowOrigin: res.getHeader("access-control-allow-origin") ?? null,
      allowCredentials: res.getHeader("access-control-allow-credentials") ?? null,
      allowMethods: res.getHeader("access-control-allow-methods") ?? null,
      allowHeaders: res.getHeader("access-control-allow-headers") ?? null,
    });
  };
  record("request");
  req.once("aborted", () => record("aborted"));
  res.once("finish", () => record("finish"));
  res.once("close", () => record("close"));
}

/** Log one line (plus the stack) for a mock-server failure. stderr on purpose: Playwright's
 *  `webServer` pipes it into the run output as `[WebServer] …`, and the supervisor
 *  (mock-server-run.mjs) keeps its tail as the "last error" if the process then exits. */
function logFailure(what, err) {
  console.error(`[e2e mock] ${what}: ${err?.stack || err}`);
}

/** A request handler rejected or threw (#5712). Before this existed the rejection was unhandled
 *  and ended the node process, so one bad request turned into "Connection refused" for every
 *  later test. Now the failure costs that request only: it is logged with its method and path
 *  and answered 500, and the server keeps serving. */
function failRequest(req, res, err) {
  const where = `${req.method} ${req.url}`;
  // The client closed the connection before its request body arrived (WebKit does this to an
  // in-flight POST when the page closes or reloads): reading the body rejects with
  // `Error: aborted` / ECONNRESET. Nobody is left to answer; say so and release the socket.
  if (!req.complete && req.destroyed) {
    console.error(`[e2e mock] ${where}: client closed the connection mid-request (${err?.code || err?.message || err})`);
    res.destroy();
    return;
  }
  logFailure(`${where} handler failed`, err);
  try {
    if (res.headersSent) res.destroy();
    else sendJson(res, { detail: "e2e mock handler error", error: String(err?.message || err) }, 500);
  } catch (e) {
    logFailure(`${where} could not answer 500`, e);
  }
}

async function handleRequest(req, res) {
  const url = new URL(req.url, `http://localhost:${PORT}`);
  // Deliberate failure, for the resilience spec (mock-server-resilience.spec.ts): a handler
  // that throws must cost this request a logged 500, not the process.
  if (url.pathname === "/__e2e/throw") {
    if (url.searchParams.get("late") === "1") {
      res.writeHead(200, { "content-type": "text/plain" });
      res.write("partial");
    }
    await null;
    throw new Error("e2e deliberate handler failure");
  }
  if (url.pathname === "/csp-report" && req.method === "POST") {
    let body = "";
    for await (const chunk of req) {
      body += chunk;
      if (body.length > 16384) break;
    }
    try {
      appendFileSync(CSP_VIOLATIONS, body.replace(/\s+/g, " ") + "\n");
    } catch {
      /* the teardown reports a missing file as clean */
    }
    res.writeHead(204).end();
    return;
  }
  if (url.pathname === "/__e2e/request-lifecycle" && req.method === "GET") {
    return sendJson(res, requestLifecycles.get(req.headers["x-e2e-lifecycle"]) ?? []);
  }
  recordLifecycle(req, res, url.pathname);
  // Minimal engine control: a handled same-origin fetch during document teardown.
  // No console code, storage, routing interception or CORS policy participates.
  if (url.pathname === "/__e2e/unload-fetch") {
    res.writeHead(200, { "content-type": "text/html" });
    return res.end('<script>addEventListener("pagehide", () => { fetch("/__e2e/unload-target").catch(() => {}); });</script>');
  }
  if (url.pathname === "/__e2e/unload-target") return sendJson(res, { ok: true });

  // Fleet slug proxy (ADR 0042): /agents/<slug>/<path> is the hub re-proxying the console to a
  // specific agent. The mock strips the /agents/<slug> prefix and serves the same handlers.
  const pathname = url.pathname.replace(/^\/agents\/[^/]+/, "") || url.pathname;

  // This request's memory scope (keyed by the `x-e2e-memory` header; "default" otherwise).
  // The handlers below use these aliases exactly as before — only the /reset and /mode
  // routes rebind the scope object (and these locals) wholesale.
  const memScope = memoryFor(req);
  let memory = memScope.data;
  let memoryMode = memScope.mode;

  // Bearer-gate mode (see the GATE_* block above): a context that booted with
  // ?gated=1 gets real 401 semantics on everything non-public. No Playwright
  // route interception anywhere, so subresource loads and EventSource face the
  // same gate a real browser does against a token-gated deployment.
  if (gateActive(req, url)) {
    if (url.searchParams.get("gated") === "1") {
      // Arm the cookie on the (public) boot document so the whole context stays gated.
      res.setHeader("Set-Cookie", `${GATE_COOKIE}=1; Path=/; SameSite=Lax`);
    }
    const authed = (req.headers.authorization || "") === `Bearer ${GATE_TOKEN}`;
    // Both EventSource routes take the query token, mirroring auth.py's _SSE_QUERY_TOKEN_PATHS.
    // Accepting it on /api/events alone 401'd every authed attendance stream (#5386); its
    // backoff reconnects then landed at random inside the spec's "no post-auth 401s" window.
    const sseAuthed = GATE_SSE_PATHS.includes(pathname) && url.searchParams.get("token") === GATE_SSE_TOKEN;
    if (!authed && !sseAuthed && !gateIsPublic(pathname)) {
      return sendJson(res, { detail: "Unauthorized" }, 401);
    }
    // The sse-token mint — BEHIND the bearer check above, like the real route.
    // Gated mode only: the ungated default keeps 404ing it so events.spec.ts
    // still covers the events client's tokenless open-mode fallback.
    if (pathname === "/api/sse-token" && req.method === "GET") {
      // A PROXIED mint (`/agents/<slug>/api/sse-token`) is answered by the MEMBER, so it carries
      // the member's signature — which the hub's gate above can never verify (#4292). Model that:
      // only the hub's own mint opens a stream through the gate.
      const proxied = url.pathname.startsWith("/agents/");
      return sendJson(res, { token: proxied ? "e2e-member-minted-sse-token" : GATE_SSE_TOKEN });
    }
  }

  // Plugin preview routing (#4809) — only matches the plugin under preview, so it's a no-op
  // for every other spec (previewDescFor returns null without the CLI env / e2e header).
  {
    const desc = previewDescFor(req);
    if (desc) {
      // DATA router: /api/plugins/<id>/* → the CLI's uvicorn app (its REAL routers). The e2e
      // leaves PLUGIN_PREVIEW_URL unset and drives the view via the bus, so this stays inert there.
      if (PLUGIN_PREVIEW_URL && pathname.startsWith(`/api/plugins/${desc.id}/`)) {
        return proxyToPreview(pathname, url.search, req, res);
      }
      // VIEW page: /plugins/<id>/* → proxy to the CLI's app, or (e2e) serve the fixture's real
      // page off disk, like the artifact shell below.
      const m = req.method === "GET" && pathname.match(/^\/plugins\/([\w-]+)\/(.*)$/);
      if (m && m[1] === desc.id) {
        if (PLUGIN_PREVIEW_URL) return proxyToPreview(pathname, url.search, req, res);
        const rel = (m[2] || "view").replace(/\?.*$/, "");
        const file = rel === "view" ? "view.html" : rel.replace(/[^\w./-]/g, "");
        const abs = normalize(join(FIXTURES, desc.id, "public", file));
        if (!abs.startsWith(normalize(join(FIXTURES, desc.id, "public")))) {
          res.writeHead(403).end("forbidden");
          return;
        }
        try {
          const data = await readFile(abs);
          res.writeHead(200, { "content-type": MIME[extname(file)] || "text/html; charset=utf-8" });
          res.end(data);
        } catch {
          res.writeHead(404).end("not found");
        }
        return;
      }
    }
  }

  // Artifact panel: the REAL plugin shell (shell.html as /view, shell.js, the vendored libs),
  // read from plugins/artifact at request time — so a shell.js change needs no console rebuild
  // — against the canned ARTIFACT_STORE. Everything else about the plugin stays in pytest.
  if (pathname.startsWith("/plugins/artifact/") && req.method === "GET") {
    const rest = pathname.slice("/plugins/artifact/".length);
    const vendor = rest.startsWith("vendor/") && /^[\w.-]+$/.test(rest.slice("vendor/".length));
    const file = rest === "view" ? "shell.html" : rest === "shell.js" || vendor ? rest : null;
    if (!file) {
      res.writeHead(404).end("not found");
      return;
    }
    try {
      const data = await readFile(join(ARTIFACT_PLUGIN, file));
      res.writeHead(200, {
        "content-type": MIME[extname(file)] || "application/octet-stream",
        // The sandboxed artifact frame is an opaque origin, so its vendor loads (SRI'd UMD
        // scripts, ES modules) are CORS fetches — the real vendor route sends this header too.
        "access-control-allow-origin": "*",
        "cache-control": "no-cache",
      });
      res.end(data);
    } catch {
      res.writeHead(404).end("not found");
    }
    return;
  }
  // The heavy PDF behind artifact-pdf-offthread.spec.ts, served as real HTTP bytes (see
  // pdfFixture.mjs for why not page.route).
  if (pathname === `/api/plugins/artifact/artifact/${HEAVY_PDF_ID}/blob` && req.method === "GET") {
    const body = heavyPdf();
    res.writeHead(200, { "content-type": "application/pdf", "content-length": body.length });
    res.end(body);
    return;
  }
  if (pathname === "/api/plugins/artifact/history" && req.method === "GET") {
    return sendJson(res, ARTIFACT_STORE);
  }
  if (pathname === "/api/plugins/artifact/refs" && req.method === "GET") {
    // The artifact-ref chips' metadata (#3617), off the same canned store.
    const ids = (url.searchParams.get("ids") || "").split(",").filter(Boolean);
    const artifacts = {};
    for (const a of ARTIFACT_STORE.artifacts) {
      if (!ids.includes(a.id)) continue;
      const total = a.version_count || a.versions.length;
      artifacts[a.id] = { title: a.title, kind: a.kind, version_count: total, oldest: total - a.versions.length + 1 };
    }
    return sendJson(res, { artifacts });
  }
  if (pathname === "/api/plugins/artifact/render-status" && req.method === "POST") {
    return sendJson(res, { ok: true, recorded: false });
  }

  // Non-streaming chat send — the Fleet Room address/broadcast (/api/chat) and the desktop
  // streaming fallback. A member send arrives here too: the /agents/<slug> prefix was already
  // stripped above, so /agents/ava/api/chat proxies to this same handler.
  if (/^\/api\/chat\/sessions\/[^/]+\/local-turns$/.test(pathname) && req.method === "GET") {
    return sendJson(res, { turns: [] });
  }

  // The Work confirm step's direct saves (S8d §10.3–§10.6). STATELESS on purpose: each
  // response derives from the request body alone, so parallel workers can never race a
  // shared module global (the e2e-mock cross-file lesson). The created rows don't join the
  // GET fixtures; the S8d specs assert the form/save wire shapes, not list membership.
  if (pathname === "/api/watches" && req.method === "POST") {
    const body = await readBody(req);
    if (!body?.condition) return sendJson(res, { detail: "a watch condition is required." }, 400);
    return sendJson(res, { ok: true, message: `watch ${body.watch_id || "derived"} set` });
  }
  if (/^\/api\/watches\/[^/]+$/.test(pathname) && req.method === "PATCH") {
    return sendJson(res, { ok: true, watch: null });
  }
  // A job's run history (work-view-additions §2.3). Empty by default so every schedule
  // detail loads its Recent runs clean; the job-runs spec serves its own rows via `page.route`.
  if (/^\/api\/scheduler\/jobs\/[^/]+\/runs$/.test(pathname) && req.method === "GET") {
    return sendJson(res, { job_id: decodeURIComponent(pathname.split("/")[4]), runs: [] });
  }
  // Developer flag overrides stored on the agent (ADR 0068): the panel's toggle and Reset.
  if (/^\/api\/flags(\/[^/]+)?$/.test(pathname) && (req.method === "PUT" || req.method === "DELETE")) {
    const id = pathname === "/api/flags" ? null : decodeURIComponent(pathname.slice("/api/flags/".length));
    if (req.method === "PUT") FLAG_OVERRIDES.set(id, Boolean((await readBody(req))?.enabled));
    else if (id) FLAG_OVERRIDES.delete(id);
    else FLAG_OVERRIDES.clear();
    return sendJson(res, handleApiGet("/api/flags"));
  }
  if (pathname === "/api/scheduler/jobs" && req.method === "POST") {
    const body = await readBody(req);
    return sendJson(res, { job: {
      id: body?.job_id || "job-new", prompt: body?.prompt ?? "", schedule: body?.schedule ?? "",
      timezone: body?.timezone ?? null, enabled: true, next_fire: "2099-01-01T09:00:00Z",
      origin_session: body?.origin_session ?? null, context_id: body?.context_id ?? null,
    } });
  }
  if (/^\/api\/scheduler\/jobs\/[^/]+$/.test(pathname) && req.method === "PUT") {
    const body = await readBody(req);
    return sendJson(res, { job: {
      id: decodeURIComponent(pathname.split("/").pop()), prompt: body?.prompt ?? "",
      schedule: body?.schedule ?? "", timezone: body?.timezone ?? null, enabled: true,
      next_fire: "2099-01-01T09:00:00Z",
    } });
  }
  if (pathname === "/api/directives" && req.method === "POST") {
    const body = await readBody(req);
    return sendJson(res, { directive: {
      id: "d-new", session_id: body?.session_id ?? "", quote: body?.quote ?? "",
      scope: body?.scope ?? "", conditions: body?.conditions ?? "", status: "in_force",
      created_at: "2026-11-12T09:00:00+00:00", closed_by: null, closed_at: null, close_reason: null,
    } });
  }
  if (/^\/api\/directives\/[^/]+$/.test(pathname) && req.method === "PATCH") {
    const body = await readBody(req);
    return sendJson(res, { directive: {
      id: decodeURIComponent(pathname.split("/").pop()), session_id: url.searchParams.get("session_id") ?? "",
      quote: "", scope: body?.scope ?? "", conditions: body?.conditions ?? "", status: "in_force",
      created_at: "2026-11-12T09:00:00+00:00", closed_by: null, closed_at: null, close_reason: null,
    } });
  }

  if (pathname === "/api/chat" && req.method === "POST") {
    const body = await readBody(req);
    // A marked interpret turn (S8b/§10.6): read-only, answered with the structured reading.
    // Derived from the MESSAGE text alone (stateless — see above): each §10.2 example maps
    // to its kind, anything else is a plain job. The instruction branch deliberately
    // paraphrases the quote — the console must overwrite it with the typed bytes.
    if (body?.interpret) {
      const msg = String(body?.message ?? "");
      let reading;
      if (/every 30 min/i.test(msg) && /\bwhen\b/i.test(msg)) {
        reading = { says: "I'll check PR #874 every 30 minutes and rebase it once #868 has merged.",
          kind: "followup", group: "coming", job: null, instruction: null, problem: null,
          followup: { trigger: "condition", time: null, then: "Rebase #874 on the updated base",
            condition: { condition: "PR #868 merges", check: "github:pr-merged", check_args: { pr: 868 },
              interval_s: 1800, repeat: false, expires_in_s: null } } };
      } else if (/^every weekday/i.test(msg)) {
        reading = { says: "Every weekday at 9 I'll summarise what merged overnight.",
          kind: "followup", group: "coming", job: null, instruction: null, problem: null,
          followup: { trigger: "time", condition: null, then: "Summarise what merged overnight",
            time: { first_run: "2099-01-05T09:00:00+00:00", repeat: "0 9 * * 1-5",
              repeat_label: "Weekdays at 9", timezone: "UTC" } } };
      } else if (/merge only when/i.test(msg)) {
        reading = { says: "I'll treat this as a standing instruction about merging.",
          kind: "instruction", group: "told", job: null, followup: null, problem: null,
          instruction: { quote: `${msg.trim()} (as the agent read it)`, scope: "merges", conditions: "" } };
      } else {
        reading = { says: "I'll do that now.", kind: "job", group: "doing", followup: null,
          instruction: null, problem: null, job: { what: msg.trim() || "the work you described", who: "agent" } };
      }
      return sendJson(res, {
        response: JSON.stringify(reading),
        messages: [{ role: "system", content: "", interpretation: reading }],
        session_id: body?.session_id ?? "",
      });
    }
    return sendJson(res, { response: `ack: ${String(body?.message ?? "").slice(0, 40)}` });
  }

  if (pathname === "/a2a" && req.method === "POST") {
    const body = await readBody(req);
    // Live-sync scope (ADR 0130 S0): tasks this scope ran are served FROM its durable
    // store — GetTask snapshots (the reattach/self-heal fallback) and held-open
    // SubscribeToTask streams for a turn still running — and a scoped send runs through
    // handleSyncSend, which records the turn server-side whatever the socket does.
    // Anything the scope doesn't know (no recorded row) falls through to the generic
    // handlers, so the ordinary fixtures keep working inside a scoped context.
    {
      const sync = syncFor(req);
      if (sync) {
        const wantedId = String(body?.params?.id || "");
        const owned = wantedId
          ? [...sync.sessions.entries()]
              .map(([sessionId, session]) => ({
                sessionId,
                row: session.rows.find((r) => r.task_id === wantedId),
              }))
              .find((hit) => hit.row)
          : null;
        if (body?.method === "GetTask" && owned) {
          return sendJson(res, {
            jsonrpc: "2.0",
            id: body.id,
            result: {
              id: wantedId,
              contextId: owned.sessionId,
              status: owned.row.status,
              artifacts: owned.row.artifacts ?? [],
              history: owned.row.history ?? [],
            },
          });
        }
        if (body?.method === "SubscribeToTask" && owned && owned.row.state === "TASK_STATE_WORKING") {
          // Still running: answer with the snapshot and HOLD the stream open, as the real
          // server does — a restart (sync/restart) is what drops it.
          res.writeHead(200, { "content-type": "text/event-stream; charset=utf-8", "cache-control": "no-store" });
          res.write(
            `data: ${JSON.stringify({
              id: body.id,
              jsonrpc: "2.0",
              result: {
                task: {
                  id: wantedId,
                  contextId: owned.sessionId,
                  status: owned.row.status,
                  artifacts: owned.row.artifacts ?? [],
                  history: owned.row.history ?? [],
                },
              },
            })}\r\n\r\n`,
          );
          sync.a2aStreams.add(res);
          req.on("close", () => sync.a2aStreams.delete(res));
          return;
        }
        if (body?.params?.message) {
          return handleSyncSend(req, res, body, sync);
        }
      }
    }
    // GetTask — the reconcile path (self-heal a stuck streaming turn + the cross-agent
    // turn watcher): return a terminal task carrying the final answer as an artifact.
    // Mirrors the REAL a2a-sdk 1.1 wire: proto method name, TASK_STATE_* state, the task
    // FLAT on `result`, member-style `{text}` parts. The legacy `tasks/get` is -32601 on
    // the live server — answering it here is how the self-heal rotted unnoticed.
    if (body?.method === "GetTask") {
      // A task id carrying "paused" is PARKED on operator input (#3082): an
      // input-required task whose status message carries the pending approval
      // gate. Reattach must stop polling immediately, go idle (buttons live),
      // and re-render the HITL card from this snapshot — never finalize.
      // contextId matches the seeded session so the frame dispatcher's
      // foreign-context guard passes the replay through.
      // A pause another task took over (#3963): completed, pointing at its successor.
      if (supersededTasks.has(String(body.params?.id || ""))) {
        return sendJson(res, { jsonrpc: "2.0", id: body.id, result: supersededTask(body.params?.id) });
      }
      if (String(body.params?.id || "").includes("paused")) {
        return sendJson(res, { jsonrpc: "2.0", id: body.id, result: pausedTask(body.params?.id) });
      }
      if (body.params?.id === PRETOOL_TASK) return sendJson(res, { jsonrpc: "2.0", id: body.id, result: pretoolTask() });
      const held = HELD_TASK.exec(String(body.params?.id || ""));
      if (held) {
        return sendJson(res, {
          jsonrpc: "2.0",
          id: body.id,
          result: { id: body.params.id, status: { state: `TASK_STATE_${held[1].toUpperCase()}` }, artifacts: [] },
        });
      }
      // A task id carrying "history" also returns a durable history with a
      // tool-call-v1 frame — the Swap & Resume replay path (reattach.ts) must
      // render the tool card the operator never saw live.
      const wantHistory = String(body.params?.id || "").includes("history");
      return sendJson(res, {
        jsonrpc: "2.0",
        id: body.id,
        result: {
          // The real server stamps the task's own context id (= the console
          // session). The history-replay spec relies on the match (the frame
          // dispatcher drops foreign-context frames); plain reconciles keep the
          // legacy placeholder.
          id: body.params?.id, contextId: wantHistory ? "s-stuck" : "reconcile",
          status: { state: "TASK_STATE_COMPLETED" },
          artifacts: [{ parts: [{ text: "RECONCILED ANSWER" }] }],
          ...(wantHistory
            ? {
                history: [
                  {
                    role: "ROLE_AGENT",
                    parts: [],
                    metadata: {
                      "https://proto-labs.ai/a2a/ext/tool-call-v1": {
                        toolCallId: "missed-t1", name: "file_bug", phase: "completed", result: "BUG-42",
                      },
                    },
                  },
                ],
              }
            : {}),
        },
      });
    }
    if (body?.method === "SubscribeToTask") {
      if (body.params?.id === PRETOOL_TASK) {
        res.writeHead(200, { "content-type": "text/event-stream; charset=utf-8", "cache-control": "no-store" });
        res.write(`data: ${JSON.stringify({ id: body.id, jsonrpc: "2.0", result: { task: pretoolTask() } })}\r\n\r\n`);
        return; // still running — the server holds the subscription open
      }
      // A PAUSED task (input-required) is interrupted, not terminal: the real server
      // (a2a-sdk 1.1.5) answers with the Task snapshot and then HOLDS the stream open
      // until the operator's answer continues the task (A2A §3.1.6 ends a subscription
      // only at a terminal state). Mirror that exactly — the mock that rejected here hid
      // #3930, a reattach waiting on this stream to close.
      if (String(body.params?.id || "").includes("paused") && !supersededTasks.has(String(body.params?.id || ""))) {
        res.writeHead(200, { "content-type": "text/event-stream; charset=utf-8", "cache-control": "no-store" });
        res.write(`data: ${JSON.stringify({ id: body.id, jsonrpc: "2.0", result: { task: pausedTask(body.params?.id) } })}\r\n\r\n`);
        return; // never ended by the server
      }
      // The real server rejects resubscribe for a TERMINAL task — the console's
      // reattach then falls back to GetTask snapshot replay. Mirror that.
      return sendJson(res, {
        jsonrpc: "2.0", id: body.id,
        error: { code: -32004, message: "task is not running (UnsupportedOperationError)" },
      });
    }
    if (body?.method === "CancelTask") {
      return sendJson(res, {
        jsonrpc: "2.0", id: body.id,
        result: { id: body.params?.id, status: { state: "TASK_STATE_CANCELLED" } },
      });
    }
    if (body?.method === "tasks/get" || body?.method === "tasks/cancel") {
      // The 0.3 names are GONE on the live server — keep the mock honest.
      return sendJson(res, { jsonrpc: "2.0", id: body.id, error: { code: -32601, message: "Method not found" } });
    }
    return handleA2AStream(req, res, body);
  }
  if (pathname.startsWith("/media/") && req.method === "GET") {
    // Signed media route (#1929): serve a 320×180 lavender PNG for any name — enough
    // for the markdown image chrome (#1960) to render a real, loadable image.
    res.writeHead(200, { "content-type": "image/png" });
    return res.end(E2E_MEDIA_PNG);
  }
  // Presence is a held stream in the real API, not a missing static resource.
  // A 404 here made every mounted chat repeatedly mint tokens/reconnect, including
  // during reload, provoking WebKit's handled-fetch access-control diagnostic.
  if (pathname === "/api/chat/attend" && req.method === "GET") {
    res.writeHead(200, {
      "content-type": "text/event-stream",
      "cache-control": "no-cache",
      connection: "keep-alive",
    });
    res.write(": attended\n\n");
    req.once("close", () => res.end());
    return;
  }
  if (pathname === "/api/events" && req.method === "GET") {
    // A live-sync scope (ADR 0130 S0) gets ITS stream: only the scope's own frames, each
    // with an SSE `id: <seq>` line, resumable from `?since=` (the events client's cursor)
    // or `Last-Event-ID` (a native EventSource reconnect) by replaying the scope's
    // retained change feed. No periodic filler — the contract spec owns every frame.
    {
      const sync = syncFor(req);
      if (sync) {
        res.writeHead(200, {
          "content-type": "text/event-stream",
          "cache-control": "no-cache",
          connection: "keep-alive",
        });
        res.write(`: sync-boot ${sync.bootId}\n\n`);
        const sinceParam = Number(url.searchParams.get("since") ?? NaN);
        const lastEventId = Number(req.headers["last-event-id"] ?? NaN);
        const cursor = Number.isFinite(sinceParam) ? sinceParam : Number.isFinite(lastEventId) ? lastEventId : null;
        const write = (frame) => {
          try {
            res.write(`id: ${frame.seq}\ndata: ${JSON.stringify(frame)}\n\n`);
          } catch {
            /* stream torn down mid-write (restart simulation / client gone) */
          }
        };
        if (cursor !== null) for (const frame of sync.log) if (frame.seq > cursor) write(frame);
        const stream = { write, res };
        sync.streams.add(stream);
        req.on("close", () => sync.streams.delete(stream));
        return;
      }
    }
    // Server→client SSE push channel (ADR 0003). Hold the connection open so
    // the client's EventSource fires onopen (the "live" indicator), then push
    // one named event to exercise event delivery.
    res.writeHead(200, {
      "content-type": "text/event-stream",
      "cache-control": "no-cache",
      connection: "keep-alive",
    });
    res.write(": connected\n\n");
    // Frames are unnamed SSE events carrying the topic in the payload (ADR 0039) — the
    // client routes by topic with wildcard matching. Each frame carries the bus `seq`
    // (globally monotonic across connections, like events/bus.py) so the plugin-bridge
    // ring-buffer replay + high-water dedupe (#1640) are testable.
    const frame = (topic, data) => res.write(`data: ${JSON.stringify({ topic, data, seq: ++eventSeq })}\n\n`);
    // Push periodically so the unread badge (off-surface), live append (on-surface), and
    // the plugin notification dot (a `boardy.*` event) are all deterministically testable.
    const t = setInterval(() => {
      frame("activity.message", {
        text: "live activity ping",
        origin: "scheduler",
        trigger: "heartbeat",
        // The scheduler's real payload carries its wake header (ADR 0079); the feed
        // must show only the job's own words (#5094).
        stimulus: "[Autonomous wake — scheduled run. Orient from <working_state>, then:]\n\nHourly heartbeat check.",
      });
      frame("activity.message", {
        text: "I checked the first deployment target.\n\n**A2A turn failed:** second target timed out",
        origin: "a2a",
        trigger: "delegate_to",
        stimulus: "Check every deployment target.",
        state: "failed",
        task_id: "a2a-task-2644",
        error: "second target timed out",
      });
      frame("inbox.item", { id: 99, priority: "next", source: "mock", text: "live inbox ping" });
      frame("boardy.created", { id: "b1" }); // ADR 0039 — exercises the rail notification dot
    }, 500);
    // goal.achieved (ADR 0039) so the goal toast is testable. Must be an UNNAMED topic-in-payload
    // frame like the others — the client routes via onmessage, not named SSE events. Fire a couple
    // of times early so a slow connect can't miss the one-shot (the toast just needs to appear once).
    const goals = [setTimeout(() => frame("goal.achieved", { condition: "unit tests pass", status: "achieved", mode: "drive" }), 300),
                   setTimeout(() => frame("goal.achieved", { condition: "unit tests pass", status: "achieved", mode: "drive" }), 1200)];
    // Server-initiated turn lifecycle for #2009's tab processing-dot spec — header-gated so
    // ONLY the spec that sets it drives these frames (no pollution of other specs' streams).
    // A `turn.started` arms the session's processing dot; the later `turn.finished` clears it.
    const turnSession = req.headers["x-e2e-turn-session"];
    const turns = turnSession
      ? [setTimeout(() => frame("turn.started", { session_id: turnSession, origin: "scheduler" }), 300),
         setTimeout(() => frame("turn.finished", { session_id: turnSession }), 2500)]
      : [];
    // Fleet Room HITL lifecycle (#2132), slug-gated: the spec names the member whose
    // proxied stream should park a turn (x-e2e-hitl: <slug>) and ONLY that stream emits
    // the sequence — pause → answer lands → terminal — so the roster pill walks
    // needs-approval → running → cleared, deterministically per connection.
    const memberSlug = (url.pathname.match(/^\/agents\/([^/]+)\//) || [])[1] || "";
    const hitlSlug = req.headers["x-e2e-hitl"];
    const hitl = hitlSlug && memberSlug === hitlSlug
      ? [setTimeout(() => frame("turn.input_required", { task_id: "t-hitl", context_id: "sess-hitl", prompt: "Approve the deploy?" }), 400),
         setTimeout(() => frame("turn.resumed", { task_id: "t-hitl", context_id: "sess-hitl" }), 1800),
         setTimeout(() => frame("turn.usage", { task_id: "t-hitl", context_id: "sess-hitl", state: "completed", input_tokens: 10, output_tokens: 5 }), 3200)]
      : [];
    // Fleet Room delegated work (#4290), slug-gated like the HITL lifecycle above: the
    // member named in `x-e2e-delegated` runs two turns another agent DELEGATED over A2A at
    // once — `turn.started { origin: "a2a" }` for each, then each ends (one via its
    // turn.usage, the other via turn.finished alone) — so the roster walks busy → idle.
    const delegatedSlug = req.headers["x-e2e-delegated"];
    const delegated = delegatedSlug && memberSlug === delegatedSlug
      ? [setTimeout(() => frame("turn.started", { session_id: "ctx-d1", task_id: "t-d1", origin: "a2a", trigger: "delegate_to", caller: "main", summary: "Summarize the open PRs" }), 300),
         setTimeout(() => frame("turn.started", { session_id: "ctx-d2", task_id: "t-d2", origin: "a2a", trigger: "delegate_to", caller: "main", summary: "Check the release notes" }), 500),
         setTimeout(() => frame("turn.usage", { task_id: "t-d1", context_id: "ctx-d1", state: "completed", input_tokens: 10, output_tokens: 5 }), 2600),
         setTimeout(() => frame("turn.finished", { task_id: "t-d2", session_id: "ctx-d2", origin: "a2a", state: "completed", ok: true }), 3400)]
      : [];
    // Code pane live updates (ADR 0112): `fs.changed` for the `<project>:<path>` the spec
    // names in `x-e2e-fs-change` (`;<source>` optional, default delegate), repeated so a slow
    // connect can't miss it. Header-gated: only that spec's stream carries it.
    const fsChange = String(req.headers["x-e2e-fs-change"] || "");
    const fsTimer = fsChange
      ? setInterval(() => {
          const [where, source = "delegate"] = fsChange.split(";");
          const [project, path] = where.split(":");
          frame("fs.changed", { project, paths: [path], source, target: "claude-code" });
        }, 600)
      : null;
    // Goal transitions (driving → achieved): `goal.changed` for the session the spec names in
    // `x-e2e-goal-changed`, repeated so a slow connect can't miss it. The spec owns the
    // `/api/goals` payload (page.route) and flips it; this push is what makes the console
    // refetch WITHOUT a reload. Header-gated: only that spec's stream carries it.
    const goalChanged = String(req.headers["x-e2e-goal-changed"] || "");
    const goalTimer = goalChanged
      ? setInterval(() => frame("goal.changed", { session_id: goalChanged }), 600)
      : null;
    // Bus taps (#4283): a stream opened with `x-e2e-bus-tap` can be fed frames ON DEMAND via
    // POST /api/__test__/bus, so a spec decides exactly when a publish → `ui.navigate` pair
    // lands. Header-gated: only that spec's streams are tapped, never another worker's.
    const tap = String(req.headers["x-e2e-bus-tap"] || "");
    if (tap) busTaps.set(tap, (busTaps.get(tap) ?? new Set()).add(frame));
    req.on("close", () => {
      clearInterval(t);
      if (tap) busTaps.get(tap)?.delete(frame);
      if (goalTimer) clearInterval(goalTimer);
      goals.forEach(clearTimeout);
      turns.forEach(clearTimeout);
      hitl.forEach(clearTimeout);
      delegated.forEach(clearTimeout);
      if (fsTimer) clearInterval(fsTimer);
    });
    return;
  }
  if (pathname.startsWith("/api/")) {
    // Live-sync scope (ADR 0130 S0): the session index and a session's turns are served
    // from the SCOPE's durable store — the one world both of a spec's browser contexts
    // read — with the D1 state fields (`status`, `live_task_id`, `last_change_seq`)
    // alongside the index row. Everything else falls through to the shared fixtures.
    {
      const sync = syncFor(req);
      if (sync && req.method === "GET") {
        if (pathname === "/api/chat/sessions") {
          return sendJson(res, syncIndexPayload(sync, url.searchParams));
        }
        const turnsFor = /^\/api\/chat\/sessions\/([^/]+)\/turns$/.exec(pathname);
        if (turnsFor) {
          const session = syncSession(sync, decodeURIComponent(turnsFor[1]));
          return sendJson(res, { turns: session.rows, live_task_id: session.liveTaskId });
        }
        // The Work/decisions feed (ADR 0130 S5): the rail pill reads `?state=pending`, the Work
        // view the full list, a source chat one `/{id}` — all from the scope's one store.
        if (pathname === "/api/decisions") {
          const state = url.searchParams.get("state");
          const rows = state ? sync.decisions.filter((d) => d.state === state) : sync.decisions;
          return sendJson(res, { decisions: rows, pending: sync.decisions.filter((d) => d.state === "pending").length });
        }
        const decFor = /^\/api\/decisions\/([^/]+)$/.exec(pathname);
        if (decFor) {
          const row = sync.decisions.find((d) => d.id === decodeURIComponent(decFor[1]));
          return row ? sendJson(res, row) : sendJson(res, { detail: "decision not found" }, 404);
        }
        // How many of the scope's event streams are attached — a spec waits for both clients'
        // SSE to connect before driving a LIVE change, so the change is never raced against an
        // unattached stream (a fresh client with a null cursor replays nothing, by design).
        if (pathname === "/api/__test__/sync/streams") return sendJson(res, { streams: sync.streams.size });
      }
      if (sync && req.method === "POST") {
        if (pathname === "/api/__test__/sync/seed") return handleSyncSeed(res, await readBody(req), sync);
        if (pathname === "/api/__test__/sync/server-turn") {
          return handleSyncServerTurn(res, await readBody(req), sync);
        }
        if (pathname === "/api/__test__/sync/restart") return handleSyncRestart(res, sync);
        if (pathname === "/api/__test__/sync/decision") return handleSyncDecision(res, await readBody(req), sync);
        // ADR 0130 S6 server-held LIST writes.
        if (pathname === "/api/chat/sessions/migrate") {
          const body = await readBody(req);
          return sendJson(res, { ok: true, migrated: syncMigrate(sync, body.sessions) });
        }
        if (pathname === "/api/chat/sessions") {
          const body = await readBody(req);
          syncRegister(sync, String(body.session_id || ""), { title: body.title, created_at: body.created_at });
          return sendJson(res, { ok: true, session_id: String(body.session_id || "") });
        }
      }
      if (sync && req.method === "PATCH") {
        const patchFor = /^\/api\/chat\/sessions\/([^/]+)$/.exec(pathname);
        if (patchFor) {
          const sessionId = decodeURIComponent(patchFor[1]);
          const body = await readBody(req);
          if (typeof body.title === "string") syncRenameSession(sync, sessionId, body.title);
          if (body.closed === true) syncCloseSession(sync, sessionId);
          else if (body.closed === false) syncReopenSession(sync, sessionId);
          return sendJson(res, { ok: true, session_id: sessionId });
        }
      }
      if (sync && req.method === "DELETE") {
        const delFor = /^\/api\/chat\/sessions\/([^/?]+)/.exec(pathname);
        if (delFor) {
          syncDeleteSession(sync, decodeURIComponent(delFor[1]));
          return sendJson(res, { deleted: true, harvested: false });
        }
      }
    }
    if (req.method === "GET") {
      // Both the chat strip and the default Work rail read this per-chat source.
      // Unconfigured chats have no directives, not a failed ledger. Directive specs
      // override this response with their own rows and withdrawal lifecycle.
      if (/^\/api\/chat\/sessions\/[^/]+\/directives$/.test(pathname)) {
        return sendJson(res, { directives: [], in_force: 0 });
      }
      // The instance-wide standing orders (ADR 0135 D13) load beside every chat's ledger.
      // None by default, never a failed list; the instance-wide spec routes its own rows.
      if (pathname === "/api/directives") {
        return sendJson(res, { directives: [], in_force: 0 });
      }
      // Per-turn feedback (useSessionFeedback): off, as on a server without tracing. Without this
      // route the read 404'd and a "Could not load feedback." alert could appear above the
      // messages mid-test, shifting them 24px (the hitl-float flake).
      if (pathname === "/api/feedback") {
        return sendJson(res, { enabled: false, tracing_enabled: false, turns: [] });
      }
      // ADR 0104/#2888 fresh-profile recovery. Header-gated so the durable
      // session fixture does not add a chat tab to every unrelated E2E spec.
      if (req.headers["x-e2e-pretool-midturn"] === "1" && pathname === "/api/chat/sessions") {
        return sendJson(res, { sessions: [{ session_id: PRETOOL_SESSION, last_updated: "2026-08-20T12:00:00Z", turn_count: 1 }] });
      }
      if (req.headers["x-e2e-pretool-midturn"] === "1" && pathname === `/api/chat/sessions/${PRETOOL_SESSION}/turns`) {
        const t = pretoolTask();
        return sendJson(res, {
          turns: [{
            task_id: t.id, state: t.status.state, last_updated: "2026-08-20T12:00:00Z", text: PRETOOL_SENTENCE,
            status: t.status, artifacts: t.artifacts, history: t.history,
          }],
        });
      }
      // A chat this browser cached at its FIRST turn, after which another client ran two
      // more (the second stopped). The index counts all three; …/turns serves them in
      // creation order. Header-gated, so no other spec grows the session.
      if (req.headers["x-e2e-session-behind"] === "1" && pathname === "/api/chat/sessions") {
        return sendJson(res, {
          sessions: [{ session_id: "chat-behind", last_updated: "2026-10-11T20:20:00Z", turn_count: 3 }],
        });
      }
      if (req.headers["x-e2e-session-behind"] === "1" && pathname === "/api/chat/sessions/chat-behind/turns") {
        const done = (n, prompt, answer, at) => ({
          task_id: `task-behind-${n}`,
          state: "TASK_STATE_COMPLETED",
          last_updated: at,
          text: answer,
          status: { state: "TASK_STATE_COMPLETED" },
          artifacts: [{ parts: [{ text: answer }] }],
          history: [{ role: "ROLE_USER", parts: [{ text: prompt }] }],
        });
        return sendJson(res, {
          turns: [
            done(1, "First question", "The server copy of the first answer.", "2026-10-11T20:18:00Z"),
            done(2, "Second question from the other browser", "Second answer, from the other browser.", "2026-10-11T20:19:00Z"),
            {
              task_id: "task-behind-3",
              state: "TASK_STATE_CANCELED",
              last_updated: "2026-10-11T20:20:00Z",
              text: "",
              status: { state: "TASK_STATE_CANCELED" },
              artifacts: [],
              history: [{ role: "ROLE_USER", parts: [{ text: "Third question, stopped" }] }],
            },
          ],
          live_task_id: null,
        });
      }
      if (req.headers["x-e2e-session-history"] === "1" && pathname === "/api/chat/sessions") {
        return sendJson(res, {
          sessions: [{ session_id: "chat-recovered", last_updated: "2026-08-20T12:00:00Z", turn_count: 1 }],
        });
      }
      // #3957: a session that parked live and then sank below the newest-N session index —
      // `limit` newer finished sessions bury it, as a busy agent's index does. Only the
      // `parked=true` index names it (with its newest turn's `last_state`), the way the
      // real server answers. Header-gated to the one session a spec names.
      const buriedParked = req.headers["x-e2e-buried-parked-session"];
      if (buriedParked && pathname === "/api/chat/sessions") {
        const limit = Math.max(1, Math.min(Number(url.searchParams.get("limit") || 50), 200));
        if (url.searchParams.get("parked") === "true") {
          const rows = durableTurns.get(buriedParked) ?? [];
          const newestRow = rows.at(-1);
          const parked = newestRow && /input.required|auth.required/i.test(newestRow.state);
          return sendJson(res, {
            sessions: parked
              ? [{
                  session_id: buriedParked,
                  last_updated: "2020-01-01T00:00:00Z",
                  turn_count: rows.length,
                  last_state: newestRow.state,
                }]
              : [],
          });
        }
        return sendJson(res, {
          sessions: Array.from({ length: limit }, (_, i) => ({
            session_id: `chat-buried-newer-${String(i).padStart(3, "0")}`,
            last_updated: `2099-01-01T00:${String(59 - (i % 60)).padStart(2, "0")}:00Z`,
            turn_count: 1,
          })),
        });
      }
      if (buriedParked && pathname === `/api/chat/sessions/${buriedParked}/turns`) {
        const rows = durableTurns.get(buriedParked) ?? [];
        const live = [...rows].reverse().find((r) => /input.required|auth.required/i.test(r.state));
        return sendJson(res, {
          turns: rows.map((r) => ({ ...r, last_updated: "2020-01-01T00:00:00Z", live: r === live })),
          live_task_id: live?.task_id ?? null,
        });
      }
      const buriedNewer = buriedParked && /^\/api\/chat\/sessions\/(chat-buried-newer-\d+)\/turns$/.exec(pathname);
      if (buriedNewer) {
        const id = buriedNewer[1];
        return sendJson(res, {
          turns: [{
            task_id: `task-${id}`,
            state: "TASK_STATE_COMPLETED",
            last_updated: "2099-01-01T00:00:00Z",
            text: `Answer for ${id}.`,
            status: { state: "TASK_STATE_COMPLETED" },
            artifacts: [{ parts: [{ text: `Answer for ${id}.` }] }],
            history: [{ role: "ROLE_USER", parts: [{ text: `Question ${id}` }] }],
          }],
          live_task_id: null,
        });
      }
      // #3963: a session that parked live, as a FRESH profile finds it — header-gated to
      // the one session a spec names, so no other spec grows a recovered tab.
      const reparkSession = req.headers["x-e2e-repark-session"];
      if (reparkSession && pathname === "/api/chat/sessions") {
        const rows = durableTurns.get(reparkSession) ?? [];
        const last = rows.map((r) => r.last_updated).sort().at(-1) ?? null;
        return sendJson(res, { sessions: [{ session_id: reparkSession, last_updated: last, turn_count: rows.length }] });
      }
      if (reparkSession && pathname === `/api/chat/sessions/${reparkSession}/turns`) {
        const rows = [...(durableTurns.get(reparkSession) ?? [])];
        // Ordered by LAST CHANGE — main's pre-#3963 order, the parked task first. The
        // "legacy" variant sends no live marker (a server that predates it); the "marker"
        // variant names the live turn (the newest parked one), which must win over any order.
        rows.sort((a, b) => a.last_updated.localeCompare(b.last_updated));
        if (req.headers["x-e2e-repark-variant"] === "marker") {
          const live = [...(durableTurns.get(reparkSession) ?? [])]
            .reverse()
            .find((r) => r.state === "TASK_STATE_INPUT_REQUIRED");
          return sendJson(res, {
            turns: rows.map((r) => ({ ...r, live: r === live })),
            live_task_id: live?.task_id ?? null,
          });
        }
        return sendJson(res, { turns: rows });
      }
      if (
        req.headers["x-e2e-session-history"] === "1" &&
        pathname === "/api/chat/sessions/chat-recovered/turns"
      ) {
        return sendJson(res, {
          turns: [
            {
              task_id: "task-recovered",
              state: "TASK_STATE_COMPLETED",
              last_updated: "2026-08-20T12:00:00Z",
              text: "The durable answer is back.",
              status: { state: "TASK_STATE_COMPLETED" },
              artifacts: [{ parts: [{ text: "The durable answer is back." }] }],
              history: [
                { role: "ROLE_USER", parts: [{ text: "Recover this conversation" }] },
                // The operator interjected mid-turn and the agent read it: the marker the
                // executor stores carries the text, so the rebuild shows it as a bubble.
                {
                  role: "ROLE_AGENT",
                  parts: [{
                    data: { items: [{ id: "msg-steer-e2e", text: "Also check the version" }] },
                    metadata: { mimeType: "application/vnd.protolabs.steer-consumed-v1+json" },
                  }],
                },
              ],
            },
            {
              // A server-fired turn into the same chat, as the server stores it: NO user
              // frame — its prompt was machine text the live console never showed.
              task_id: "task-scheduled",
              state: "TASK_STATE_COMPLETED",
              last_updated: "2026-08-20T12:05:00Z",
              text: "Scheduled check: the deploy is green.",
              status: { state: "TASK_STATE_COMPLETED" },
              artifacts: [{ parts: [{ text: "Scheduled check: the deploy is green." }] }],
              history: [],
            },
            {
              // A hidden send (an approval resume), as the server stores it: the message
              // with no text — no bubble — but its metadata kept.
              task_id: "task-approved",
              state: "TASK_STATE_COMPLETED",
              last_updated: "2026-08-20T12:06:00Z",
              text: "Approved — the release is out.",
              status: { state: "TASK_STATE_COMPLETED" },
              artifacts: [{ parts: [{ text: "Approved — the release is out." }] }],
              history: [{ role: "ROLE_USER", metadata: { hidden: true, hitl_resume: true } }],
            },
          ],
        });
      }
      // Mid-turn steering: turn-end reconcile reads the still-queued items.
      if (/^\/api\/chat\/sessions\/[^/]+\/steer$/.test(pathname)) return sendJson(res, { pending: [] });
      // Memory inspector (ADR 0069 D7) — needs the query string (injections filter),
      // so it's handled here rather than in the pathname-only handleApiGet switch.
      if (pathname === "/api/memory/sessions") {
        if (memoryMode.fail === "sessions") return sendJson(res, { detail: "kaboom (mock)" }, 500);
        let rows = memoryMode.empty ? [] : memory.sessions;
        if (memoryMode.legacy) rows = stripFields(rows, ["in_digest", "size_bytes"]);
        // The real route derives in_digest UNDER the policy: `off` injects nothing,
        // `relevant` re-chooses per turn (so it sends no flag at all).
        if (memoryMode.policy === "off") rows = rows.map((r) => ({ ...r, in_digest: false }));
        if (memoryMode.policy === "relevant") rows = stripFields(rows, ["in_digest"]);
        // The viewed chat is never a "prior" session of itself. Not in legacy mode:
        // a backend predating these fields must keep its pre-badge response shape,
        // and re-adding in_digest here would put one of them back.
        const viewing = new URL(req.url, "http://x").searchParams.get("session_id") || "";
        if (viewing && !memoryMode.legacy) {
          rows = rows.map((r) =>
            r.session_id === viewing ? { ...r, in_digest: false, is_active_session: true } : r,
          );
        }
        // A legacy backend sends neither the flags nor the policy.
        const policy = memoryMode.legacy ? "" : memoryMode.policy;
        return sendJson(res, policy ? { sessions: rows, digest_policy: policy } : { sessions: rows });
      }
      {
        const m = pathname.match(/^\/api\/memory\/sessions\/([^/]+)$/);
        if (m) {
          const sid = decodeURIComponent(m[1]);
          const s = memory.sessions.find((x) => x.session_id === sid);
          if (!s) return sendJson(res, { detail: "no session summary with that id" }, 404);
          return sendJson(res, { session: { ...s, trace_id: null, rendered: MEMORY_SESSION_RENDERED } });
        }
      }
      if (pathname === "/api/memory/hot") {
        if (memoryMode.fail === "hot") return sendJson(res, { detail: "kaboom (mock)" }, 500);
        if (!memoryMode.enabled) return sendJson(res, { enabled: false, chunks: [] });
        let rows = memoryMode.empty ? [] : memory.hot;
        if (memoryMode.legacy) rows = stripFields(rows, ["injecting", "store"]);
        return sendJson(res, { enabled: true, chunks: rows });
      }
      // Review pass (ADR 0125 P3): the core-memory listing with the tab's filters +
      // paging, and the shared-profile candidates. Needs the query string, so it's here
      // rather than in the pathname-only handleApiGet switch.
      if (pathname === "/api/memory/memories") {
        if (memoryMode.fail === "review") return sendJson(res, { detail: "kaboom (mock)" }, 500);
        if (!memoryMode.enabled) return sendJson(res, { enabled: false, memories: [], total: 0 });
        const kind = url.searchParams.get("kind") || "";
        const state = url.searchParams.get("review_state") || "";
        const provenance = url.searchParams.get("provenance") || "";
        const legacyDomain = url.searchParams.get("legacy_domain") || "";
        const includeSuperseded = url.searchParams.get("include_superseded") === "true";
        const limit = Number(url.searchParams.get("limit") || 100);
        const offset = Number(url.searchParams.get("offset") || 0);
        const rows = (memoryMode.empty ? [] : memory.review).filter(
          (r) =>
            (!kind || r.kind === kind) &&
            (!state || r.review_state === state) &&
            (!provenance || r.provenance === provenance) &&
            (!legacyDomain || r.legacy_domain === legacyDomain) &&
            (includeSuperseded || r.superseded_by == null),
        );
        return sendJson(res, { enabled: true, memories: rows.slice(offset, offset + limit), total: rows.length });
      }
      if (pathname === "/api/memory/profile-candidates") {
        // The shared profile off → the whole candidates section hides on {enabled:false}.
        if (!memoryMode.sharedProfile) return sendJson(res, { enabled: false });
        if (!memoryMode.enabled) return sendJson(res, { enabled: true, candidates: [] });
        return sendJson(res, { enabled: true, candidates: memoryMode.empty ? [] : memory.candidates });
      }
      if (pathname === "/api/memory/injections") {
        if (memoryMode.fail === "injections") return sendJson(res, { detail: "kaboom (mock)" }, 500);
        if (memoryMode.empty) return sendJson(res, { injections: [] });
        const sid = url.searchParams.get("session_id") || "";
        const rows = sid
          ? MEMORY_INJECTIONS.filter((r) => r.session_id === sid)
          : MEMORY_INJECTIONS;
        return sendJson(res, { injections: rows });
      }
      {
        // Resolved detail for the click-through dialog (ids → content, grouped).
        const m = pathname.match(/^\/api\/memory\/injections\/([^/]+)$/);
        if (m) {
          const detail = MEMORY_INJECTION_DETAILS[m[1]];
          if (!detail) return sendJson(res, { detail: "no injection record with that id" }, 404);
          return sendJson(res, detail);
        }
      }
      // History view (ADR 0125 D6): the memory/history size split + the History tab's
      // per-session rollup, search, and full-entry reads.
      if (pathname === "/api/memory/stats") {
        return sendJson(res, memory.stats);
      }
      if (pathname === "/api/memory/history/sessions") {
        if (memoryMode.fail === "history") return sendJson(res, { detail: "kaboom (mock)" }, 500);
        if (!memoryMode.enabled) return sendJson(res, { enabled: false, sessions: [] });
        return sendJson(res, { enabled: true, sessions: memoryMode.empty ? [] : memory.history });
      }
      if (pathname === "/api/memory/history/search") {
        if (memoryMode.fail === "history") return sendJson(res, { detail: "kaboom (mock)" }, 500);
        if (!memoryMode.enabled) return sendJson(res, { enabled: false, query: "", results: [] });
        const raw = url.searchParams.get("q") || "";
        const q = raw.trim().toLowerCase();
        // Case-insensitive substring over heading+excerpt (FTS stand-in); a deleted
        // entry drops from search too.
        const results = q
          ? HISTORY_SEARCH.filter(
              (h) =>
                `${h.heading || ""} ${h.excerpt || ""}`.toLowerCase().includes(q) &&
                memory.historyEntries[h.id],
            )
          : [];
        return sendJson(res, { enabled: true, query: raw, results });
      }
      {
        const m = pathname.match(/^\/api\/memory\/history\/entries\/(\d+)$/);
        if (m) {
          const entry = memory.historyEntries[m[1]];
          if (!entry) return sendJson(res, { detail: "no history entry with that id" }, 404);
          return sendJson(res, { enabled: true, entry });
        }
      }
      {
        // One goal's detail (status dict + `.plan.md` artifact) for the goal detail drawer.
        const m = pathname.match(/^\/api\/goals\/([^/]+)$/);
        if (m) {
          const sid = decodeURIComponent(m[1]);
          const goal = GOALS.goals.find((g) => g.session_id === sid) || null;
          return sendJson(res, { enabled: true, goal, plan: goal ? GOAL_PLAN : "" });
        }
      }
      {
        // Archetype bundle peek (#2041) — the enriched preview (mcp + secrets) the
        // preview dialog and the new-agent Configure step both read. Unknown/code-free
        // ids fall back to bundle:null.
        // "From a bundle URL" peek — same validation shape as the server: 400 for a non-git
        // URL, 502 for a repo that can't be read (`…/missing` in the path).
        if (pathname === "/api/archetypes/from-url") {
          const u = (url.searchParams.get("url") || "").trim();
          const ref = (url.searchParams.get("ref") || "").trim();
          if (!/^(?:https:\/\/[A-Za-z0-9.-]+(?::\d+)?\/|git@[A-Za-z0-9.-]+:)[A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.-]+)+\/?$/.test(u)) {
            return sendJson(res, { detail: `not a git repository URL: '${u}'` }, 400);
          }
          if (u.includes("/missing")) return sendJson(res, { detail: `could not read bundle ${u}: repository not found` }, 502);
          return sendJson(res, archetypeFromUrl(u, ref));
        }
        const m = pathname.match(/^\/api\/archetypes\/([^/]+)\/preview$/);
        if (m) {
          const id = decodeURIComponent(m[1]);
          return sendJson(res, ARCHETYPE_PREVIEWS[id] ?? { id, bundle: null });
        }
      }
      // The code pane (ADR 0112): fs roots, one file's text, the working-tree diff.
      if (pathname === "/api/fs/roots") return sendJson(res, CODE_ROOTS);
      if (pathname === "/api/fs/file") {
        const r = fsFileResponse(url.searchParams);
        return sendJson(res, r.body, r.status);
      }
      if (pathname === "/api/fs/diff") {
        const r = fsDiffResponse(url.searchParams);
        return sendJson(res, r.body, r.status);
      }
      if (pathname === "/api/telemetry/fleet") {
        // Fleet telemetry rollup (ADR 0006 fleet extension). Multi-box only when a
        // spec opts in via the header; otherwise a single-box read (fleet:false) so
        // the Fleet section stays hidden and the per-instance telemetry.spec is
        // untouched.
        return sendJson(
          res,
          req.headers["x-e2e-fleet-telemetry"] === "multi" ? FLEET_TELEMETRY : FLEET_TELEMETRY_SINGLE,
        );
      }
      // ADR 0121 D2 (S7.4): `x-e2e-pairing: public` reports a declared public console URL.
      if (pathname === "/api/devices" && req.headers["x-e2e-pairing"] === "public") {
        return sendJson(res, { devices: fleetFor(req).devices ?? [], public_console_url: "https://agent.example.com" });
      }
      // Plugin preview (#4809): received-frames read — what a VIEW page published back through
      // the bridge (POST /api/events/publish), keyed by this context's bus tap.
      if (pathname === "/api/__test__/bus") {
        return sendJson(res, { received: busReceived.get(url.searchParams.get("tap") || "") ?? [] });
      }
      // Plugin preview (#4809): splice the plugin-under-preview's views into runtime status so
      // the console mounts them. Gated on the CLI env OR the e2e's `x-e2e-preview` header, so a
      // request outside a preview gets the untouched fixture (every existing spec).
      if (pathname === "/api/runtime/status") {
        const desc = previewDescFor(req);
        if (desc) {
          const base = { ...RUNTIME_STATUS, mcp: mcpFor(req) };
          return sendJson(res, {
            ...base,
            plugins: [...base.plugins.filter((p) => p.id !== desc.id), previewPluginEntry(desc)],
          });
        }
      }
      const payload = handleApiGet(
        pathname,
        fleetFor(req),
        url.searchParams,
        mcpFor(req),
        req.headers["x-e2e-telemetry"] === "off",
        nowFor(req),
      );
      if (payload !== null) return sendJson(res, payload);
      return sendJson(res, { detail: "not mocked" }, 404);
    }
    // Agent snapshot export (ADR 0091). Two modes on one route: dry_run → the JSON review,
    // otherwise the zip as an attachment. The review deliberately carries BOTH finding kinds
    // so the panel's credential-vs-machine-path split is exercised end to end.
    if (pathname === "/api/agent/export" && req.method === "POST") {
      const body = await readBody(req);
      const definitionSha256 = "e2e-reviewed-definition-sha256";
      const review = {
        filename: "vera-snapshot-20260804-120000.zip",
        bytes: 4321,
        definition_sha256: definitionSha256,
        required_secrets: [
          { name: "model.api_key", kind: "config", description: "Gateway key.", was_set: true },
          { name: "discord.bot_token", kind: "plugin", description: "Declared by discord.", was_set: false },
          { name: "mcp.github.env.GITHUB_TOKEN", kind: "mcp_env", description: "For MCP github.", was_set: true },
        ],
        pattern_redactions: { "SOUL.md": ["anthropic-key"], "operator.project_dir": ["home-path"] },
        notes: ["skipped unreadable skill asset: instance/logo.png"],
      };
      if (body?.dry_run) return sendJson(res, review);
      // A real (tiny) zip: the console only needs bytes + the Content-Disposition name.
      const zip = Buffer.from("UEsFBgAAAAAAAAAAAAAAAAAAAAAAAA==", "base64");
      res.writeHead(200, {
        "content-type": "application/zip",
        "content-disposition": `attachment; filename="${review.filename}"`,
        "x-snapshot-review": JSON.stringify({ required_secrets: review.required_secrets.map((s) => s.name) }),
        "x-snapshot-definition-sha256": definitionSha256,
      });
      return res.end(zip);
    }
    // Agent snapshot IMPORT (ADR 0091 D3). Two modes on one route, keyed on `acknowledged`:
    // without it the PLAN (no side effects), with it the applied result. The plan carries a
    // plugin from an unfamiliar source and a capability grant so the console's consent
    // surface is exercised, not just the happy path.
    if (pathname === "/api/agent/import" && req.method === "POST") {
      const raw = await readRawBody(req);
      const acknowledged = /name="acknowledged"\r?\n\r?\ntrue/.test(raw);
      if (!acknowledged) {
        return sendJson(res, {
          mode: "plan",
          agent_name: "vera",
          plugins: [
            { id: "github", url: "https://github.com/protoLabsAI/github-plugin", ref: "abc1234", recognized: true },
            { id: "acme", url: "https://gitlab.example/acme/acme-plugin", ref: "def5678", recognized: false },
          ],
          required_secrets: [
            { name: "model.api_key", kind: "config", description: "Gateway key.", was_set: true },
            { name: "discord.bot_token", kind: "plugin", description: "Declared.", was_set: false },
          ],
          capabilities: [{ key: "filesystem.allow_run", grants: "shell command execution (the `run_command` tool)" }],
          has_soul: true,
          skill_files: 3,
          mcp_servers: ["github"],
          notes: [],
          runs_code: true,
        });
      }
      const named = /name="name"\r?\n\r?\n([^\r\n]*)/.exec(raw);
      const supplied = /name="secrets_json"/.test(raw);
      return sendJson(res, {
        mode: "applied",
        name: (named && named[1]) || "vera",
        workspace_id: "vera-ab12",
        path: "/box/workspaces/vera-ab12",
        installed: ["github", "acme"],
        failed: [],
        missing_secrets: supplied ? [] : ["model.api_key"],
        notes: ["seeded 3 skill file(s)"],
        complete: Boolean(supplied),
      });
    }
    // "Continue in Zed" hand-off (runtime/editor_handoff.py): offer → {id, expires_at, root}
    // (root = the fixture root of the named project, null when none); a spec sends
    // `x-e2e-handoff: missing` to drive the unknown-session 404. Claim (the Zed shim's half)
    // has nothing to hand back here → 204.
    if (pathname === "/api/editor/handoff" && req.method === "POST") {
      const body = await readBody(req);
      if (req.headers["x-e2e-handoff"] === "missing") {
        return sendJson(res, { detail: { code: "not_found", reason: `unknown session: ${body.session_id}` } }, 404);
      }
      const root = body.project ? (CODE_ROOTS.roots[body.project] ?? null) : null;
      return sendJson(res, { id: "ho-e2e", expires_at: new Date(Date.now() + 120_000).toISOString(), root });
    }
    if (pathname === "/api/editor/handoff/claim" && req.method === "POST") {
      res.writeHead(204);
      return res.end();
    }
    // Mid-turn steering enqueue — accept + echo (the console ignores the body). A steer whose
    // text says "too late" is REMEMBERED as already drained, so its DELETE answers
    // `removed: false` below: the sentinel that makes the agent-already-read-it path drivable
    // (#3214). Same trick as "hold the turn open" — the spec picks the branch by what it types.
    if (/^\/api\/chat\/sessions\/[^/]+\/steer$/.test(pathname) && req.method === "POST") {
      const body = await readBody(req);
      if (body.id && /too late/i.test(String(body.text ?? ""))) drainedSteers.add(String(body.id));
      // Remembered so an in-flight turn can announce it as CONSUMED mid-stream
      // (handleA2AStream) — the only way to drive the console's inline split.
      else if (body.id && body.text) {
        const parked = parkedTurns.get(decodeURIComponent(pathname.split("/")[4]));
        if (parked) parked.items.push({ id: String(body.id), text: String(body.text) });
      }
      return sendJson(res, { ok: true, id: body.id ?? null, pending: 0 });
    }
    // Mid-turn steering cancel (the ✕ on a queued bubble, or ↑ pulling it back to edit) —
    // dequeue still-queued. `removed: true` is the happy path the #1103 e2e drives (cancel
    // before drain); `removed: false` means the agent already read it, so the console restores
    // the bubble rather than pretending it never ran.
    if (/^\/api\/chat\/sessions\/[^/]+\/steer\/[^/]+$/.test(pathname) && req.method === "DELETE") {
      const id = decodeURIComponent(pathname.split("/").pop());
      return sendJson(res, { removed: !drainedSteers.has(id), pending: 0 });
    }
    // Goal lifecycle re-arm (ADR 0079) — extend/restart. Echo a resumed re-arm.
    if (/^\/api\/goals\/[^/]+\/rearm$/.test(pathname) && req.method === "POST") {
      const body = await readBody(req);
      const add = Number(body?.add_iterations || 0);
      return sendJson(res, {
        ok: true,
        message: add > 0 ? `Goal budget extended (+${add}).` : "Goal restarted.",
        resumed: add === 0,
        kicked: add === 0,
      });
    }
    if (pathname === "/api/config/models" && req.method === "POST") {
      // "Get models" (#1386): probe the (form) gateway for its model list. The mock returns a
      // DIFFERENT set than the saved dropdown, so the test can prove the dropdown refreshes.
      // A native OAuth provider on the FORM routes to the subscription's list instead (#2518).
      const body = await readBody(req);
      if (body?.provider === "anthropic-oauth") return sendJson(res, { models: CLAUDE_MODELS, error: "" });
      return sendJson(res, { models: GATEWAY_MODELS, error: "" });
    }
    if (pathname === "/api/config/test-model" && req.method === "POST") {
      return sendJson(res, { ok: true, error: "" });
    }
    if (pathname === "/api/config/setup" && req.method === "POST") {
      // The setup wizard's terminal action (setup-wizard.spec). The real route writes
      // config + SOUL, flips the marker, and reloads; here it just acknowledges — a spec
      // that needs the wizard to STAY open keeps /api/runtime/status at setup_complete:false.
      return sendJson(res, { ok: true, message: "config saved • setup marked complete" });
    }
    if (pathname === "/api/tasks/init" && req.method === "POST") {
      return sendJson(res, { initialized: true, already_initialized: true });
    }
    if (pathname === "/api/knowledge/attach" && req.method === "POST") {
      // Chat attachment upload (#1002) — multipart, so DON'T JSON-parse the body.
      // Drain it, then return the small-file "inline" tier with a context block.
      req.resume();
      await new Promise((r) => req.on("end", r));
      return sendJson(res, {
        enabled: true,
        mode: "inline",
        context: "[attachment notes.txt]\nhello from the attached file",
      });
    }
    // POST/PATCH/DELETE writes → generic ok so the UI doesn't error.
    const body = await readBody(req);
    // The console's presence report (#5669): 204 once stored, 400 on a malformed body, as
    // server/__init__.py answers it. It used to fall through to the generic ok below.
    if (pathname === "/api/chat/presence" && req.method === "POST") {
      const ok =
        typeof body.console_id === "string" && body.console_id && typeof body.session === "string" &&
        body.session && typeof body.present === "boolean" && Number.isFinite(body.input_age_s) && body.input_age_s >= 0;
      if (!ok) return sendJson(res, { error: "invalid presence report" }, 400);
      res.writeHead(204).end();
      return;
    }
    const fleet = fleetFor(req);
    if (pathname === "/api/__test__/bus" && req.method === "POST") {
      // Feed the named tap's streams (see busTaps): `frames` = [{topic, data}], in order.
      const streams = busTaps.get(String(body.tap || "")) ?? new Set();
      for (const write of streams) for (const f of body.frames || []) write(f.topic, f.data || {});
      return sendJson(res, { ok: true, streams: streams.size });
    }
    // Plugin-view publish bridge (ADR 0039, #4809). A view page posts `protoagent:publish`;
    // PluginView mints a token here, then POSTs the (namespaced) event. Record it against this
    // context's tap so a preview test can assert the page→bus publish landed. Only a page that
    // publishes ever hits these; no existing spec does, so the routes are inert for them.
    if (pathname === "/api/events/publish-token" && req.method === "POST") {
      return sendJson(res, { token: "e2e-plugin-view-publish-token" });
    }
    if (pathname === "/api/events/publish" && req.method === "POST") {
      const tap = String(req.headers["x-e2e-bus-tap"] || "");
      if (tap) {
        const got = busReceived.get(tap) ?? [];
        got.push({ topic: body.topic, data: body.data || {} });
        busReceived.set(tap, got);
      }
      return sendJson(res, { ok: true });
    }
    if (pathname === "/api/__test__/fleet/reset" && req.method === "POST") {
      // Per-spec hermeticity: restore this scope's fleet to the baseline.
      fleetScopes.set(req.headers["x-e2e-fleet"] || "default", cloneFleet(FLEET));
      return sendJson(res, { ok: true });
    }
    if (pathname === "/api/__test__/fleet/seed-remotes" && req.method === "POST") {
      // Remote members in every ADR 0113 D5 auth state (rejected / none / open / ok).
      for (const r of PAIRED_REMOTES) if (!fleet.agents.some((a) => a.id === r.id)) fleet.agents.push({ ...r });
      return sendJson(res, { ok: true });
    }
    // Agent pairing (ADR 0113) — the remote's half. `x-e2e-pairing: loopback` drives the 409
    // "only listens on localhost" answer so the shared reachability step renders.
    // `x-e2e-pairing: tailscale` (#4336 S4): loopback-bound on a tailnet with HTTPS certs on;
    // POST /api/pairing/tailscale/serve flips this scope to "served", after which start
    // answers with the https name first. `x-e2e-restart: pinned` reports a `--host` launch.
    const tsMode = req.headers["x-e2e-pairing"] === "tailscale";
    const reachFor = () => ({
      tailscale: tsMode
        ? {
            available: true, running: true, dns_name: "box.tail1234.ts.net", magicdns: true, https: true,
            ips: ["100.64.0.5"], error: "",
            served: fleet.tsServed ? { url: "https://box.tail1234.ts.net", https_port: 443, funnel: false } : null,
            https_admin_url: "https://login.tailscale.com/admin/dns",
          }
        : { available: false, running: false, dns_name: "", magicdns: false, https: false, ips: [], error: "Tailscale isn't installed on this machine", served: null, https_admin_url: "https://login.tailscale.com/admin/dns" },
      restart: req.headers["x-e2e-restart"] === "pinned"
        ? { supported: true, bind_pinned: "127.0.0.1", container: false, pending: false, hint: "This agent was started with --host 127.0.0.1, which overrides the bind setting. Start it again without --host (or with the address you want) for a new bind to apply." }
        : { supported: true, bind_pinned: "", container: false, pending: false, hint: "" },
      auth_configured: true,
      bind_interface: true,
    });
    if (pathname === "/api/pairing/tailscale/serve" && (req.method === "POST" || req.method === "DELETE")) {
      fleet.tsServed = req.method === "POST";
      return sendJson(res, req.method === "POST" ? { ok: true, url: "https://box.tail1234.ts.net" } : { ok: true });
    }
    if (pathname === "/api/pairing/start" && req.method === "POST") {
      const kind = body?.kind === "agent" ? "agent" : "device";
      if (req.headers["x-e2e-pairing"] === "loopback" || (tsMode && !fleet.tsServed)) {
        return sendJson(res, {
          ok: false,
          error: kind === "agent"
            ? "This agent only listens on localhost, so another agent can't reach it."
            : "This agent only listens on localhost, so a phone can't reach it.",
          hosts: [],
          available: [{ host: "100.64.0.5", kind: "tailnet" }, { host: "192.168.5.20", kind: "lan" }],
          bind: "127.0.0.1",
          auth_configured: true,
          reach: reachFor(),
        }, 409);
      }
      if (req.headers["x-e2e-pairing"] === "public" && kind === "device") {
        // ADR 0121 D1/D2: the public URL is offered after tailnet HTTPS (none here) and
        // before every other address; the console preselects it.
        const ttl = 300;
        const expires_at = Math.floor(nowFor(req) / 1000) + ttl;
        const code = "3HV8T-QW6RN";
        return sendJson(res, {
          ok: true, kind, code, expires_at, ttl,
          reach: { ...reachFor(), public_console_url: "https://agent.example.com" },
          hosts: [
            {
              host: "agent.example.com", kind: "public", via: "public", secure: true,
              origin: "https://agent.example.com",
              base_url: "https://agent.example.com/app/",
              url: `https://agent.example.com/app/#pair=${code}`, qr: null,
            },
            {
              host: "100.64.0.5", kind: "tailnet", via: "ip", origin: "http://100.64.0.5:7871",
              base_url: "http://100.64.0.5:7871/app/",
              url: `http://100.64.0.5:7871/app/#pair=${code}`, qr: null,
            },
          ],
        });
      }
      if (tsMode && kind === "device") {
        const ttl = 300;
        const expires_at = Math.floor(nowFor(req) / 1000) + ttl;
        return sendJson(res, {
          ok: true, kind, code: "3HV8T-QW6RN", expires_at, ttl, reach: reachFor(),
          hosts: [{
            host: "box.tail1234.ts.net", kind: "tailnet", via: "serve", secure: true, funnel: false,
            origin: "https://box.tail1234.ts.net",
            base_url: "https://box.tail1234.ts.net/app/",
            url: "https://box.tail1234.ts.net/app/#pair=3HV8T-QW6RN", qr: null,
          }],
        });
      }
      const ttl = 300; // both kinds since the ADR 0087 D3 amendment: the device code is typeable too
      const expires_at = Math.floor(nowFor(req) / 1000) + ttl;
      if (kind === "agent") {
        return sendJson(res, {
          ok: true, kind, code: "7KQ2M-X9D4P", expires_at, ttl, name: "main",
          // LAN listed first on purpose — the console must still show tailnet first.
          hosts: [
            { host: "192.168.5.20", kind: "lan", url: "http://192.168.5.20:7871" },
            { host: "100.64.0.5", kind: "tailnet", url: "http://100.64.0.5:7871" },
          ],
        });
      }
      return sendJson(res, {
        ok: true, kind, code: "3HV8T-QW6RN", expires_at, ttl,
        hosts: [{
          host: "100.64.0.5", kind: "tailnet",
          base_url: "http://100.64.0.5:7871/app/",
          url: "http://100.64.0.5:7871/app/#pair=3HV8T-QW6RN", qr: null,
        }],
      });
    }
    if (pathname === "/api/pairing/cancel" && req.method === "POST") {
      return sendJson(res, { ok: true });
    }
    // Rename (#4336 S3). Mirrors the real route's 1–64 rule and its `detail` refusal.
    if (req.method === "PATCH" && /^\/api\/devices\/[^/]+$/.test(pathname)) {
      const id = decodeURIComponent(pathname.split("/").pop());
      const name = typeof body?.name === "string" ? body.name.trim().replace(/\s+/g, " ") : "";
      if (!name) return sendJson(res, { ok: false, error: "name can't be empty", detail: "name can't be empty" }, 400);
      if (name.length > 64) {
        return sendJson(res, { ok: false, error: "name must be 64 characters or fewer", detail: "name must be 64 characters or fewer" }, 400);
      }
      const device = (fleet.devices ?? []).find((d) => d.id === id);
      if (!device) return sendJson(res, { ok: false, error: "unknown device", detail: "unknown device" }, 404);
      device.name = name;
      return sendJson(res, { ok: true, device });
    }
    if (req.method === "DELETE" && /^\/api\/devices\/[^/]+$/.test(pathname)) {
      const id = decodeURIComponent(pathname.split("/").pop());
      fleet.devices = (fleet.devices ?? []).filter((d) => d.id !== id);
      return sendJson(res, { ok: true });
    }
    // Hub-side pairing (ADR 0113 D1): redeem a code against a remote URL. Mirrors the real
    // route's error words (the console toasts `detail` verbatim) and its re-pair semantics —
    // a URL that's already a member is re-tokened in place, not added twice.
    if (pathname === "/api/fleet/remotes/pair" && req.method === "POST") {
      const url = String(body?.url || "").trim().replace(/\/+$/, "");
      const code = String(body?.code || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
      if (!/^https?:\/\/.+/.test(url)) return sendJson(res, { detail: "url must be http(s)://host[:port]" }, 400);
      // ADR 0113 D10: plain http to a non-loopback, non-tailnet host needs allow_insecure.
      // `studio.local` stands in for a NAME that resolves to a LAN address — the case only the
      // hub can judge, so the console learns it from this 400.
      const host = (url.match(/^https?:\/\/([^/:]+)/) || [])[1] || "";
      const lanLiteral = /^(10|192\.168|172\.(1[6-9]|2\d|3[01]))\./.test(host);
      if (url.startsWith("http://") && (lanLiteral || host === "studio.local") && body?.allow_insecure !== true) {
        return sendJson(res, {
          detail: `plain http to ${host} would send the pairing code and token in cleartext on this network — use its tailnet address, https, or confirm with allow_insecure/--insecure-http`,
        }, 400);
      }
      if (code === "EXPIRED000") {
        return sendJson(res, { detail: "that code is invalid or expired — generate a new one on the remote" }, 400);
      }
      const existing = fleet.agents.find((a) => a.remote && a.url === url);
      if (existing) {
        existing.auth = "ok";
        if (body?.name) existing.name = String(body.name);
        return sendJson(res, { ok: true, agent: existing, reachable: true, version: "", auth: "ok", action: "retokened" });
      }
      // No name → the remote's card name, as the real hub defaults it (the discovered sibling).
      const name = String(body?.name || "").trim() || (url === "http://192.168.5.50:7871" ? "remy" : "remote");
      if (fleet.agents.some((a) => a.name === name)) return sendJson(res, { detail: `an agent named '${name}' already exists` }, 400);
      const id = `${name}-pr01`;
      const agent = { name, id, port: null, pid: null, running: true, bundle: "", remote: true, url, a2a: `http://127.0.0.1:7871/agents/${id}/a2a`, auth: "ok" };
      fleet.agents.push(agent);
      return sendJson(res, { ok: true, agent, reachable: true, version: "", auth: "ok", action: "added" });
    }
    if (pathname === "/api/__test__/secrets/reset" && req.method === "POST") {
      // Per-spec hermeticity: undo a Sync-now flip so status GETs are order-independent.
      secretsSynced = false;
      return sendJson(res, { ok: true });
    }
    if (pathname === "/api/__test__/playbooks/reset" && req.method === "POST") {
      // Per-test hermeticity: undo any promote (private→commons) from a prior test.
      playbooks = clonePlaybooks();
      return sendJson(res, { ok: true });
    }
    // Release a "PARK THE TOOL" turn (handleA2AStream) — only the one parked under THIS
    // session id. `released: false` means nothing of that session is parked (yet, or any more),
    // so a spec asserting on it fails loudly instead of waiting out the park's timeout.
    const releaseMatch = /^\/api\/__test__\/turns\/([^/]+)\/release$/.exec(pathname);
    if (releaseMatch && req.method === "POST") {
      const release = releasableTurns.get(decodeURIComponent(releaseMatch[1]));
      release?.();
      return sendJson(res, { released: Boolean(release) });
    }
    if (pathname === "/api/__test__/mcp/reset" && req.method === "POST") {
      mcpScopes.set(req.headers["x-e2e-mcp"] || "default", cloneMcp());
      return sendJson(res, { ok: true });
    }
    if (pathname === "/api/__test__/mcp/layered" && req.method === "POST") {
      // Put the MCP roster into "layered" mode (servers carry a tier) so the tier
      // badges + share/unshare surface — exercised by the commons e2e. Keep `echo`
      // (the default fixture other specs assert against — RUNTIME_STATUS is shared
      // across parallel spec files) and ADD the tiered servers.
      const seeded = mcpFor(req);
      seeded.servers = [
        { name: "echo", transport: "stdio", tool_count: 2 },
        { name: "shared-fs", transport: "stdio", tool_count: 1, tier: "commons" },
        { name: "local-fs", transport: "stdio", tool_count: 1, tier: "private" },
      ];
      seeded.tool_count = 4;
      return sendJson(res, { ok: true });
    }
    if (pathname === "/api/__test__/knowledge/reset" && req.method === "POST") {
      knowledgeChunks = cloneKnowledge();
      knowledgeInvalidated = [];
      return sendJson(res, { ok: true });
    }
    if (pathname === "/api/__test__/memory/reset" && req.method === "POST") {
      memScope.data = memory = cloneMemory();
      memScope.mode = memoryMode = defaultMemoryMode();
      return sendJson(res, { ok: true });
    }
    if (pathname === "/api/__test__/memory/review" && req.method === "POST") {
      memory.review = body.rows;
      return sendJson(res, { ok: true });
    }
    if (pathname === "/api/__test__/memory/mode" && req.method === "POST") {
      memScope.mode = memoryMode = { ...memoryMode, ...body };
      return sendJson(res, { ok: true });
    }
    // Memory inspector writes (ADR 0069 D7): delete a session summary / edit + delete
    // a hot chunk — mutate the working copy so the panels visibly update.
    {
      const m = pathname.match(/^\/api\/memory\/sessions\/([^/]+)$/);
      if (m && req.method === "DELETE") {
        const sid = decodeURIComponent(m[1]);
        const i = memory.sessions.findIndex((x) => x.session_id === sid);
        if (i < 0) return sendJson(res, { detail: "no session summary with that id" }, 404);
        memory.sessions.splice(i, 1);
        return sendJson(res, { deleted: true, session_id: sid });
      }
      const review = pathname.match(/^\/api\/memory\/(memories|chunks)\/(\d+)\/review$/);
      if (review && req.method === "POST") {
        if (!memoryMode.enabled) return sendJson(res, { enabled: false });
        if (!["confirmed", "pending", "rejected"].includes(body.state)) {
          return sendJson(res, { detail: "invalid review state" }, 400);
        }
        const id = Number(review[2]);
        // Review-pass rows (P3-D2) live in their own list and are addressed only by the
        // `memories` route (the Keep/Reject verdict) — look there first, then fall back to
        // the Hot panel's rows. Legacy mode serves chunk rows; modern ids belong to memories.
        const store = memoryMode.legacy ? "chunks" : "memories";
        const row =
          (review[1] === "memories" && memory.review.find((x) => x.id === id)) ||
          (review[1] === store && memory.hot.find((x) => x.id === id));
        if (!row) return sendJson(res, { detail: "no memory row with that id" }, 404);
        row.review_state = body.state;
        if (body.state === "rejected") row.injecting = false;
        return sendJson(res, { enabled: true, id: row.id, review_state: row.review_state });
      }
      // Review-pass writes (ADR 0125 P3): edit / forget / revert / promote a core memory,
      // plus the candidates promote. Placed BEFORE the hot-chunk routes — the id regexes
      // here are more specific (`/memories/`, `/revert`, `/promote`), so no overlap.
      const edit = pathname.match(/^\/api\/memory\/memories\/(\d+)$/);
      if (edit && req.method === "PATCH") {
        if (!memoryMode.enabled) return sendJson(res, { enabled: false });
        const row = memory.review.find((x) => x.id === Number(edit[1]));
        if (!row) return sendJson(res, { detail: "no memory with that id" }, 404);
        const fields = ["content", "heading", "subject", "kind"].filter((k) => k in body);
        if (!fields.length || fields.some((k) => typeof body[k] !== "string")) {
          return sendJson(res, { detail: "provide content, heading, subject or kind as strings" }, 400);
        }
        if ("kind" in body && !["profile", "standing", "fact", "decision"].includes(body.kind)) {
          return sendJson(res, { detail: "invalid memory kind" }, 400);
        }
        if ("content" in body && !String(body.content).trim()) {
          return sendJson(res, { detail: "content must not be empty" }, 400);
        }
        for (const k of fields) row[k] = body[k];
        // An edit is an operator write → confirmed, but a rejected row keeps its verdict.
        if (row.review_state !== "rejected") row.review_state = "confirmed";
        return sendJson(res, { enabled: true, memory: row });
      }
      if (edit && req.method === "DELETE") {
        if (!memoryMode.enabled) return sendJson(res, { enabled: false, deleted: false });
        const i = memory.review.findIndex((x) => x.id === Number(edit[1]));
        if (i < 0) return sendJson(res, { detail: "no memory with that id" }, 404);
        // Always-on rows require the hot delete route (mirrors the real 400).
        if (memory.review[i].delivery === "always") {
          return sendJson(res, { detail: "use the hot memory delete route" }, 400);
        }
        memory.review.splice(i, 1);
        return sendJson(res, { enabled: true, deleted: true });
      }
      const revert = pathname.match(/^\/api\/memory\/memories\/(\d+)\/revert$/);
      if (revert && req.method === "POST") {
        if (!memoryMode.enabled) return sendJson(res, { enabled: false, id: null, reverted: false });
        const row = memory.review.find((x) => x.id === Number(revert[1]));
        if (!row || row.superseded_by == null) {
          return sendJson(res, { detail: "memory has no revertible supersession" }, 404);
        }
        row.superseded_by = null; // live again — the Revert button disappears on refetch
        return sendJson(res, { enabled: true, id: row.id, reverted: true });
      }
      const promote = pathname.match(/^\/api\/memory\/memories\/(\d+)\/promote$/);
      if (promote && req.method === "POST") {
        if (!memoryMode.sharedProfile) return sendJson(res, { enabled: false });
        const row = memory.candidates.find((x) => x.id === Number(promote[1]));
        if (!row) return sendJson(res, { detail: "no memory with that id" }, 404);
        // Already shared → 409 carrying the live shared id (the client refreshes the list).
        if (row.already_shared) {
          return sendJson(res, { detail: "a live shared memory already exists", id: 9000 + row.id }, 409);
        }
        row.already_shared = true; // promoted: the button becomes a disabled "Shared"
        return sendJson(res, { enabled: true, id: 9000 + row.id });
      }
      const coreHot = pathname.match(/^\/api\/memory\/hot\/memory:(\d+)$/);
      if (coreHot && req.method === "DELETE") {
        if (!memoryMode.enabled) return sendJson(res, { enabled: false, deleted: false });
        const i = memory.review.findIndex((x) => x.id === Number(coreHot[1]) && x.delivery === "always");
        if (i < 0) return sendJson(res, { detail: "no memory with that id" }, 404);
        memory.review.splice(i, 1);
        return sendJson(res, { enabled: true, deleted: true });
      }
      const h = pathname.match(/^\/api\/memory\/hot\/(\d+)$/);
      if (h && req.method === "DELETE") {
        const id = Number(h[1]);
        // Store off → the write is dropped before any lookup, like the backend.
        if (!memoryMode.enabled) return sendJson(res, { enabled: false, deleted: false });
        const i = memory.hot.findIndex((x) => x.id === id);
        if (i < 0) return sendJson(res, { detail: "no hot-memory chunk with that id" }, 404);
        memory.hot.splice(i, 1);
        return sendJson(res, { enabled: true, deleted: true });
      }
      if (h && req.method === "PUT") {
        const id = Number(h[1]);
        // Store off → the edit is dropped; the exact contract shape the console's
        // store-off toast branch keys on (NOT the replaced:false warning).
        if (!memoryMode.enabled) return sendJson(res, { enabled: false, id: null, replaced: false });
        const c = memory.hot.find((x) => x.id === id);
        if (!c) return sendJson(res, { detail: "no hot-memory chunk with that id" }, 404);
        c.content = String(body.content || "");
        c.preview = c.content;
        // replaced:false = the re-add landed but the old revision couldn't be
        // deleted (both rows linger) — the console warns via toast.
        return sendJson(res, { enabled: true, id: id + 100, replaced: memoryMode.replaced });
      }
    }
    // History deletes (ADR 0125 D6) — chat-delete forget semantics (#3957): a single
    // entry is removed outright; a whole session keeps background-job reports.
    {
      const e = pathname.match(/^\/api\/memory\/history\/entries\/(\d+)$/);
      if (e && req.method === "DELETE") {
        const id = e[1];
        if (!memory.historyEntries[id]) {
          return sendJson(res, { detail: "no history entry with that id" }, 404);
        }
        delete memory.historyEntries[id];
        return sendJson(res, { enabled: true, deleted: true });
      }
      const h = pathname.match(/^\/api\/memory\/history\/sessions\/([^/]+)$/);
      if (h && req.method === "DELETE") {
        const sid = decodeURIComponent(h[1]);
        const i = memory.history.findIndex((x) => x.session_id === sid);
        if (i < 0) return sendJson(res, { enabled: true, session_id: sid, deleted: 0 });
        const row = memory.history[i];
        // Reports are kept, like the chat delete's forget — only archives + summaries go.
        const deleted = row.kinds.archive + row.kinds.summary;
        memory.history.splice(i, 1);
        for (const [eid, entry] of Object.entries(memory.historyEntries)) {
          if (entry.session_id === sid && entry.kind !== "report") delete memory.historyEntries[eid];
        }
        return sendJson(res, { enabled: true, session_id: sid, deleted });
      }
    }
    if (req.method === "POST" && /^\/api\/knowledge\/\d+\/promote$/.test(pathname)) {
      const id = Number(pathname.split("/").at(-2));
      const c = knowledgeChunks.find((x) => x.id === id);
      if (c) c.tier = "commons"; // promoted: now reads from the commons tier
      return sendJson(res, { enabled: true, promoted: !!c });
    }
    if (req.method === "POST" && /^\/api\/knowledge\/\d+\/forget$/.test(pathname)) {
      const id = Number(pathname.split("/").at(-2));
      const i = knowledgeChunks.findIndex((x) => x.id === id && x.tier === "commons");
      if (i < 0) return sendJson(res, { enabled: true, forgotten: false, error: "no commons chunk with that id" });
      knowledgeChunks.splice(i, 1); // removed from the commons
      return sendJson(res, { enabled: true, forgotten: true });
    }
    if (req.method === "DELETE" && /^\/api\/knowledge\/chunks\/\d+$/.test(pathname)) {
      // Actually drop the chunk so the list re-render reflects the delete (the
      // quick-delete spec asserts it disappears). Reset via /api/__test__/knowledge/reset.
      const id = Number(pathname.split("/").at(-1));
      const i = knowledgeChunks.findIndex((x) => x.id === id);
      if (i >= 0) knowledgeChunks.splice(i, 1);
      return sendJson(res, { enabled: true, deleted: i >= 0 });
    }
    if (pathname === "/api/knowledge/delete-by-source" && req.method === "POST") {
      // Bulk soft delete (#1770): move every chunk of this source to the staging
      // area so it leaves the list, but restore-by-source can bring it back.
      const source = String(body.source || "").trim();
      if (!source) return sendJson(res, { detail: "source is required" }, 400);
      const moved = knowledgeChunks.filter((c) => c.source === source);
      knowledgeChunks = knowledgeChunks.filter((c) => c.source !== source);
      knowledgeInvalidated.push(...moved);
      return sendJson(res, { enabled: true, deleted: moved.length });
    }
    if (pathname === "/api/knowledge/restore-by-source" && req.method === "POST") {
      const source = String(body.source || "").trim();
      if (!source) return sendJson(res, { detail: "source is required" }, 400);
      const back = knowledgeInvalidated.filter((c) => c.source === source);
      knowledgeInvalidated = knowledgeInvalidated.filter((c) => c.source !== source);
      knowledgeChunks.push(...back);
      return sendJson(res, { enabled: true, restored: back.length });
    }
    if (pathname === "/api/settings") {
      // ADR 0047: a layer-aware save — "agent" (per-agent leaf, default) or "host"
      // (box-shared host-config.yaml). The mock just echoes which layer it wrote.
      const layer = body.layer === "host" ? "host" : "agent";
      return sendJson(res, {
        ok: true,
        messages: [`config saved (${layer})`, "reloaded • model=protolabs/reasoning"],
        restart_required: settingsRestartRequired(body.updates),
      });
    }
    if (pathname === "/api/settings/reset") {
      // ADR 0047 reset-to-inherited: pop the given keys from the agent leaf.
      const keys = Array.isArray(body.keys) ? body.keys : [];
      return sendJson(res, { ok: true, messages: [`reset ${keys.length} setting(s) to inherited`] });
    }
    if (pathname === "/api/secrets/sync") {
      // ADR 0080 force-refresh: flip to the reconciled status (one new owned var)
      // so the card's post-sync refetch observes the change.
      secretsSynced = true;
      return sendJson(res, secretsStatusNow());
    }
    if (pathname === "/api/secrets/test") {
      // ADR 0080 connection test — fetch-only; names, never values.
      return sendJson(res, { ok: true, error: "", error_kind: "", count: 3, names: ["DISCORD_BOT_TOKEN", "OPENAI_API_KEY", "ROTATED_KEY"] });
    }
    if (/^\/api\/plugins\/workflows\/[^/]+\/run$/.test(pathname)) {
      return sendJson(res, WORKFLOW_RUN_RESULT);
    }
    if (/^\/api\/plugins\/workflows\/[^/]+\/start$/.test(pathname)) {
      // The Studio's detached run (#2829) — the timeline then polls the record.
      return sendJson(res, { started: true, run_id: "run-e2e-1" });
    }
    if (pathname === "/api/plugins/workflows/validate") {
      return sendJson(res, { errors: [] });
    }
    if (pathname === "/api/plugins/workflows/save") {
      // Echo the posted recipe name (the real route does) so Save & test can
      // select what it just saved. `body` is already parsed by readBody above.
      return sendJson(res, { saved: true, name: String(body?.name || "demo") });
    }
    if (req.method === "DELETE" && /^\/api\/plugins\/workflows\/[^/]+$/.test(pathname)) {
      return sendJson(res, { deleted: true });
    }
    // Fleet (ADR 0042) — mutate this scope's fleet so create/start/stop/activate/remove round-trip.
    // Roster display order (#3197): the body is a COMPLETE permutation of the live member ids, by
    // immutable id. Mirrors the real supervisor — a duplicate / unknown / missing / malformed list
    // is a 400 that leaves the saved order untouched, so the console's roll-back path is real —
    // and the accepted order is what subsequent GET /api/fleet reads return, which is what makes
    // the "survives a reload" assertion meaningful rather than a client-side illusion.
    if (pathname === "/api/fleet/order" && req.method === "PUT") {
      const order = Array.isArray(body?.order) ? body.order.map(String) : null;
      const ids = fleet.agents.map((a) => a.id);
      const ok =
        order &&
        order.length === ids.length &&
        new Set(order).size === order.length &&
        order.every((id) => ids.includes(id));
      if (!ok) return sendJson(res, { detail: "order must be a complete permutation of the roster" }, 400);
      fleet.agents = order.map((id) => fleet.agents.find((a) => a.id === id));
      return sendJson(res, { ok: true, order });
    }
    if (pathname === "/api/fleet" && req.method === "POST") {
      const name = String(body.name || "").trim();
      if (!/^[A-Za-z0-9-_]+$/.test(name)) return sendJson(res, { detail: "invalid name" }, 400);
      // Ids are opaque + immutable (name-<4hex>); the name is the editable display label.
      const agent = { name, id: `${name}-ab12`, port: 7899, pid: 5000, running: true, bundle: body.bundle || "" };
      fleet.agents.push(agent);
      return sendJson(res, { ok: true, agent, installed: [] });
    }
    if (pathname === "/api/fleet/remotes" && req.method === "POST") {
      const name = String(body.name || "").trim();
      if (fleet.agents.some((a) => a.name === name)) return sendJson(res, { detail: "an agent named " + name + " already exists" }, 400);
      const agent = { name, id: `${name}-re01`, port: null, pid: null, running: true, bundle: "", remote: true, url: body.url, a2a: `${body.url}/a2a` };
      fleet.agents.push(agent);
      return sendJson(res, { ok: true, agent });
    }
    if (req.method === "DELETE" && /^\/api\/fleet\/remotes\/[^/]+$/.test(pathname)) {
      const ident = decodeURIComponent(pathname.split("/").pop());
      const a = fleet.agents.find((x) => x.remote && (x.id === ident || x.name === ident));
      if (!a) return sendJson(res, { detail: "no remote member" }, 400);
      fleet.agents = fleet.agents.filter((x) => x !== a);
      return sendJson(res, { ok: true, id: a.id, name: a.name });
    }
    if (req.method === "PATCH" && /^\/api\/fleet\/[^/]+$/.test(pathname)) {
      const ident = decodeURIComponent(pathname.split("/").pop());
      const a = fleet.agents.find((x) => x.id === ident || x.name === ident);
      if (!a) return sendJson(res, { detail: "no such agent" }, 400);
      if (fleet.agents.some((x) => x.name === body.name && x.id !== a.id))
        return sendJson(res, { detail: "an agent with that name already exists" }, 400);
      a.name = String(body.name || "").trim();
      return sendJson(res, { ok: true, id: a.id, name: a.name });
    }
    if (pathname === "/api/fleet/down" && req.method === "POST") {
      fleet.agents.forEach((a) => { a.running = false; a.pid = null; });
      return sendJson(res, { ok: true, stopped: fleet.agents.map((a) => a.name) });
    }
    {
      const m = pathname.match(/^\/api\/fleet\/([^/]+)\/(start|stop|activate)$/);
      if (m && req.method === "POST") {
        const a = fleet.agents.find((x) => x.name === m[1] || x.id === m[1]);
        if (!a) return sendJson(res, { detail: "no such agent" }, 400);
        if (m[2] === "start") { a.running = true; a.pid = 5001; return sendJson(res, { ok: true, agent: a }); }
        if (m[2] === "stop") { a.running = false; a.pid = null; return sendJson(res, { ok: true, name: a.name, stopped: true }); }
        // activate: ensure-running + keep-warm (no server-side active pointer — slug routing).
        if (!a.host) a.running = true;
        return sendJson(res, { ok: true, evicted: [] });
      }
    }
    if (req.method === "DELETE" && /^\/api\/fleet\/[^/]+$/.test(pathname)) {
      const name = decodeURIComponent(pathname.split("/").pop());
      fleet.agents = fleet.agents.filter((a) => a.name !== name && a.id !== name);
      return sendJson(res, { ok: true, name, removed: [name] });
    }
    if (req.method === "POST" && /^\/api\/playbooks\/\d+\/promote$/.test(pathname)) {
      const id = Number(pathname.split("/").at(-2));
      const p = playbooks.find((x) => x.id === id);
      if (p) p.tier = "commons"; // promoted: now reads from the commons tier
      return sendJson(res, { enabled: true, promoted: true, name: p?.name });
    }
    if (req.method === "POST" && /^\/api\/playbooks\/\d+\/forget$/.test(pathname)) {
      const id = Number(pathname.split("/").at(-2));
      const i = playbooks.findIndex((x) => x.id === id && x.tier === "commons");
      if (i < 0) return sendJson(res, { enabled: true, forgotten: false, error: "no commons skill with that id" });
      const [p] = playbooks.splice(i, 1); // removed from the commons → no agent reads it
      return sendJson(res, { enabled: true, forgotten: true, name: p.name });
    }
    if (req.method === "DELETE" && /^\/api\/playbooks\/\d+$/.test(pathname)) {
      return sendJson(res, { enabled: true, deleted: true });
    }
    {
      const m = pathname.match(/^\/api\/plugins\/([^/]+)\/enabled$/);
      if (m) {
        return sendJson(res, {
          ok: true, enabled: !!body.enabled, reloaded: true,
          // Mirrors the server: enable hot-mounts the view router (#822) and disable
          // unmounts it (ADR 0096) → no restart either way.
          restart_recommended: false,
        });
      }
    }
    if (pathname === "/api/mcp/servers" && req.method === "POST") {
      const name = body.name || "server";
      const roster = mcpFor(req);
      roster.servers = roster.servers
        .filter((s) => s.name !== name)
        .concat({ name, transport: body.transport || "stdio", tool_count: 1 });
      return sendJson(res, { ok: true, name, servers: roster.servers.map((s) => s.name) });
    }
    if (pathname === "/api/mcp/servers/import" && req.method === "POST") {
      let added = ["imported"];
      try {
        const d = JSON.parse(body.raw || "{}");
        added = d.mcpServers ? Object.keys(d.mcpServers) : [d.name || "imported"];
      } catch { return sendJson(res, { detail: "invalid JSON" }, 400); }
      return sendJson(res, { ok: true, added, servers: added });
    }
    {
      const mp = pathname.match(/^\/api\/mcp\/servers\/([^/]+)\/promote$/);
      if (mp && req.method === "POST") {
        const name = decodeURIComponent(mp[1]);
        const roster = mcpFor(req);
        roster.servers = roster.servers.map((s) => (s.name === name ? { ...s, tier: "commons" } : s));
        return sendJson(res, { ok: true, promoted: true, name });
      }
      const mf = pathname.match(/^\/api\/mcp\/servers\/([^/]+)\/forget$/);
      if (mf && req.method === "POST") {
        const name = decodeURIComponent(mf[1]);
        const roster = mcpFor(req);
        roster.servers = roster.servers.map((s) => (s.name === name ? { ...s, tier: "private" } : s));
        return sendJson(res, { ok: true, forgotten: true, name });
      }
      const m = pathname.match(/^\/api\/mcp\/servers\/([^/]+)$/);
      if (m && req.method === "DELETE") {
        return sendJson(res, { ok: true, servers: [] });
      }
    }
    if (pathname === "/api/plugins/install") {
      const id = (String(body.url || "").replace(/\.git$/, "").split("/").pop()) || "ext_plugin";
      const sha = "abc1234567def8900000000000000000000abcd";
      INSTALLED_PLUGINS = INSTALLED_PLUGINS.filter((p) => p.id !== id).concat({
        id, source_url: body.url, requested_ref: body.ref || "", resolved_sha: sha,
        present: true, enabled: true,   // install AUTO-ENABLES + runs it (trust-by-default)
        manifest: { name: id, version: "0.1.0", description: "installed via console", requires_pip: [], views: [] },
      });
      // The new plugin joins the runtime roster too (install → reload), so it shows as a
      // row in the Installed list (and, being lock-backed, gets an Uninstall button).
      RUNTIME_STATUS.plugins = RUNTIME_STATUS.plugins.filter((p) => p.id !== id).concat({
        id, name: id, version: "0.1.0", enabled: true, loaded: true, tools: [], skills: 0,
      });
      // ... and its declared Settings group joins the schema (ADR 0019 — install
      // auto-enables), so the e2e can prove a fresh install's Configure dialog
      // hydrates WITHOUT a page refresh (#1643): the console must refetch the
      // (5-min-stale) schema after install for this group to appear.
      removePluginSchemaGroup(id);
      SETTINGS_SCHEMA.push({
        section: id, category: "Plugins", plugin_id: id,
        fields: [
          { key: `${id}.greeting`, label: "Greeting", type: "string", section: id, restart: false, description: "Shown by the plugin.", options: [], value: "hi", default: "hi", scope: "agent", source: "agent" },
        ],
      });
      return sendJson(res, {
        installed: {
          id, name: id, version: "0.1.0", description: "installed via console",
          resolved_sha: sha, source_url: body.url, requires_pip: [], capabilities: {},
          contributes: { views: [], secrets: [] },
        },
        enabled: [id],
        reloaded: true,
        restart_recommended: false,
        enable_error: null,
      });
    }
    {
      const m = pathname.match(/^\/api\/plugins\/([^/]+)\/update$/);
      if (m && req.method === "POST") {
        const id = decodeURIComponent(m[1]);
        const sha = "fed9876543210abcdef0000000000000000fed98"; // the "latest" sha
        INSTALLED_PLUGINS = INSTALLED_PLUGINS.map((p) =>
          p.id === id ? { ...p, resolved_sha: sha } : p,
        );
        // Updated to latest → drop the seeded "behind" state so the badge flips.
        delete PLUGIN_UPDATES[id];
        return sendJson(res, {
          ok: true, id, version: "0.2.0", resolved_sha: sha,
          reloaded: true, restart_recommended: false,
        });
      }
    }
    if (req.method === "DELETE" && /^\/api\/plugins\/[^/]+$/.test(pathname)) {
      const id = decodeURIComponent(pathname.split("/").pop());
      INSTALLED_PLUGINS = INSTALLED_PLUGINS.filter((p) => p.id !== id);
      RUNTIME_STATUS.plugins = RUNTIME_STATUS.plugins.filter((p) => p.id !== id);
      removePluginSchemaGroup(id);  // uninstall drops its Settings group too (#1643)
      return sendJson(res, { ok: true });
    }
    return sendJson(res, { ok: true });
  }
  // Plugin-served pages (ADR 0026) — a tiny listener page so the e2e can assert
  // the console's post-load init handshake (token + theme via postMessage) and the
  // event bridge (#1640): the page subscribes with `since: 0` (replay everything the
  // host retains) and records each delivered frame's seq into `data-events`.
  if (pathname.startsWith("/plugins/") && req.method === "GET") {
    res.writeHead(200, { "content-type": "text/html; charset=utf-8" });
    res.end(
      `<!doctype html><html><body data-bridge="pending" data-events="" data-menu-action="">` +
      `<p id="p">${pathname}</p>` +
      // Two right-click targets for the context-menu bridge (#3030): a "card" that ships the
      // items for whatever is under the cursor, and a plain area that opens the set the page
      // registered once. Sized/spaced so Playwright can right-click each away from the edges.
      `<div id="card" style="width:220px;height:80px;background:#334">card</div>` +
      `<div id="plain" style="width:220px;height:80px;background:#443">plain</div>` +
      `<script>` +
      `window.addEventListener("message",function(e){var m=e.data||{};` +
      `if(m.type==="protoagent:init"){` +
      `document.body.setAttribute("data-bridge",m.token?"authed":"anon");}` +
      `else if(m.type==="protoagent:contextmenu:action"){` +
      `document.body.setAttribute("data-menu-action",String(m.itemId));}` +
      `else if(m.type==="protoagent:event"&&typeof m.seq==="number"){` +
      `var s=document.body.getAttribute("data-events")||"";` +
      `document.body.setAttribute("data-events",s?s+","+m.seq:String(m.seq));` +
      // The `.show` payloads it received, by id — what the navigate catch-up spec (#4283) asserts.
      `if(/\\.show$/.test(m.topic)){var w=document.body.getAttribute("data-shows")||"";` +
      `document.body.setAttribute("data-shows",w?w+","+(m.data&&m.data.id):String(m.data&&m.data.id));}}});` +
      // Like the real plugin-kit: announce readiness so the console (re-)sends the
      // bearer + theme, closing the race where load-time init beats our listener.
      `try{parent&&parent!==window&&parent.postMessage({type:"protoagent:ready"},"*");}catch(_){}` +
      // The recommended #1640 pattern: subscribe with a `since` high-water mark so a
      // freshly (re)mounted page catches up from the host's ring instead of polling.
      // …except under a bus tap (#4283): there the page subscribes WITHOUT `since`, like a
      // view that never adopted it, so only the host's navigate catch-up can replay to it.
      (req.headers["x-e2e-bus-tap"]
        ? `try{parent&&parent!==window&&parent.postMessage({type:"protoagent:subscribe",patterns:["boardy.#"]},"*");}catch(_){}`
        : `try{parent&&parent!==window&&parent.postMessage({type:"protoagent:subscribe",patterns:["boardy.#"],since:0},"*");}catch(_){}`) +
      // Context menus (#3030): declare a default set once, then hand the host each
      // right-click — suppressing the browser menu, as a real view does.
      `try{parent&&parent!==window&&parent.postMessage({type:"protoagent:contextmenu:register",` +
      `items:[{id:"refresh",label:"Refresh board",icon:"refresh-cw"}]},"*");}catch(_){}` +
      `function pm(o){try{parent&&parent!==window&&parent.postMessage(o,"*");}catch(_){}}` +
      `document.getElementById("card").addEventListener("contextmenu",function(e){e.preventDefault();` +
      `pm({type:"protoagent:contextmenu:open",x:e.clientX,y:e.clientY,items:[` +
      `{id:"copy-id",label:"Copy ID",icon:"clipboard"},{divider:true},` +
      `{id:"delete-card",label:"Delete card",danger:true}]});});` +
      `document.getElementById("plain").addEventListener("contextmenu",function(e){e.preventDefault();` +
      `pm({type:"protoagent:contextmenu:open",x:e.clientX,y:e.clientY});});` +
      `</script></body></html>`,
    );
    return;
  }
  if (req.method !== "GET") {
    return sendJson(res, { detail: "method not allowed" }, 405);
  }
  return serveStatic(pathname, res, req, url.search);
}

const server = createServer((req, res) => {
  handleRequest(req, res).catch((err) => failRequest(req, res, err));
});

// A malformed request or a socket error on one connection: log it, answer 400 when the socket
// can still take it (node's default for this event), and keep serving everyone else.
server.on("clientError", (err, socket) => {
  // A browser closing its connection (a reset, or EOF in the middle of a message) is routine
  // and has no request to name here; when a request was in flight, failRequest logs it by path.
  const hungUp = err?.code === "ECONNRESET" || err?.code === "HPE_INVALID_EOF_STATE";
  if (!hungUp) logFailure("client connection error", err);
  if (hungUp || !socket.writable) socket.destroy();
  else socket.end("HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n");
});
// The listener itself failed (the port is taken, say). Nothing can be served: say why and exit
// non-zero, so the supervisor and Playwright report a dead server instead of a silent one.
server.on("error", (err) => {
  logFailure(`server error on port ${PORT}`, err);
  process.exit(1);
});
// An error outside any request (a timer, a stream callback). Logged, never swallowed; the mock
// keeps serving, because exiting here fails every later test for an unrelated reason.
process.on("uncaughtException", (err) => logFailure("uncaughtException (still serving)", err));
process.on("unhandledRejection", (err) => logFailure("unhandledRejection (still serving)", err));

server.listen(PORT, "127.0.0.1", () => {
  // Playwright's webServer waits on this readiness line / the port.
  console.log(`[e2e mock] serving on http://127.0.0.1:${PORT}/app/`);
});
